# pv_monitor

Self-hosted telemetry for the home PV system — **100% local, zero cloud**:

| Piece | What it is |
|---|---|
| Inverter | Deye SUN-10K-SG05LP3-EU-SM2 (3-phase hybrid, SG05LP3 register map) |
| Battery | Felicity Solar FLA48230-EU (11.8 kWh LFP — battery data via inverter Modbus map) |
| Logger | `pvlogger` — Modbus **RTU read-only (FC03)** logger → Prometheus metrics + OpenTelemetry traces |
| Stack | Prometheus (alerts + 90d retention), prometheus-archive (permanent daily aggregates via federation), Grafana, Jaeger (poll traces), Alertmanager → ntfy push, node-exporter |

Design principles (see `PLAN.md`):
- **Read-only on the bus** — the project cannot accidentally toggle inverter settings;
  no `write*` path exists in the logger.
- **Open standards only** — Modbus RTU, Prometheus, OTel/OTLP; every component is
  self-hosted and replaceable.
- **Tested** — decode vectors, an in-memory fake, and a real Modbus RTU slave on a pty;
  `pvlogger serve`/`calibrate` are covered end-to-end.

## Repository layout

```
src/pvlogger/          the logger (map, transport, poller, metrics, tracing, CLI, sim)
tests/                 unit + integration + e2e (fake inverter over a pty)
                       + tests/harness_stack.py: real Prometheus+Alertmanager e2e
stacks/                docker compose: prometheus ×2, grafana, jaeger,
                       alertmanager, ntfy, node-exporter
PLAN.md                the approved plan (phases, risks, sources)
```

## Try it with zero hardware

```sh
cd <repo> && uv venv .venv && uv pip install -e ".[dev]"   # once
.venv/bin/pvlogger sim      # prints a /dev/pts/N device — fake Deye inverter
```

In a second terminal:

```sh
.venv/bin/pvlogger calibrate check --port /dev/pts/N   # HMI-check sheet, fake values
.venv/bin/pvlogger serve --port /dev/pts/N             # real poller → :9999/metrics
.venv/bin/pvlogger serve --port /dev/pts/N --once      # one pass → metrics on stdout
.venv/bin/python tests/harness_stack.py                # full-stack e2e, no docker needed
```

The sim animates a slow sun curve (PV → battery/grid flows move; `--static`
freezes it). `harness_stack.py` runs real Prometheus + Alertmanager binaries
against the sim: scrape → rules → firing alert → ntfy webhook → federation.

## Quickstart (laptop bring-up, Phase 1)

### 1. Hardware (≈ €20–34)
1. **Waveshare "USB TO RS485"** (FT232RL + SP485EEN, screw terminals A+/B−/GND,
   hardware auto direction, onboard 120 Ω) — full wiring + Linux setup:
   **`docs/USB-RS485.md`**.
2. Cut a CAT5 patch cable. From the inverter's **RJ45 "Modbus" port** (the one the
   Deye documentation labels for remote monitoring — *not* the BMS-485 port, *not* the
   Meter-485 port):
   - RJ45 pin **7 → A+**, pin **8 → B−**, pin 3 or 4 → **GND** (recommended).
     With T568B colours that's the brown pair → A+/B−, white-green or blue → GND.
   - Other pins of that RJ45 are unused; leave them.
3. Termination: the adapter's onboard 120 Ω covers its end. Only for long/noisy
   runs, add a second 120 Ω across A–B at the inverter end.
4. Permissions on Arch: `sudo usermod -aG uucp $USER` (ttyUSB is `root:uucp`),
   and prefer the stable `/dev/deye-rs485` udev alias — both in `docs/USB-RS485.md`.

### 2. Verify the link (before the stack)
```sh
cd <repo> && uv venv .venv && uv pip install -e ".[dev]"        # once
.venv/bin/pvlogger calibrate check --port /dev/ttyUSB0           # slave 1, 9600 8N1
```
Expected: `device type : 0x0500 … OK`, sensible PV/battery/grid values matching the
**HMI screen** (that comparison is the calibration record — save it, Phase 1.4).

