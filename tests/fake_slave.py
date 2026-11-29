"""A minimal real Modbus-RTU slave (FC03 only) talking on a pseudo-terminal.

Used to integration-test ModbusRtuReader (pymodbus client + RTU framing + CRC)
without hardware. Behavior:
  * registers: dict[int, int]  — 16-bit holding-register table
  * silent_ranges: set of (start, count) — slave says nothing (timeout path)
  * exceptions: dict[(start, count), int] — slave answers with a Modbus
    exception response (0x83 + code)
"""

from __future__ import annotations

import os
import pty
import select
import struct
import threading
import tty
import typing

if typing.TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Iterator


def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


class FakeSlave:
    def __init__(
        self,
        registers: dict[int, int] | None = None,
        slave_id: int = 1,
        silent_ranges: set[tuple[int, int]] | None = None,
        exceptions: dict[tuple[int, int], int] | None = None,
        read_timeout_s: float = 1.5,
    ) -> None:
        self.registers = dict(registers or {})
        self.slave_id = slave_id
        self.silent_ranges = set(silent_ranges or ())
        self.exceptions = dict(exceptions or ())
        self.read_timeout_s = read_timeout_s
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
    def __enter__(self) -> "FakeSlave":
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
        while not self._stop.is_set():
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
            # bad prefix — drop a byte and let the caller retry (client never sends
            # garbage in these tests; this only prevents a wedged parse loop)
            return None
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
