# Design notes

Why pv_monitor is built the way it is. For how to use it, see the
[README](../README.md).

## Read-only on the bus

Registers of the inverter control real equipment: on/off (80), charge and discharge
currents (108, 109), work mode (142), time-of-use schedule (146-177), battery protection
(98-103). The logger sends only function code 03 (read holding registers), contains no
write call, and a test fails if a control register is added to the map. Five of them,
such as the work mode, are read and shown as a mirror of the settings.

## One master

Modbus RTU allows one master on a bus. Two loggers polling the same port damage each
other's frames. The inverter's "Meter-485" and "BMS" sockets already have a master, the
inverter itself, so only the socket labelled "Modbus" is usable.

## Register map

`src/pvlogger/deye_sg05lp3.py` is the only place with register addresses.

| Fact | Value |
|---|---|
| Link | Modbus RTU over RS485, 9600 baud, 8N1, slave 1 |
| Device type, register 0 | `0x0500`, three-phase low-voltage hybrid |
| 32-bit counters | two registers, low word first |
| Temperatures | (raw − 1000) · 0.1 °C |
| Battery power and current | + discharging, − charging |
| Grid power | + importing, − exporting |

## Two polling tiers

Powers, state of charge and run state are read every 5 seconds. Voltages, temperatures
and energy counters change slowly and are read every 60 seconds. At 9600 baud this keeps
the bus mostly idle.

## Two Prometheus instances

Prometheus has one retention time for everything. The main instance keeps all details for
90 days. A second one, the archive, copies the inverter's lifetime energy counters and the
state of charge, and keeps them for 10 years: a few series, a few MB a year.

The archive holds lifetime counters, not the inverter's "today" counters, because those
reset at midnight and an aggregate over them leaks one day's total into the next. A day is
simply the difference between two readings of a lifetime counter, also after a gap.

## No stale values

A gauge is exported only while it holds a real reading. When the inverter stops
answering, the values disappear and the dashboard says "No data".

## Traces

Each poll is one trace with a span per block of registers, which shows a slow or failing
read directly. It is off unless `OTLP_ENDPOINT` is set.

## Limits

- Data of single battery cells isn't available: the inverter doesn't pass it on.
- Writing to the inverter is deliberately out of scope.

## Sources

The map was written for this project and cross-checked against:

- Deye "MODBUS RTU three-phase energy storage" protocol and the SUN-3-12K-SG05LP3-EU-SM2
  user manual
- [Developer089/deye-modbus-ha](https://github.com/Developer089/deye-modbus-ha)
- [kbialek/deye-inverter-mqtt](https://github.com/kbialek/deye-inverter-mqtt)
- [FMDHET/deye-inverter-modbus-master](https://github.com/FMDHET/deye-inverter-modbus-master)
- the register catalogue at marklabs.pl

Wiring and polling advice also came from
[nchornii/deye-modbus-mqtt-esp8266](https://github.com/nchornii/deye-modbus-mqtt-esp8266),
[VMrenato/homeassistant-deye-tcan485-esphome](https://github.com/VMrenato/homeassistant-deye-tcan485-esphome)
and [Timdebruijn/heliograph](https://github.com/Timdebruijn/heliograph).
