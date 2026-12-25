# USB↔RS485 adapter — Waveshare "USB TO RS485"

The bus-side hardware for `pvlogger`. This document covers wiring to the
inverter, Linux setup on the Omarchy laptop, and troubleshooting.

Source: <https://www.waveshare.com/wiki/USB_TO_RS485>

## When the adapter arrives — checklist

```sh
# 1. permissions (once, then log out/in)
sudo usermod -aG uucp "$USER"
# 2. stable device name (once) — udev rule in §3 below -> /dev/deye-rs485
# 3. wire it: RJ45 "Modbus" port pin 7 -> A+, pin 8 -> B-, pin 3 -> GND
#    (T568B: brown pair = A+/B-, white-green = GND)
# 4. verify:
.venv/bin/pvlogger calibrate check --port /dev/deye-rs485
```

Expected: `device type : 0x0500 … OK` + values matching the HMI screen.
Details for each step below; if it misbehaves → troubleshooting table at
the bottom.

## The adapter

| Spec | Value | Why it matters to us |
|---|---|---|
| Chip | Original **FT232RL** + SP485EEN | `ftdi_sio` is in every Linux kernel — no driver install, appears as `/dev/ttyUSB*` |
| RS485 pins | **A+, B-, GND** screw terminals | Maps 1:1 to the inverter's Modbus pins |
| Direction | **hardware automatic** | No RTS/DTR toggling needed — pymodbus does none; the "dumb" adapters that need GPIO direction control are the ones to avoid |
| Baud | 300–921600 bps | Deye default 9600 8N1 is trivially in range |
| Protection | TVS, 15 kV ESD, 600 W surge, 200 mA self-resetting fuse, onboard **120 Ω** resistor | Surge-safe near the inverter cabinet; the onboard resistor doubles as bus termination |
| LEDs | **PWR / TXD / RXD** | Free diagnostics — see the LED table below |
| Range | RS485 ≤ ~1200 m (low baud), USB ≤ ~5 m | Keep the long run on the RS485/CAT5 side, never on USB |

### The chain

```
 laptop                                        inverter
┌──────────┐  USB-A   ┌───────────────┐  CAT5   ┌─────────────────┐
│ pvlogger │◀────────▶│  Waveshare    │◀───────▶│ RJ45 "Modbus"   │
│ (master) │  ≤5 m    │ USB TO RS485  │ ≤1200 m │ port (slave 1)  │
└──────────┘          │  screw terms: │         └─────────────────┘
                      │   A+  B-  GND │            NOT Meter-485,
                      └───────────────┘            NOT BMS-485/CAN
```

## Wiring — inverter RJ45 "Modbus" port → screw terminals

The Deye SM2 chassis has several RJ45 sockets. Use **only** the one labelled
**"Modbus"** (remote monitoring). Do **not** use `Meter-485` (inverter is the
master to the CT meter) or `BMS-485/CAN` (inverter is the master to the
battery) — see PLAN.md §2.1. The sockets look identical but are wired
differently: on `Meter-485` pin 3 carries **+5 V**, on `BMS` pin 4 is a CAN
line. Read the label twice before plugging in.

Cut one end off a CAT5 patch cable. With standard **T568B** colouring the
Modbus pins are the **brown pair** — A and B stay twisted together, which is
exactly what RS485 wants:

| RJ45 pin | T568B wire | Signal | Screw terminal |
|---|---|---|---|
| 7 | white-brown | RS485_A | **A+** |
| 8 | brown | RS485_B | **B−** |
| 3 | white-green | GND | **GND** |

Source: Deye SUN-3-12K-SG05LP3-EU-SM2 user manual, Appendix I, "RJ45 Port Pin of
Modbus port". Pins 2/7 are both A, 1/8 both B, 3/6 both GND; 4 and 5 are not
connected.

```
 RJ45 plug (clip down, contacts facing you)
 ┌───┬───┬───┬───┬───┬───┬───┬───┐
 │ 1 │ 2 │ 3 │ 4 │ 5 │ 6 │ 7 │ 8 │      T568B colours:
 └───┴───┴─┬─┴───┴───┴───┴─┬─┴─┬─┘        7 = white-brown ─┐
           │               │   │          8 = brown       ─┤ brown PAIR
           │               │   │                          │ (twisted together —
           │               │   └──────▶ screw term B-      │  the RS485 pair)
           │               └──────────▶ screw term A+     ─┘
           └──────────────────────────▶ screw term GND (pin 3, white-green)
```

```
 CAT5 (cut end)                Waveshare screw terminals
                                    ┌─────────┐
 white-brown ──────────────────────▶│  A+     │
 brown       ──────────────────────▶│  B-     │
 white-green ──────────────────────▶│  GND    │
                                    └─────────┘
   (strip ~4 mm, screw down — no connector needed)
```

- Strip ~4 mm, insert, tighten. No crimp connector needed — the terminals are
  screw-down.
