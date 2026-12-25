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
    516: 1213, 517: 4,    # lifetime charge (lo word first): 26335.7 kWh
    518: 1150, 519: 4,    # lifetime discharge: 26329.4 kWh
    520: 60,              # grid imported today 6.0 kWh
    521: 15,              # grid exported today 1.5 kWh
    522: 3200, 523: 9,    # lifetime import 59302.4 kWh
    524: 980, 525: 3,     # lifetime export 19758.8 kWh
    526: 85,              # load today 8.5 kWh
    527: 4500, 528: 11,   # lifetime load 72539.6 kWh
    529: 45,              # PV today total 4.5 kWh
    530: 25, 531: 20,     # PV1/PV2 today
    534: 2600, 535: 12,   # PV lifetime total 78903.2 kWh
    540: 1350,            # DC temp 35.0 °C
    541: 1330,            # AC temp 33.0 °C
    586: 1240,            # battery temp 24.0 °C
    587: 5230,            # battery 52.30 V
    588: 63,              # SOC 63 %
    590: -80 & 0xFFFF,    # battery power: charging 80 W → raw unsigned
    591: -153 & 0xFFFF,   # battery current -1.53 A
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
        # wait for the thread before closing: it would otherwise keep serving
        # whichever new pty is handed the same descriptor number
        self._thread.join(timeout=2)
        for fd in (self._master_fd, self._slave_keep):
            try:
                os.close(fd)
            except OSError:
                pass

    # -- serve loop --------------------------------------------------------
    def _serve(self) -> None:
        buf = b""
        t0 = time.monotonic()
        last_tick = -1.0  # first tick right away, before the first request
        while not self._stop.is_set():
            elapsed = time.monotonic() - t0
            if self.tick and elapsed - last_tick >= 1.0:
                self.tick(self.registers, elapsed)
                last_tick = elapsed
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


class DemoDay:
    """Animates the demo registers with an accelerated, energy-balanced day.

    PV feeds the house first, surplus charges the battery and then exports; a
    deficit discharges the battery and then imports. Every counter is the
    integral of the power shown, so PV + import + discharge equals
    load + export + charge at all times. Days run `day_seconds` long and
    start at 08:00.
    """

    CAPACITY_WH = 11_800.0
    MAX_BATT_W = 6000.0
    MIN_SOC = 15.0

    def __init__(self, day_seconds: float = 1440.0, start_hour: float = 8.0) -> None:
        if day_seconds <= 0:
            raise ValueError("day_seconds must be positive")
        self.day_seconds = day_seconds
        self.start_hour = start_hour
        self.soc = 35.0
        self.today = dict.fromkeys(
            ("pv", "pv1", "pv2", "load", "import", "export", "charge", "discharge"), 0.0)
        self.total = {"pv": 9_120.0, "load": 11_480.0, "import": 4_310.0,
                      "export": 1_705.0, "charge": 3_260.0, "discharge": 3_010.0}
        self._last = 0.0
        self._day = 0

    def __call__(self, registers: dict[int, int], elapsed: float) -> None:
        hours = (elapsed - self._last) * 24 / self.day_seconds
        self._last = elapsed
        clock = self.start_hour + elapsed * 24 / self.day_seconds
        day, h = int(clock // 24), clock % 24
        if day != self._day:
            self._day = day
            self.today = dict.fromkeys(self.today, 0.0)

        sun = max(0.0, math.sin((h - 6) / 14 * math.pi)) if 6 < h < 20 else 0.0
        clouds = 0.82 + 0.18 * math.sin(h * 5.1 + day) * math.sin(h * 2.3 + day * 1.7)
        pv1, pv2 = 4300 * sun * clouds, 3400 * sun * clouds
        load = (420 + 1300 * math.exp(-((h - 7.5) ** 2) / 1.5)
                + 900 * math.exp(-((h - 13) ** 2) / 2.5)
                + 2300 * math.exp(-((h - 19.5) ** 2) / 4)
                + 120 * math.sin(h * 9))

        surplus = pv1 + pv2 - load
        if surplus >= 0:
            room = max(0.0, 100.0 - self.soc) * 1200  # taper over the last 5 %
            batt = -min(surplus, self.MAX_BATT_W, room)
        else:
            batt = min(-surplus, self.MAX_BATT_W) if self.soc > self.MIN_SOC else 0.0
        grid = -surplus - batt                        # + import / - export
        self.soc = min(100.0, max(self.MIN_SOC - 1,
                                  self.soc - batt * hours / self.CAPACITY_WH * 100))

        for key, watts in (("pv1", pv1), ("pv2", pv2), ("pv", pv1 + pv2), ("load", load),
                           ("import", max(grid, 0)), ("export", max(-grid, 0)),
                           ("charge", max(-batt, 0)), ("discharge", max(batt, 0))):
            self.today[key] += watts * hours / 1000
            if key in self.total:
                self.total[key] += watts * hours / 1000

        def s16(v: float) -> int:
            return round(v) & 0xFFFF

        volts = 50.5 + self.soc * 0.035 - batt / 6000
        new = {
            672: round(pv1), 673: round(pv2),
            676: 3700 + round(150 * sun) if sun else 0,
            678: 3600 + round(150 * sun) if sun else 0,
            586: 1000 + round(10 * (22 + abs(batt) / 1000)),
            587: round(volts * 100), 588: round(self.soc),
            590: s16(batt), 591: s16(batt / volts * 100),
            540: 1000 + round(10 * (27 + (pv1 + pv2) / 350)),
            541: 1000 + round(10 * (25 + (pv1 + pv2) / 420)),
            609: 5000 + round(2 * math.sin(elapsed / 7)),
            619: s16(grid), 607: s16(grid), 636: s16(load - grid), 653: round(load),
        }
        new[677] = round(pv1 / (new[676] / 10) * 10) if sun else 0
        new[679] = round(pv2 / (new[678] / 10) * 10) if sun else 0
        for i, share in enumerate((0.42, 0.33, 0.25)):
            new[616 + i], new[650 + i] = s16(grid * share), round(load * share)
            v = 2320 + round(15 * math.sin(elapsed / 40 + 2 * i))
            new[598 + i] = new[644 + i] = v
        for addr, key in ((529, "pv"), (501, "pv"), (530, "pv1"), (531, "pv2"),
                          (514, "charge"), (515, "discharge"), (520, "import"),
                          (521, "export"), (526, "load")):
            new[addr] = int(self.today[key] * 10)
        for addr, key in ((534, "pv"), (516, "charge"), (518, "discharge"),
                          (522, "import"), (524, "export"), (527, "load")):
            raw = int(self.total[key] * 10)
            new[addr], new[addr + 1] = raw & 0xFFFF, raw >> 16
        registers.update(new)


def run_sim(slave_id: int = 1, static: bool = False, day_seconds: float = 1440.0) -> int:
    sim = SimSlave(
        registers=dict(DEMO_REGISTERS),
        slave_id=slave_id,
        tick=None if static else DemoDay(day_seconds),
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
