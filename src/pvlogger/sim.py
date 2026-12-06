"""A software fake of the Deye inverter for bring-up demos and the test harness.

`pvlogger sim` starts a real Modbus-RTU slave speaking FC03 on a
pseudo-terminal — `pvlogger serve --port <printed path>` polls it exactly like
the real inverter, so the whole pipeline (metrics, alerts, traces) can be
exercised end-to-end with zero hardware.

Used by the test-suite as `SimSlave` (real RTU framing + CRC on a pty pair).
"""

from __future__ import annotations

import math
import os
import pty
import select
import struct
import threading
import time
import tty
import typing

from .deye_sg05lp3 import SERIAL_ADDRESS

if typing.TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Callable, Iterator


def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def _serial_words(text: str) -> dict[int, int]:
    """Pack an ASCII string into holding-register words, big-endian pairs."""
    raw = text.encode("ascii")[:10].ljust(10, b"\x00")
    return {
        SERIAL_ADDRESS + i: (raw[2 * i] << 8) | raw[2 * i + 1]
        for i in range(5)
    }


# A plausible snapshot of a SUN-10K-SG05LP3 mid-morning (per the map in
# deye_sg05lp3.py — verify against `pvlogger calibrate check` on real hardware).
DEMO_REGISTERS: dict[int, int] = {
    0: 0x0500,            # device type: three-phase LV hybrid
    **_serial_words("DEYE-SIM42"),
    108: 150,             # max charge current (A)
    109: 150,             # max discharge current (A)
    111: 1,               # battery control mode: SOC
    142: 1,               # work mode: zero-export-to-load
    143: 10000,           # max sell power (W)
    500: 2,               # run state: normal
    501: 45,              # daily production 4.5 kWh
    514: 22,              # battery charged today 2.2 kWh
    515: 18,              # battery discharged today 1.8 kWh
    516: 1213, 517: 4,    # lifetime charge (lo word first): 274.6 kWh
    518: 1150, 519: 4,    # lifetime discharge: 273.7 kWh
    520: 60,              # grid imported today 6.0 kWh
    521: 15,              # grid exported today 1.5 kWh
    522: 3200, 523: 9,    # lifetime import 59.3 kWh
    524: 980, 525: 3,     # lifetime export 20.8 kWh
    526: 85,              # load today 8.5 kWh
    527: 4500, 528: 11,   # lifetime load 72.9 kWh
    529: 45,              # PV today total 4.5 kWh
    530: 25, 531: 20,     # PV1/PV2 today
    534: 2600, 535: 12,   # PV lifetime total 78.9 kWh
    540: 1350,            # DC temp 35.0 °C
    541: 1330,            # AC temp 33.0 °C
    586: 1240,            # battery temp 24.0 °C
    587: 5230,            # battery 52.30 V
    588: 63,              # SOC 63 %
    590: -80 & 0xFFFF,    # battery power: charging 80 W → raw unsigned
    591: -15 & 0xFFFF,    # battery current -0.15 A
    592: 230,             # corrected capacity 230 Ah
    598: 2305, 599: 2308, 600: 2301,   # grid L1-L3 V (0.1 V)
    607: 120,             # internal grid power estimate
    609: 5001,            # grid freq 50.01 Hz
    616: 40, 617: 50, 618: 30,         # per-phase grid W
    619: 120,             # grid total +120 W (importing)
    636: 2200,            # inverter output power
    638: 5000,            # inverter freq 50.00 Hz
    644: 2298, 645: 2302, 646: 2300,   # load L1-L3 V
    650: 700, 651: 720, 652: 660,      # per-phase load W
    653: 2080,            # load total
    661: 0,               # generator port V
    667: 0,               # generator port W
    672: 1200, 673: 1100,              # PV1/PV2 power
    676: 3852, 677: 31,                # PV1 385.2 V / 3.1 A
    678: 3811, 679: 29,                # PV2 381.1 V / 2.9 A
}


