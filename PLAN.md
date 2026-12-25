# PV Monitor — self-hosted telemetry for Deye SUN-10K-SG05LP3-EU-SM2 + Felicity FLA48230-EU

Status: **v1.4 — software built and tested without hardware; inverter bring-up next** · 2026-12-25

> **This is the plan, not the manual.** For how things work today see `README.md`.
> Where the text below differs, this is what was built:
>
> | Plan text | As built |
> |---|---|
> | `*_day` recording rules, federated | lifetime energy counters + SOC, federated; days and months are computed in the dashboard (why: OQ4) |
> | self-metrics `deye_exporter_up`, `deye_poll_*` | `pvlogger_up`, `pvlogger_poll_*` |
> | five dashboards incl. battery, inverter, hardware | four: Overview, Details, Energy history, System health |
> | logger as a systemd unit | container, compose profile `hardware` |
> | low-storage warning as a Grafana alert, days-of-headroom panel | Prometheus rules on the host's `/`; no headroom panel |
> | battery over-current at 200 A | 180 A for 5 min |
> | `stacks/jaeger/jaeger.yml`, extra recording rules, trace-to-metric links | not built, not needed so far |

## 1. Goal

Replace dependence on Deye Cloud with our own, fully local observability pipeline built
on open standards:

- **Metrics** → Prometheus (TSDB, long retention, alerting)
- **Dashboards / alerting UI** → Grafana
- **Traces** → OpenTelemetry SDK → **Jaeger**
- **Hardware** → RS485 (Modbus RTU) read from the inverter, via Raspberry Pi + USB-RS485
  (no soldering; an ESP32+MAX485 fallback is documented)
- Everything self-hosted, offline-capable, no third-party cloud anywhere in the loop.

## 2. What we know (verified)

### 2.1 Inverter — Deye SUN-10K-SG05LP3-EU-SM2

Three-phase low-voltage hybrid. Relevant facts:

| Item | Value |
|---|---|
| Protocol | Modbus **RTU**, RS485, 9600 baud, 8N1 |
| Slave ID | 1 (default, "Modbus SN" in HMI) |
| Function codes | FC03 read (all live data are holding registers); writes FC16 only |
| Device type | `0x0500` — three-phase LV hybrid (shared SG04LP3/SG05LP3 map) |
| 32-bit counters | two registers, **low word first** |
| Temperatures | raw = °C·10 + 1000 offset |
| Live registers | ~500–730 (status 500, daily energy 501–531, totals 504–535, temps 540–541, AC/DC) |
| Our port | RJ45 **"Modbus port"** (pins: 7/8 = 485_A/485_B, 3/6 = GND) — "for remote monitoring" per the official SM2 manual |
| Ports we must NOT use | **Meter-485** (inverter is master to the CT meter), **BMS 485/CAN** (inverter is master to the battery) |

Verified register map (sensors) — source cross-checked across `deye-modbus-ha`,
`kbialek/deye-inverter-mqtt`, `marklabs.pl` catalog, DIY Solar forum:

| Metric | Regs | Decode |
|---|---|---|
| Run state | 500 | 0 standby / 1 self-check / 2 normal / 3 alarm / 4 fault |
| PV1/V2 power, V, I | 672/673, 676–679 | W; 0.1 V; 0.1 A |
| Battery SOC / V / I / power / temp | 586–591 | %; 0.01 V; 0.01 A signed; W signed; (raw−1000)·0.1 °C |
| Grid V L1–L3, frequency | 598–600, 609 | 0.1 V; 0.01 Hz |
| Grid power L1–L3 / total | 616–618, 619 | W signed (+ import / − export) |
| Inverter power / frequency | 636, 638 | W signed; 0.01 Hz |
| Load power L1–L3 / total | 650–653 | W signed |
| Generator port | 661, 667 | 0.1 V; W signed |
| AC/DC temperature | 540–541 | (raw−1000)·0.1 °C |
| Daily energy: PV (tot/1/2), batt in/out, grid in/out, load | 501, 514–515, 520–521, 526, 529–531 | 0.1 kWh |
| Total energy: PV, batt in/out, grid in/out, load (32-bit) | 534/535, 516/517, 518/519, 522/523, 524/525, 527/528 | 0.1 kWh, low word first |

**Read-only rule:** the logger only ever uses FC03. We know the dangerous writable
registers (80 on/off, 108–109 current limits, 142 work mode, 146–177 TOU, 98–103 battery
protection) and deliberately avoid writing them. Control (phase 5, optional) is a separate,
explicit decision.