- Leave the other CAT5 wires unconnected; trim them or fold back.
- If your cable is T568A the colours differ — verify pin numbers with a
  multimeter, not by colour alone.
- **Termination:** the adapter already has an onboard 120 Ω resistor. For cable
  runs < ~20 m nothing else is needed. For long/noisy runs add one more 120 Ω
  resistor across A–B **at the inverter end only** — never two on the same end.
- The inverter must be powered (DC or AC side) — the Modbus port is dead with
  the inverter off, but low-voltage signal work only: you are touching the
  comms compartment, never the AC section.

## Laptop setup (Arch / Omarchy)

### 1. Identify the device

```sh
# plug it in, then:
sudo dmesg | tail -5      # Arch restricts dmesg to root
#   ftdi_sio 1-3:1.0: FTDI USB Serial Device converter detected
#   usb 1-3: FTDI USB Serial Device converter now attached to ttyUSB0
ls /dev/serial/by-id/
#   usb-FTDI_FT232R_USB_UART_XXXXXXXX-if00-port0   (serial number varies)
```

### 2. Permissions — required once

On Arch, `/dev/ttyUSB*` is owned `root:uucp` mode 0660. Without this step
`pvlogger` fails with `PermissionError` on `connect`:

```sh
sudo usermod -aG uucp "$USER"   # then log out/in (or `newgrp uucp`)
```

(Inside Docker this is unnecessary — the container runs as root and gets the
device mapped in.)

### 3. Stable device name — recommended

`ttyUSB0` numbering shifts if other USB-serial gadgets are plugged in. Give
the adapter a persistent alias so `DEYE_PORT` never needs to change:

```udev
# /etc/udev/rules.d/99-deye-rs485.rules
SUBSYSTEM=="tty", ATTRS{idVendor}=="0403", ATTRS{idProduct}=="6001", \
  SYMLINK+="deye-rs485"
```

```sh
sudo udevadm control --reload && sudo udevadm trigger
# /dev/deye-rs485 now always points at this adapter
```

Use `--port /dev/deye-rs485` on the CLI, or `DEYE_PORT=/dev/deye-rs485` in
`stacks/.env` for the container. (Alternative without a rule:
`/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_*` is equally stable but ugly.)

### 4. Smoke-test the adapter alone (no inverter)

```sh
.venv/bin/pvlogger calibrate --port /dev/deye-rs485 dump 0 1
```

Expected: `FAILED (timeout) … the port works, but no valid answer came back`.
That is the good outcome here: the port opens, permissions work, and TX goes out
(TXD LED flickers). `FAILED (connect)` instead names what is wrong — missing
device or missing permission (step 2).

### 5. Full verification with the inverter wired

```sh
.venv/bin/pvlogger calibrate check --port /dev/deye-rs485
.venv/bin/pvlogger serve --port /dev/deye-rs485 --once   # one pass, metrics to stdout
```

Expect `device type : 0x0500 … OK` and values matching the inverter's HMI —
save that comparison, it's the Phase 1.4 calibration record.

## LED cheat sheet

| PWR | TXD | RXD | Meaning |
|---|---|---|---|
| off | – | – | no USB power — check the port/hub |
| on | blink | blink | healthy polling — we're talking, inverter answers |
| on | blink | dark | requests leave but nothing returns → **swap A+/B−** (the #1 cause), check slave ID on the HMI (System → Comms → Modbus SN), check baud 9600 8N1 |
| on | dark | – | pvlogger isn't polling — check the service, not the cable |
| on | blink | blink, but every read is a `timeout` | answers arrive damaged, or the adapter echoes its own TX → check baud/parity, then retry with `--local-echo` |

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `FAILED (connect)` … no permission | not in `uucp` | §2 above |
| `FAILED (connect)` … does not exist | wrong node / adapter unplugged | `sudo dmesg`, use `/dev/deye-rs485` |
| every read times out | A/B swapped, wrong slave, wrong port on inverter | swap A+/B− first; confirm "Modbus" RJ45, not Meter/BMS |
| RXD blinks, still all `timeout` | damaged frames (the Modbus library discards them silently) or TX echo | check `--baudrate`/`--parity`, then `--local-echo` |
| intermittent timeouts | another master on the bus (Deye Cloud stick!) | only one master — PLAN.md §6; or long cable without termination |
| works then dead | dongle re-enumerated | pvlogger retries `connect` every 5 s by design; check `sudo dmesg` for USB resets |
| garbage/wrong values | baud/parity mismatch | `--baudrate 9600 --parity N --stopbits 1` are defaults; or off-by-one firmware → `--pdu-offset` |

## One master, full stop

The Deye Cloud logger stick is also an RS485 master. Two masters on one bus =
collisions and garbage for both. While the stick is installed, do not run
pvlogger on the same port — the coexistence test (PLAN.md Phase 1.5) uses it on
a *different* port, never shared.
