# pv_monitor

Self-hosted telemetry for the home PV system — **100% local, zero cloud**:

| Piece | What it is |
|---|---|
| Inverter | Deye SUN-10K-SG05LP3-EU-SM2 (3-phase hybrid, SG05LP3 register map) |
| Battery | Felicity Solar FLA48230-EU (11.8 kWh LFP — battery data via inverter Modbus map) |
| Logger | `pvlogger` — Modbus **RTU read-only (FC03)** logger → Prometheus metrics + OpenTelemetry traces |
| Stack | Prometheus (alerts + 90d retention), prometheus-archive (permanent energy history via federation), Grafana, Jaeger (poll traces), Alertmanager → ntfy push, node-exporter |

**Start here:** [see it running in 5 minutes](#try-it-with-zero-hardware) (no hardware) ·
[connect the real inverter](#connect-the-real-inverter) ·
[something is wrong](#troubleshooting)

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
docs/USB-RS485.md      adapter, wiring to the inverter, Linux setup, LED cheat sheet
PLAN.md                the approved plan (phases, risks, sources)
```

## Try it with zero hardware

The complete stack against a simulated inverter. You need Docker with the compose
and buildx plugins (Arch: `sudo pacman -S docker docker-compose docker-buildx`):

```sh
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"      # once, then log out and in

cd stacks
cp .env.example .env                 # set GRAFANA_ADMIN_PASSWORD
docker compose -f docker-compose.demo.yml up -d --build
```

Open <http://localhost:3000> and log in as `admin` with your password: you land on the
live overview. Numbers appear within about 30 seconds and the charts then fill from the
right. A simulated day lasts 24 minutes, so energy counters run 60× faster than the
power readings suggest.

```sh
docker compose -f docker-compose.demo.yml down -v    # remove the demo and its data
```

The demo is a separate compose project with its own volumes, so it never mixes with real
data. It uses the same ports as the real stack: run one at a time.

Without Docker, only the logger:

```sh
uv venv .venv && uv pip install -e ".[dev]"          # once, in the repo root
.venv/bin/pvlogger demo                              # → http://localhost:9999/metrics
```

## Connect the real inverter

### 1. Wire it
Follow **[`docs/USB-RS485.md`](docs/USB-RS485.md)**. In short: Waveshare "USB TO RS485",
a cut CAT5 cable in the inverter's RJ45 labelled **"Modbus"** (not BMS, not Meter-485),
pin **7 → A+**, pin **8 → B−**, pin **3 → GND**.

### 2. Verify the link before starting the stack
```sh
uv venv .venv && uv pip install -e ".[dev]"                      # once
.venv/bin/pvlogger calibrate check --port /dev/ttyUSB0           # slave 1, 9600 8N1
```
Expected: `device type : 0x0500 … OK`, and PV/battery/grid values that match the
inverter's **own screen**. Pay attention to the two signs it asks you to confirm
(battery and grid). Save the output as the calibration record (PLAN.md Phase 1.4).

If it prints `FAILED (…)`, the message says what to try next.

### 3. Run the stack
Docker is set up as in the demo above.
```sh
cd stacks
cp .env.example .env     # set GRAFANA_ADMIN_PASSWORD, and DEYE_PORT if not /dev/ttyUSB0
docker compose --profile hardware up -d --build
```
Without `--profile hardware` everything except the logger starts; the `TelemetryStale`
alert then fires after 3 minutes, as it should.

| What | Where | Reachable from |
|---|---|---|
| **Dashboards** (Grafana, `admin` / your password) | `http://<host>:3000` | LAN |
| **Phone alerts** (ntfy, topic `pv`) | `http://<host>:8080` | LAN, no login |
| Prometheus, 90 days of detail | `http://localhost:9090` | this machine |
| Prometheus archive, permanent energy history | `http://localhost:9091` | this machine |
| Alertmanager | `http://localhost:9093` | this machine |
| Jaeger, one trace per poll | `http://localhost:16686` | this machine |
| Logger | `http://localhost:9999/healthz` and `/metrics` | this machine |

Traces are off by default; set `OTLP_ENDPOINT=http://jaeger:4317` in `stacks/.env`.

### 4. Get alerts on your phone
Install the ntfy app, add a subscription, choose "use another server" with
`http://<host>:8080`, topic `pv`. Send yourself a test:
```sh
curl -d "It works" http://localhost:8080/pv
```
Alerts arrive with a readable title, an explanation, and a priority matching their
severity (`stacks/ntfy/templates/pv.yml`). Rules: `stacks/prometheus/rules/alerts.yaml`.
On iOS, self-hosted ntfy delivers instantly only with extra setup, see the
[ntfy docs](https://docs.ntfy.sh/config/#ios-instant-notifications).

## The dashboards

| Dashboard | Answers |
|---|---|
| **Overview** (home page) | What is happening right now, and today so far? |
| **Details** | Strings, battery, phases, temperatures, inverter state and settings |
| **Energy history** | Per day and month, self-sufficiency, comparison with last year |
| **System health** | Is the monitoring itself healthy? Failed reads, alerts, disk |

Signs: battery **+** discharging / **−** charging, grid **+** importing / **−** exporting.
When the inverter stops answering, values disappear and the overview says "No data";
old readings are never shown as live.

## Everyday operation

```sh
cd stacks
docker compose --profile hardware ps                     # status
docker compose --profile hardware logs -f pvlogger       # follow the logger
docker compose --profile hardware up -d --build          # apply changes / update
docker compose --profile hardware down                   # stop; data is kept
```

**Never add `-v` to `down` on the real stack**: it deletes the volumes, including the
permanent energy history. To back that up, stop the archive for a moment:

```sh
docker compose stop prometheus-archive
docker run --rm -v pv_monitor_pvarchive:/data:ro -v "$PWD":/backup alpine \
  tar czf /backup/pvarchive-$(date +%F).tar.gz -C /data .
docker compose start prometheus-archive
```

`GRAFANA_ADMIN_PASSWORD` only applies to the very first start. Later:
`docker compose exec grafana grafana cli admin reset-admin-password <new>`.

**Disk use on btrfs** (Omarchy's default): `du` under-reports Prometheus data, because
btrfs keeps preallocated space reserved. Trust `df` or the "Disk free" tile. The compose
file limits this with `--storage.tsdb.max-block-chunk-segment-size=32MB`; keep that flag.

## Troubleshooting

| Symptom | What to do |
|---|---|
| `permission denied … docker.sock` | `sudo usermod -aG docker $USER`, then log out and in |
| `set GRAFANA_ADMIN_PASSWORD in .env` | `cp .env.example .env` inside `stacks/` and set it |
| `error gathering device information … /dev/ttyUSB0` | adapter not plugged in, or a different `DEYE_PORT` |
| `port is already allocated` | the demo or another program uses it: `ss -ltnp`; stop the demo with `down` |
| Overview says "No data" | `docker compose --profile hardware logs pvlogger`, then `calibrate check` as below |
| Phone cannot reach `<host>` | same Wi-Fi? Then check the firewall on the host (Omarchy enables ufw) |

**Inverter link.** Stop the logger first (`docker compose --profile hardware stop pvlogger`,
one master at a time), then run `pvlogger calibrate check`:

1. `timeout`, TXD LED blinks, RXD stays dark → swap A+ and B− (the most common cause),
   then check the slave id (inverter: Modbus SN) and that it is the "Modbus" socket.
2. `timeout` although RXD blinks → answers arrive damaged: baud rate, termination on a
   long cable, a second bus master, or an echoing adapter (`--local-echo`).
3. `connect` → device missing or no permission; the message tells which.
4. One value is wrong → compare raw registers with the inverter's screen:
   `pvlogger calibrate --port /dev/ttyUSB0 dump 586 10`.

LED table and more: [`docs/USB-RS485.md`](docs/USB-RS485.md).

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
monotonic). The **lifetime** counters are copied to the permanent archive, and the
Energy history dashboard derives every day, month and year from them. A gauge is only
exported while it holds a real reading.

## Development

```sh
uv venv .venv && uv pip install -e ".[dev]"
.venv/bin/python -m pytest tests/            # unit + e2e: decode, map, poller, RTU-on-pty, configs
.venv/bin/python tests/harness_stack.py      # real prometheus+alertmanager e2e (downloads binaries once into .harness/)
.venv/bin/pvlogger calibrate --port /dev/ttyUSB0 dump 0 64
```

Key files:
- `src/pvlogger/deye_sg05lp3.py` — the register map (single source of truth;
  citations at the top of the file). Off-by-one firmware variants: `--pdu-offset`,
  never hand-renumber.
- `src/pvlogger/modbus_rtu.py` — FC03-only transport, retries, error taxonomy
  (`timeout | modbus | exception_response | no_response | connect |
  bad_address | io | error`).
- `src/pvlogger/metrics.py` — Prometheus store (1 metric = 1 name, labels applied
  at set-time, per prometheus_client rules).
- `src/pvlogger/main.py` — tiered poll loop, `/metrics` + `/healthz`, CLI.
- `src/pvlogger/sim.py` — fake Deye inverter on a pty (used by tests AND
  `pvlogger sim`; animated by `DemoDay`, energy-balanced).

## Safety rules (non-negotiable)
- RS485 work is low-voltage signal work, but the inverter cabinet contains mains:
  only touch the comms compartment, never the AC section.
- **Never run a second master** on the bus while another logger is polling
  (Deye Cloud stick included). One master, full stop — see PLAN.md §6 risk table.
- Writes to the inverter (Phase 5, optional) are a separate, explicit decision;
  the current codebase cannot write.

## Status

**Tested:** the whole stack against the simulated inverter, including the `hardware`
profile with a simulated serial device, an outage with its alert, and the energy history
against a year of known data. That ran on podman with Docker Compose.
**Not tested yet:** the real inverter, the Docker engine itself, and a real phone.

- [x] Plan approved (v1.2, laptop-first) — `PLAN.md`
- [x] Logger core: map, transport, poller, metrics, tracing, CLI, tests (Phase 2)
- [x] Stack scaffolding: compose, prometheus rules/alerts, grafana provisioning,
      first dashboard (Phase 3 base)
- [x] Dashboards: overview, details, energy history, system health
- [x] Harness verified without hardware: pytest suite + `pvlogger sim` +
      `tests/harness_stack.py` (real Prometheus + Alertmanager → webhook)
- [x] All containers run together against the simulated inverter
- [ ] Phase 1: USB-RS485 + wiring + HMI calibration against the real inverter
- [ ] Phase 1.5: Deye-Cloud coexistence week
- [ ] Phase 3: check the dashboards against real data
- [ ] Phase 4: hardening (backups, firewall, host graduation Pi decision)
