# pv_monitor

**See what your Deye solar inverter is doing, on your own computer, without the cloud.**

pv_monitor reads a Deye three-phase hybrid inverter over a cable and shows solar, battery,
grid and house power in Grafana. It keeps your energy history for years and sends alerts to
your phone. Nothing leaves your network.

![Overview dashboard with simulated data](docs/img/overview.png)

<sub>Simulated data from the built-in demo.</sub>

> **Status: early.** Everything is tested against a simulated inverter, **not yet against a
> real one**. The logger only reads and cannot change inverter settings. If you try it on
> real hardware, please [report how it went](https://github.com/44quants/pv_monitor/issues),
> and remove your inverter's serial number from anything you post.

**Start here:** [try the demo](#try-it-with-zero-hardware) (no hardware needed) ·
[connect a real inverter](#connect-the-real-inverter) ·
[something is wrong](#troubleshooting)

## What you get

- **Four dashboards:** live overview, details, energy history and system health
- **History that stays:** 90 days of detail, and energy per day, month and year for 10 years
- **Phone alerts** through your own [ntfy](https://ntfy.sh) server: faults, overheating,
  low battery, lost connection, full disk
- **Honest gaps:** when the inverter stops answering you see "No data", never old values
- **Open standards:** Modbus RTU, Prometheus, Grafana and OpenTelemetry, so every part can be
  replaced

## Will it work with my inverter?

| Inverter | Expectation |
|---|---|
| Deye SUN-10K-SG05LP3-EU-SM2 | The model it was written for |
| Other Deye SG04LP3 and SG05LP3 three-phase low-voltage models, 5 to 12 kW | Should share the same registers, untested |
| Single-phase, high-voltage or other brands | No, their registers differ |

`pvlogger calibrate check` reads the device type and tells you whether it matches.
Battery data comes through the inverter, so the battery's brand shouldn't matter.

You need a Linux computer that stays on, Docker with the compose and buildx plugins, and for
real data a USB-RS485 adapter and a network cable. Python 3.11+ and
[uv](https://docs.astral.sh/uv/) are needed for the command-line tool.

## Try it with zero hardware

The complete stack against a simulated inverter. On Arch, install Docker with
`sudo pacman -S docker docker-compose docker-buildx`.

```sh
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"      # once, then log out and in

git clone https://github.com/44quants/pv_monitor.git
cd pv_monitor/stacks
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

> **Safety.** The Modbus cable carries only low-voltage signals, but the inverter cabinet
> contains mains voltage and battery power. Touch only the communication compartment. If you
> aren't sure, ask an electrician. Run **one** Modbus master per port, see the
> [wiring guide](docs/USB-RS485.md#one-master-full-stop).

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
(battery and grid).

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

**Keep it inside your home network.** ntfy has no login, so anyone on your network can read
and send alerts. Never forward these ports to the internet; use a VPN such as WireGuard for
access from outside.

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

![Details dashboard with simulated data](docs/img/details.png)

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

How it is built and why: [docs/DESIGN.md](docs/DESIGN.md).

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

## Not tested yet

- a real inverter, and the Deye Cloud stick connected at the same time
- the Docker engine itself: the full stack ran on podman with Docker Compose
- alerts on a real phone

## Support

This is a personal project, and **support is best effort**: I read issues when I have time,
and can't promise answers, fixes or dates. Bug reports, test results from real inverters and
pull requests are welcome.

It comes without any warranty. You connect it to your inverter at your own risk. The project
isn't affiliated with Deye or any other manufacturer named here.

## Licence

Copyright (C) 2026 Krzysztof Suchcicki

[GNU AGPL, version 3 or later](LICENSE). You may use, change and share it. If you distribute a
modified version, or let others use one over a network, offer them its source code under the
same licence.

The projects that helped with the register map are credited in
[docs/DESIGN.md](docs/DESIGN.md#sources). Part of
[44quants](https://github.com/44quants).