### 2.2 Battery — Felicity Solar FLA48230-EU

51.2 V, 11.8 kWh (230 Ah) LiFePO4, CAN + RS485 communication, built-in BMS/display,
Deye-compatible (protocol "00"/"12" in the inverter's lithium mode). It talks to the
inverter as a **slave on the BMS bus**. Consequences:

- We get battery SOC, voltage, current (±), power (±), temperature, cycle count and fault
  visibility **via the inverter's register map** — no need to attach to the battery.
- Cell-level detail (per-cell V, internal temps) is not exposed on the inverter's bus.
  The Felicity pack's own BMS detail is only reachable via its WiFi/FSolar cloud — rejected
  for independence reasons. Accept this trade-off (documented).
- Battery-specific health proxies we *can* monitor: SOC floor/ceiling behaviour, charge
  current tapering, temperature vs. season, charge/discharge ratios (derived metrics).

### 2.3 Existing loggers / projects to study (not depend on)

- `kbialek/deye-inverter-mqtt` — SG04LP3/SG05LP3 metric groups, "publish on change" (logger
  refreshes readings slowly; direct Modbus reads are fresher)
- `FMDHET/deye-inverter-modbus-master` — ESP32-C3 + MAX485 bridge, SG04LP3, three-tier
  polling (2s/6s/…), read-only
- `nchornii/deye-modbus-mqtt-esp8266` — €10 ESP8266 reference build, read-only by design
- `VMrenato/homeassistant-deye-tcan485-esphome` — wiring/polarity gotchas (A/B swap), LilyGO T-CAN485
- `deye-modbus-ha` — the full SG05LP3 sensor+control YAML we cross-checked above
- `Timdebruijn/heliograph` — ESP32 firmware with native `/metrics` Prometheus endpoint

None of them are the Prometheus+OTel+Jaeger stack we want, so we build the logger in this
repo; we reuse their **register maps and polling wisdom**, not their runtimes.

## 3. Architecture

```
            RS485, 9600 8N1, slave 1
 Deye SUN-10K ──────────────────────────▶ pvlogger (Python, Pi)
 SG05LP3                        (FC03 only) │
   │ CAN (batt is slave)        reads: PV, batt, grid,
   ▼                           load, energy, state, temps
 Felicity FLA48230              ┌──────────┼──────────────────┐
                                │          │                  │
                     /metrics   │  OTLP traces       /healthz
                     (Prometheus)│   (OTel SDK)
                                ▼          ▼
                    ┌───────────────┐   ┌────────┐
                    │  Prometheus   │   │ Jaeger │  (OTLP native)
                    │  v3 + alerts  │   └───┬────┘
                    └──────┬────────┘       │
                    /metrics API            │ query API
                          ▼                 ▼
                    ┌────────────────────────────┐
                    │           Grafana           │
                    │ dashboards + alert rules   │
                    └────────────────────────────┘
```

All-in-one compose stack on a **Raspberry Pi 5 (8 GB)**:
`pvlogger` (systemd, native) + `node_exporter`, `prometheus`, `grafana`, `jaeger`,
`ntfy` (Docker Compose). No MQTT broker needed — the logger pushes exactly what is wanted,
and Jaeger/Prometheus speak OTel-native formats directly. ntfy serves as the local push
channel for Grafana alerts (LAN-only, self-hosted, phone app receives).

**Alternative logger hardware (fallback / preference switch):**
ESP32 + MAX485 module (e.g. `FMDHET/deye-inverter-modbus-master` or `heliograph`)
published MQTT/HTTP instead — only if the Pi approach proves flaky or the user prefers
a standalone, always-on sensor. **Note:** only ONE master may poll the inverter bus at a
time — the alternatives are *switches*, not running in parallel.

## 4. Plan

### Phase 0 — Decisions & environment — **DECIDED (2026-11-29)**
- **OQ1 Host:** bring-up on the **Omarchy Arch Linux laptop** (has a USB port; same OS as the dev host) — no extra hardware to validate the whole chain. **The Raspberry Pi 5 (8 GB) + SSD order is ON HOLD**: only place it once the laptop setup has proven itself for a few days and we want a dedicated, always-on, low-power host.
- **OQ2 Deye Cloud:** **test coexistence first** — run our poller alongside the cloud logger for ~1 week (bus-collision watch on both sides, per §6 decision matrix); pull the stick only if we choose full independence later.
- **OQ3 Alerts:** **self-hosted push via ntfy** (ntfy container in the same compose, LAN-only) — *implementation note (v1.3): delivered as Prometheus → Alertmanager → ntfy webhook, since Prometheus alert rules need an alertmanager to go anywhere; Grafana's ntfy contact point remains an optional alternative path.*
- **OQ4 Retention:** **two-tier** —
  - detailed telemetry: **≥ 30 days required → set to 90 days** (`storage.tsdb.retention.time: 90d`);
  - **daily aggregates: never deleted** — *implementation note (v1.3): Prometheus has no per-series retention (there is no `--retention.keep` flag); a second small Prometheus (`prometheus-archive`, retention 10y) federates the permanent series. *Changed in v1.4: these are the inverter's lifetime energy counters + SOC instead of `*_day` recording rules. The rules took a 15-min max of counters that reset at midnight, so a sunny day's total leaked into the following day; differences of lifetime counters have no such edge;*
  - **low-storage warning:** Grafana alert on `node_filesystem_avail_bytes{mountpoint=~"/boot|/var/data"}` < 10 % of size for 15 min (severity warn) / < 5 % (crit), pushed via ntfy; plus an "estimated days of headroom at current growth rate" panel on the Hardware dashboard.
  - *(superseded in v1.4, see above)* Daily-aggregate recording rules (eval 15 min): `deye_pv_kwh_day`, `deye_batt_charging_kwh_day`, `deye_batt_discharging_kwh_day`, `deye_grid_import_kwh_day`, `deye_grid_export_kwh_day`, `deye_load_kwh_day`, `deye_min_battery_soc_day`, `deye_max_battery_soc_day` (derived from the inverter's daily counters — they reset at midnight, so max-over-the-day = that day's value).
- OQ5 still on-site: confirm CT/meter wiring at the inverter (Phase 1.4).

### Phase 1 — Hardware bring-up (half day, in front of the cabinet, **on the laptop**)
Bring-up host = the Omarchy laptop (USB port, parked near the inverter). The whole
compose stack runs there for the first weeks — the point is to prove everything
before ordering anything.
1. USB-RS485 adapter (CP2102/FTDI, auto-flow preferred) + cut CAT5 cable:
   RJ45 pins 7→A, 8→B, (3 GND) into the inverter "Modbus port".
2. Test from the laptop (USB-RS485 plugged into it):
   `modbus_poll`/our `pvlogger calibrate` reads reg 0 (expect device type) and reg 500
   (run state) — validate slave ID, A/B polarity (swap if silence), baud.
   If the inverter isn't within USB reach, extend on the USB side (≤ 3 m) rather
   than stretching the RS485 pair.
3. Verify battery data is present (regs 586–591 sensible: 44.8–58 V, SOC 0–100).
4. Cross-check 5–6 values against the HMI screen (calibration record, screenshot).
5. **Coexistence test:** run our poller with the Deye Cloud logger attached 1h; watch
   for dropped frames on both sides. Decision: keep / remove the stick (see OQ2).
6. Safety notes documented: signals only, no mains work; inverter powered (RS485 is
   isolated low-voltage logic) but fingers stay clear of the AC compartment.

### Phase 2 — `pvlogger` core (1–2 days, repo work)
Repo layout:

```
pv_monitor/
├── PLAN.md  README.md  pyproject.toml
├── src/pvlogger/
│   ├── main.py          # loop: tiered polling, graceful shutdown
│   ├── deye_sg05lp3.py  # data-driven register map + decoders (from §2.1, with source citations)
│   ├── modbus_rtu.py    # pyserial/pymodbus transport, retries, CRC/timeout accounting
│   ├── metrics.py       # prometheus_client registry, Prometheus naming conventions
│   ├── tracing.py       # OTel SDK: tracer "pvlogger", OTLP export to Jaeger
│   ├── sim.py           # fake Deye inverter on a pty (`pvlogger sim`; shared with tests)
│   └── (calibrate is a main.py subcommand: check / dump <start> <count>)
├── stacks/
│   ├── docker-compose.yml
│   ├── prometheus/{prometheus.yml, rules/*.yaml}
│   ├── grafana/provisioning/{datasources,dashboards}/*.json
│   └── jaeger/jaeger.yml
└── tests/{test_decode.py, test_poller.py (fake Modbus slave in-thread)}
```

- Tiered polling: **hot set** (PV/batt/grid/load power, SOC, state, frequencies) every 5 s;
  **cold set** (voltages, temps, daily/total energy, settings mirror) every 60 s;
  **info** (serial, rated power, firmware) at boot+daily.
- Metrics (Prometheus best practices): `pv_power_w{string="1"}`, `battery_soc_percent`,
  `battery_power_w` (signed: +discharge), `grid_power_w_total` (signed: +import),
  `load_power_w_total`, `inverter_power_w_total`, `*_temperature_c`,
  `pv_energy_kwh{range="today"/"total"}` etc., plus self-metrics:
  `deye_exporter_up`, `deye_poll_success_total`, `deye_poll_errors_total{reason}`,
  `deye_poll_duration_seconds`, `deye_last_poll_success_timestamp_seconds`.
- Traces: one trace per polling cycle (`deye.poll`), spans per register block with
  attributes (address range, n_regs, crc_errors, duration, result) → Jaeger.
  This is where Jaeger earns its place: bus debugging, decode regressions, latency.
- systemd unit (native) with watchdog; Docker image for optional containerized run.
- Tests: decode vectors (32-bit low-high, temps, signed), poller against fake slave,
  no-write guarantee (assert FC03 only in transport mock).

### Phase 3 — Stack & dashboards (1 day)
- `docker-compose.yml`: prometheus (v3), prometheus-archive (federated `*_day`
  series, ~forever retention), grafana, jaeger (v2 all-in-one), alertmanager
  (→ ntfy webhook), node_exporter, ntfy; volumes for all state; sensible defaults.
- **Prometheus config:** retention `90d` for detailed data; the permanent
  `*_day` recording-rule series are federated into `prometheus-archive`
  (retention 10y) for year-over-year comparison; scrape configs;
  **alert rules**:
  inverter_state != normal (warn) / == fault (crit), battery SOC < low setpoint,
  battery temp > 45 °C, inverter DC temp > 60 °C, grid frequency out of 49.5–50.5 Hz,
  `deye_exporter_up == 0` (data stale), `abs(battery_current_a)` > 200 A (over current),
  **storage headroom**: free space on the data volume < 10 % (warn) / < 5 % (crit).
- Recording rules: `self_consumption_ratio`, `battery_charge_rate_kw`,
  `net_grid_flow_kw`, and the **permanent `*_kwh_day` / `*(_min|max)_soc_percent_day`
  daily aggregates** (§Phase 0, OQ4).
- Grafana: provisioning (datasources auto — prom, prom-archive, Jaeger;
  ntfy contact point optional since alerts route via Alertmanager), dashboards:
  **Overview power-flow** (PV → home/battery/grid with live values + daily totals),
  **Battery** (SOC history, charge/discharge, temp, health proxies),
  **Inverter** (state, temps, per-phase grid, frequencies, faults),
  **Energy year-over-year** (from the permanent `*_kwh_day` series: monthly heat-map +
  year-vs-year comparison panels — the reason the daily tier is never deleted),
  **Hardware** (Pi: CPU, disk, temperature, net, retention headroom panel).
- Correlate: Grafana trace→log/metric links via trace ID in `deye_poll_*` metrics;
  Jaeger data source configured so poll spans are browsable next to the Grafana graphs.

### Phase 4 — Hardening & independence (1 day)
- Off-by-design: bind all UIs to LAN, Grafana auth required, firewall (no WAN inbound).
- Retention & backup: TSDB retention per OQ4; nightly restic/rclone of TSDB + configs
  and Grafana provisioning to a second disk/NAS (self-managed).
- Watchdog: systemd Restart+TimeoutStop, `deye_exporter_up` alert covers process death.
- Update story: pinned versions in compose; `pvlogger` is in this repo (versioned,
  tested) — upgrades = pull + restart.
- Optional: small UPS behind the Pi (cheap 24 V battery module) so a brownout doesn't
  reset the logger mid-poll.
- Runbook page in README: swap A/B polarity, CRC storm → 120 Ω termination + shield
  ground at inverter side, no-response → slave ID / baud / port check,
  Deye-Collisions → which logger is the master.
- **Host graduation:** after ~1–2 weeks of clean laptop operation, decide: keep the
  laptop always-on (cheapest, but lid/battery concerns), order the Pi 5 (dedicated,
  ~1 W idle), or a spare x86 box. The software is host-agnostic — the move is a
  30-minute redeploy (compose + systemd unit).

### Phase 5 — Stretch (only after approval, separate decision each)
- **Control**: explicit CLI/Grafana actions to write FC16 (max export power 143, work
  mode 142, TOU 146–177) with read-modify-write and HMI diff. Gated by an `--allow-writes`
  flag that defaults OFF.
- **Loki** for service logs → complete LGTM in Grafana (OTel collector as the single
  entrypoint for traces+logs+metrics if desired).
- **ESP32 reference build** as standalone fallback logger (replaces, not duplicates).
- **Battery deep-telemetry** via Felicity WiFi (rejected by default = cloud; documented).
- Optional extra sensors (electrical room temp/humidity via ESP32) into the same stack.

## 5. Bill of materials

**Now (to start this week, laptop bring-up):**

| Item | Qty | ~Price (EU) |
|---|---|---|
| USB-RS485 adapter — **purchased: Waveshare "USB TO RS485"** (FT232RL, auto-direction, 120 Ω onboard; wiring/setup → `docs/USB-RS485.md`) | 1 | €15–30 |
| CAT5 patch cable (cut, for A/B/GND to RJ45) | 1 | €2 |
| 120 Ω termination resistors (if bus > 10 m) | 2 | €2 |
| **Subtotal** | | **≈ €20–34** |

**On hold (order only after the laptop proves itself, see Phase 4 graduation):**

| Item | Qty | ~Price (EU) |
|---|---|---|
| Raspberry Pi 5 (8 GB) | 1 | €80–100 |
| NVMe HAT + 256 GB NVMe SSD (or USB-C SSD) | 1+1 | €60–80 |
| 52–65 W USB-C PSU (official) | 1 | €25–30 |
| Pi 5 active case | 1 | €15–30 |
| *(fallback)* ESP32-C3 Super Mini + MAX485 module | — | €8 |
| *(optional)* Pi UPS module | 1 | €25–40 |

## 6. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Two Modbus masters on one bus (us + Deye Cloud logger) → frame collisions | Phase 1.5 coexistence test for ~1 week (Deye Cloud stays up); then decision: keep (accept possible drops) or pull the stick (full independence, Deye Cloud off) |
| Wrong register map for sub-variant/firmware | Read reg 0 first (device type 0x0500 expected); calibrate vs HMI before trusting; maps are data-driven with citations so a fix is a one-line YAML/data edit |
| Accidental inverter control side effects | Logger is FC03-only by transport design + enforced in tests; writes are a Phase 5 opt-in |
| No data at all after wiring | Checkpoint procedure (slave ID → A/B polarity → baud → port choice); document runbook in Phase 4 |
| Pi dies → no monitoring | node_exporter + `deye_exporter_up` alert; Phase 5 standalone ESP32 fallback; (two masters can't run in parallel — fallback replaces the Pi logger) |
| Trace overhead at 5 s cadence on a Pi | Batched OTLP export, tiny span volume; measurable in Jaeger itself |
| Felicity cell-level telemetry unavailable | Accepted trade-off, documented in §2.2 |

## 7. Open questions — status (all answered 2026-11-29)

1. **Host:** new Raspberry Pi 5 (8 GB) — see BOM in §5.
2. **Deye Cloud:** test coexistence alongside for ~1 week; re-decide after seeing bus behaviour.
3. **Alerts:** Prometheus → Alertmanager → self-hosted ntfy push (v1.3).
4. **Retention:** detail ≥ 30 d (set to 90 d), daily aggregates **permanent** via
   `prometheus-archive` federation, low-storage warning implemented.
5. **Metering:** CT/meter presence to be confirmed on site during Phase 1.

## 8. Sources

- Deye SM2 user manual (official PDF, deyeinverter.com): port pinouts (BMS/Meter/Modbus RJ45), logger DB9/USB interfaces
- modbusmanager.com Deye/Sunsynk/Growatt guide: FC03-only, 9600 8N1, low-word-first, port roles
- `github.com/Developer089/deye-modbus-ha` — SG05LP3 sensor+control YAML (cross-checked)
- `github.com/kbialek/deye-inverter-mqtt`, `github.com/FMDHET/deye-inverter-modbus-master`,
  `github.com/nchornii/deye-modbus-mqtt-esp8266`, `github.com/VMrenato/homeassistant-deye-tcan485-esphome`,
  `github.com/Timdebruijn/heliograph` — polling tiers, polarity gotchas, read-only design
- marklabs.pl Deye register catalog (SG05LP3 coverage, dangerous-write warnings)
- diysolarforum.com SG05LP3 Modbus threads (BMS port ≠ monitor port; 3-phase map differs from 1-phase)
- Felicity Solar FLA48230-EU datasheet + beltrona.de compatibility notes (Deye protocol 00/12, CAN)
- Grafana docs: Jaeger data source (preinstalled, standalone plugin ≥13.2); Tempo data source as future alternative