Troubleshooting, in order (LEDs first — **TXD blinks** = we transmit, **RXD
blinks** = the inverter answers):
1. **TXD blinks, RXD dark** → swap A↔B terminals (the #1 cause), check slave ID
   (HMI: System → Comms → Modbus SN), verify `/dev/ttyUSB0` (`dmesg` after
   plugging), check `--timeout 1.0`.
2. **RXD blinks but every frame fails CRC** → adapter echoes its own TX →
   retry with `--local-echo`.
3. **CRC errors / garbled values** → wrong baud (9600 8N1 is the Deye default),
   cable length > 10 m without termination, or another master on the wire.
4. **Wrong numbers on one value** → dump the range and compare against
   HMI: `pvlogger calibrate --port /dev/ttyUSB0 dump 586 10`.
5. `PermissionError` on the port → `sudo usermod -aG uucp $USER` (Arch).

### 3. Run the stack
```sh
cd stacks
cp .env.example .env                       # set GRAFANA_ADMIN_PASSWORD to something real
docker compose --profile hardware up -d --build   # pvlogger needs the dongle
# or without hardware yet: docker compose up -d   (everything except pvlogger)
```
- Grafana: `http://<host>:3000` (admin / your `.env` password) — dashboard
  "PV / Battery / Grid" is provisioned.
- Prometheus: `http://127.0.0.1:9090` (rules + alerts) · archive (permanent
  `*_day` dailies): `http://127.0.0.1:9091`.
- Jaeger UI: `http://127.0.0.1:16686` — search service `pvlogger`.
- ntfy: `http://<host>:8080` — subscribe on your phone with topic `pv`.
- Logger health: `curl -s localhost:9999/healthz`.

To enable traces (off by default, no overhead until enabled), set
`OTLP_ENDPOINT=http://jaeger:4317` in `stacks/.env`.

### 4. Alerts → phone
Already wired: Prometheus evaluates `stacks/prometheus/rules/alerts.yaml` and
pushes to Alertmanager → webhook → ntfy topic `pv` (alertmanager config:
`stacks/alertmanager/alertmanager.yml`). Just subscribe the phone app
(ntfy → add server `http://<host>:8080` → topic `pv`). The notification body is
the Alertmanager JSON — ugly but complete; swap in a prettier bridge later if
it bothers you.

## What's being measured

**Hot tier (every 5 s):** run state, PV1/PV2 power, battery SOC/V/A/power/temperature,
grid frequency, grid total power (±), inverter total power, load total power.

**Cold tier (every 60 s):** PV string V/I, grid V×3 and per-phase power, load V×3 /
per-phase power, inverter AC/DC temperatures, generator port, **daily energy
counters** (PV total & per string, battery charge/discharge, grid import/export,
load), **32-bit lifetime totals** (low-word-first), settings mirror (read-only:
max charge/discharge current, max sell power, work mode, battery control mode),
device type.

**Boot + daily:** inverter serial number (registers 3–7).

Metric naming: `deye_*` (inverter), `pvlogger_*` (self: up, success/errors by
reason, duration, last-success timestamp, identity). Gauges are used for
inverter counters (daily totals reset at midnight — Prometheus counters must be
monotonic; daily values are captured into **permanent** `deye_*_kwh_day` recording
rules instead, which is what powers year-over-year panels).

## Development

```sh
uv venv .venv && uv pip install -e ".[dev]"
.venv/bin/python -m pytest tests/            # unit + e2e: decode, map, poller, RTU-on-pty
.venv/bin/python tests/harness_stack.py      # real prometheus+alertmanager e2e (downloads binaries once into .harness/)
.venv/bin/pvlogger calibrate --port /dev/ttyUSB0 dump 0 64
```

Key files:
- `src/pvlogger/deye_sg05lp3.py` — the register map (single source of truth;
  citations at the top of the file). Off-by-one firmware variants: `--pdu-offset`,
  never hand-renumber.
- `src/pvlogger/modbus_rtu.py` — FC03-only transport, retries, error taxonomy
  (`timeout | crc | modbus | exception_response | no_response | connect |
  bad_address | io | error`).
- `src/pvlogger/metrics.py` — Prometheus store (1 metric = 1 name, labels applied
  at set-time, per prometheus_client rules).
- `src/pvlogger/main.py` — tiered poll loop, `/metrics` + `/healthz`, CLI.
- `src/pvlogger/sim.py` — fake Deye inverter on a pty (used by tests AND
  `pvlogger sim`; animate with a sun curve via `demo_tick`).

## Safety rules (non-negotiable)
- RS485 work is low-voltage signal work, but the inverter cabinet contains mains:
  only touch the comms compartment, never the AC section.
- **Never run a second master** on the bus while another logger is polling
  (Deye Cloud stick included). One master, full stop — see PLAN.md §6 risk table.
- Writes to the inverter (Phase 5, optional) are a separate, explicit decision;
  the current codebase cannot write.

## Status
- [x] Plan approved (v1.2, laptop-first) — `PLAN.md`
- [x] Logger core: map, transport, poller, metrics, tracing, CLI, tests (Phase 2)
- [x] Stack scaffolding: compose, prometheus rules/alerts, grafana provisioning,
      first dashboard (Phase 3 base)
- [x] Harness verified without hardware: pytest suite + `pvlogger sim` +
      `tests/harness_stack.py` (real Prometheus + Alertmanager → webhook)
- [ ] Phase 1: USB-RS485 + wiring + HMI calibration against the real inverter
- [ ] Phase 1.5: Deye-Cloud coexistence week
- [ ] Phase 3: dashboard polish with real data (incl. YoY panels on the archive)
- [ ] Phase 4: hardening (backups, firewall, host graduation Pi decision)
