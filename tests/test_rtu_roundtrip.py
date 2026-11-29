"""Integration: real pymodbus client ↔ real Modbus-RTU slave on a pty pair.

Covers: RTU framing, CRC16, request/response on the wire, no-response (timeout)
and Modbus-exception-response paths — all without hardware.
"""

import pytest

from pvlogger.modbus_rtu import BusError, ModbusRtuReader
from tests.fake_slave import FakeSlave


def test_read_roundtrip():
    with FakeSlave(registers={500: 2, 501: 7}) as slave:
        with ModbusRtuReader(slave.device, timeout_s=1.0) as reader:
            assert reader.read_range(500, 2) == [2, 7]
            assert slave.requests[-1] == (500, 2), "slave saw PDU address, unmodified"


def test_absent_registers_read_zero():
    with FakeSlave() as slave:
        with ModbusRtuReader(slave.device, timeout_s=1.0) as reader:
            assert reader.read_range(10, 3) == [0, 0, 0]


def test_32bit_read():
    with FakeSlave(registers={534: 17, 535: 10}) as slave:
        with ModbusRtuReader(slave.device, timeout_s=1.0) as reader:
            assert reader.read_range(534, 2) == [17, 10]


def test_silent_range_yields_buserror_timeout():
    with FakeSlave(silent_ranges={(200, 1)}) as slave:
        with ModbusRtuReader(slave.device, timeout_s=0.4, retries=1) as reader:
            with pytest.raises(BusError) as ei:
                reader.read_range(200, 1)
            assert ei.value.reason in {"timeout", "modbus"}


def test_exception_response_yields_buserror():
    with FakeSlave(exceptions={(300, 1): 0x02}) as slave:
        with ModbusRtuReader(slave.device, timeout_s=1.0, retries=1) as reader:
            with pytest.raises(BusError) as ei:
                reader.read_range(300, 1)
            assert ei.value.reason in {"exception_response", "modbus"}


def test_no_write_function_calls_available():
    """Design guardrail: the reader module exposes only read_range for our use."""
    reader_iface = [m for m in dir(ModbusRtuReader) if not m.startswith("_")]
    assert "read_range" in reader_iface
    assert not any(m.startswith("write") for m in reader_iface)
