"""Read-only Modbus RTU master for the Deye inverter bus.

Design rules (PLAN.md §6, risk "accidental inverter control"):
  * FC03 (read holding registers) is the ONLY function code ever sent.
    pymodbus is only touched through read_range(); no write* call exists here.
  * Reconnects the serial link after repeated failures (bus/power hiccup).
  * Every request is retried locally before the failure is surfaced, because
    the inverter is a polite RTU slave but the USB-RS485 hop and the possible
    Deye-Cloud co-master can both drop occasional frames.
"""

from __future__ import annotations

import logging
import time
from typing import Protocol

from pymodbus.client import ModbusSerialClient
from pymodbus.exceptions import ConnectionException, ModbusException

log = logging.getLogger("pvlogger.bus")


class Reader(Protocol):
    """What the poller needs from any register source (real bus or test fake)."""

    def read_range(self, start: int, count: int) -> list[int]: ...


class BusError(Exception):
    """A register read finally failed. .reason is a small, label-safe string."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def _classify(exc: Exception) -> str:
    # pymodbus raises ModbusIOException (no valid response in time) and
    # ConnectionException (port gone, e.g. dongle unplugged). It silently
    # discards frames with a bad CRC, so line noise surfaces as "timeout".
    # Collapse to a small, label-safe set. Order matters: check the
    # specific names before the generic "exception" substring.
    if isinstance(exc, BusError):
        return exc.reason
    if isinstance(exc, ConnectionException):
        return "connect"
    name = type(exc).__name__.lower()
    if "timeout" in name:
        return "timeout"
    if name == "modbusioexception":  # "No response received ..."
        return "timeout"
    if "exception" in name:
        return "exception_response"
    if isinstance(exc, ModbusException):
        return "modbus"
    if isinstance(exc, OSError):
        return "io"
    return "error"


class ModbusRtuReader:
    def __init__(
        self,
        port: str,
        slave_id: int = 1,
        baudrate: int = 9600,
        bytesize: int = 8,
        parity: str = "N",
        stopbits: int = 1,
        timeout_s: float = 1.0,
        retries: int = 2,
        retry_backoff_s: float = 0.05,
        pdu_offset: int = 0,
        local_echo: bool = False,
    ) -> None:
        if parity not in ("N", "E", "O"):
            raise ValueError(f"parity must be N/E/O, got {parity!r}")
        self._port = port
        self._slave_id = slave_id
        self._retries = retries
        self._backoff = retry_backoff_s
        self._pdu_offset = pdu_offset
        self._client = ModbusSerialClient(
            port,
            baudrate=baudrate,
            bytesize=bytesize,
            parity=parity,
            stopbits=stopbits,
            timeout=timeout_s,
            retries=0,  # retry budget is ours (see read_range)
            handle_local_echo=local_echo,  # some auto-direction adapters echo TX
        )

    # -- lifecycle ---------------------------------------------------------
    def __enter__(self) -> "ModbusRtuReader":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def connect(self) -> None:
        try:
            ok = self._client.connect()
        except OSError as exc:  # pyserial raises SerialException (an OSError)
            raise BusError("connect", f"{self._port}: {exc}") from exc
        if not ok:
            raise BusError("connect", f"could not open {self._port}")
        log.info("connected to %s (slave %d)", self._port, self._slave_id)

    def close(self) -> None:
        self._client.close()

    def reconnect(self) -> None:
        log.warning("reconnecting serial link %s", self._port)
        try:
            self._client.close()
        except Exception:
            pass
        self.connect()

    # -- reads -------------------------------------------------------------
    def read_range(self, start: int, count: int) -> list[int]:
        """Read `count` holding registers starting at PDU address `start`."""
        addr = start + self._pdu_offset
        if addr < 0:
            raise BusError("bad_address", f"pdu_offset pushed address negative: {addr}")
        last_exc: Exception | None = None
        for attempt in range(1 + self._retries):
            try:
                result = self._client.read_holding_registers(
                    addr, count=count, device_id=self._slave_id
                )
                if result is None:
                    raise BusError("no_response", "modbus client returned None")
                if result.isError():  # type: ignore[union-attr]
                    raise BusError("exception_response", str(result))  # type: ignore[arg-type]
                return list(result.registers)
            except BusError:
                raise  # already classified (exception response etc.) — don't retry it
            except (OSError, ModbusException) as exc:
                last_exc = exc
                log.debug("read(%d,%d) attempt %d failed: %r", addr, count, attempt + 1, exc)
                if attempt < self._retries:
                    time.sleep(self._backoff)
        raise BusError(_classify(last_exc), str(last_exc or "unknown"))