class SimSlave:
    """A minimal real Modbus-RTU slave (FC03 only) on a pseudo-terminal.

    Behavior knobs (used by the tests):
      * registers: dict[int, int] — 16-bit holding-register table
      * silent_ranges: set of (start, count) — slave says nothing (timeout path)
      * exceptions: dict[(start, count), int] — slave answers with a Modbus
        exception response (0x83 + code)
      * tick: callable(registers, elapsed_s) invoked ~1×/s to animate values
    """

    def __init__(
        self,
        registers: dict[int, int] | None = None,
        slave_id: int = 1,
        silent_ranges: set[tuple[int, int]] | None = None,
        exceptions: dict[tuple[int, int], int] | None = None,
        read_timeout_s: float = 1.5,
        tick: "Callable[[dict[int, int], float], None] | None" = None,
    ) -> None:
        self.registers = dict(registers or {})
        self.slave_id = slave_id
        self.silent_ranges = set(silent_ranges or ())
        self.exceptions = dict(exceptions or ())
        self.read_timeout_s = read_timeout_s
        self.tick = tick
        self.requests: list[tuple[int, int]] = []  # (start, count) for assertions

        self._master_fd, slave_fd = pty.openpty()
        tty.setraw(self._master_fd)
        self.device = os.ttyname(slave_fd)
        os.close(slave_fd)
        # IMPORTANT: a pty whose slave side has no live fd goes to EIO on the
        # master immediately — keep one live handle for our whole lifetime.
        self._slave_keep = os.open(self.device, os.O_RDWR | os.O_NOCTTY)
        tty.setraw(self._slave_keep)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    # -- lifecycle ----------------------------------------------------------
    def __enter__(self) -> "SimSlave":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._stop.set()
        for fd in (self._master_fd, self._slave_keep):
            try:
                os.close(fd)
            except OSError:
                pass

    # -- serve loop --------------------------------------------------------
    def _serve(self) -> None:
        buf = b""
        t0 = time.monotonic()
        last_tick = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if self.tick and now - last_tick >= 1.0:
                self.tick(self.registers, now - t0)
                last_tick = now
            ready, _, _ = select.select([self._master_fd], [], [], 0.05)
            if not ready:
                continue
            try:
                chunk = os.read(self._master_fd, 256)
            except OSError:
                break  # slave disconnected
            if not chunk:
                continue  # spurious wake; no data (client not connected yet)
            buf += chunk
            while len(buf) >= 8:
                # try to parse one request frame (responses are sent inside _try_parse)
                consumed = self._try_parse(buf)
                if consumed is None:
                    break
                buf = buf[consumed:]

    def _try_parse(self, buf: bytes) -> int | None:
        if len(buf) < 8:
            return None
        slave, fc, start, count = struct.unpack(">BBHH", buf[:6])
        crc = struct.unpack("<H", buf[6:8])[0]
        if crc != crc16_modbus(buf[:6]):
            # bad prefix — consume one byte and re-scan for a frame boundary;
            # returning None here would wedge the buffer forever
            return 1
        if slave != self.slave_id or fc != 0x03:
            # answer unknown fc with an illegal-data-address exception
            self._send_exception(slave, 0x02)
        elif (start, count) in self.silent_ranges:
            pass  # deliberate silence → client-side timeout
        elif (start, count) in self.exceptions:
            self._send_exception(slave, self.exceptions[(start, count)])
        else:
            self._send_data(slave, start, count)
        return 8

    def _send(self, payload: bytes) -> None:
        os.write(self._master_fd, payload + struct.pack("<H", crc16_modbus(payload)))

    def _send_data(self, slave: int, start: int, count: int) -> None:
        self.requests.append((start, count))
        values = [self.registers.get(start + i, 0) & 0xFFFF for i in range(count)]
        body = bytearray([slave, 0x03, count * 2])  # bytes-count field, not register-count
        for v in values:
            body += struct.pack(">H", v)
        self._send(bytes(body))

    def _send_exception(self, slave: int, code: int) -> None:
        self._send(bytes([slave, 0x83, code]))


def demo_tick(registers: dict[int, int], elapsed: float) -> None:
    """Animate the demo registers with a slow day/night sun curve.

    Rough power-balance physics: PV feeds load first, surplus charges the
    battery (power < 0) then exports to grid (power < 0); a deficit discharges
    the battery (+) then imports from grid (+). ~3-minute fake "day".
    """
    sun = max(0.0, math.sin(elapsed / 180.0 * math.tau))
    pv1, pv2 = int(4200 * sun), int(3800 * sun)
    load = 800 + int(300 * math.sin(elapsed / 45.0 * math.tau))
    net = pv1 + pv2 - load                     # >0 surplus / <0 deficit
    if net >= 0:
        charge = min(net, 5000)
        batt_w, grid_w = -charge, -(net - charge)
        soc_delta = charge / 11_800 * 100 / 180  # ~per-tick SOC rise, slow
    else:
        discharge = min(-net, 5000)
        batt_w, grid_w = discharge, -net - discharge
        soc_delta = -discharge / 11_800 * 100 / 180
    soc = min(98.0, max(10.0, registers.get(588, 60) + soc_delta))
    registers.update(
        {
            672: pv1, 673: pv2,
            676: int(3852 * sun), 677: int(31 * sun),
            678: int(3811 * sun), 679: int(29 * sun),
            588: int(soc),
            590: batt_w & 0xFFFF,
            591: int(batt_w / 52) & 0xFFFF,      # I ≈ P/V, same sign
            619: grid_w & 0xFFFF,
            636: max(0, pv1 + pv2 - (-batt_w if batt_w < 0 else 0)) & 0xFFFF,
            653: load,
            609: 4995 + int(10 * math.sin(elapsed / 20.0)),
        }
    )


def run_sim(slave_id: int = 1, static: bool = False) -> int:
    sim = SimSlave(
        registers=dict(DEMO_REGISTERS),
        slave_id=slave_id,
        tick=None if static else demo_tick,
    )
    print(f"fake Deye inverter on {sim.device} (slave {slave_id}, 9600 8N1)",
          flush=True)
    print(f"  poll it with : pvlogger serve --port {sim.device}", flush=True)
    print(f"  calibrate it : pvlogger calibrate check --port {sim.device}", flush=True)
    print("Ctrl-C to stop.", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        sim.close()
    return 0
