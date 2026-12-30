"""Decode vectors — the correctness contract for the register map.

These values are synthetic but shaped exactly like Deye's wire format
(word order, offsets, sign conventions) and match docs/DESIGN.md.
"""

import pytest

from pvlogger.deye_sg05lp3 import RegisterDef, decode_register


def _reg(**kw) -> RegisterDef:
    base = dict(metric="t_metric", address=0)
    base.update(kw)
    return RegisterDef(**base)


def test_uint16_identity():
    assert decode_register([42], _reg()) == 42


def test_battery_voltage_scale_0p01():
    # 51.2 V nominal battery → raw 5120
    assert decode_register([5120], _reg(scale=0.01)) == 51.20


def test_temperature_offset_1000():
    # Deye temps: raw = °C*10 + 1000  → 1023 = +2.3 °C
    assert decode_register([1023], _reg(scale=0.1, offset=-1000)) == pytest.approx(2.3)
    assert decode_register([1000], _reg(scale=0.1, offset=-1000)) == 0.0


def test_signed_two_complement():
    # -12 W (battery charging) → raw 65524
    assert decode_register([65524], _reg(signed=True)) == -12
    assert decode_register([-5 & 0xFFFF], _reg(signed=True)) == -5
    assert decode_register([+8], _reg(signed=True)) == 8


def test_signed_with_scale():
    # -0.45 A battery current → raw -45 = 65491 with scale 0.01
    assert decode_register([65491], _reg(signed=True, scale=0.01)) == pytest.approx(-0.45)


def test_32bit_low_word_first():
    # (lo + hi*65536) * scale ; lo=17, hi=10 → 655377
    reg = _reg(count=2, scale=0.1)
    assert decode_register([17, 10], reg) == pytest.approx(65537.7)


def test_32bit_zero():
    reg = _reg(count=2, scale=0.1)
    assert decode_register([0, 0], reg) == 0.0


def test_word_count_mismatch_raises():
    with pytest.raises(ValueError):
        decode_register([1], _reg(count=2))
    with pytest.raises(ValueError):
        decode_register([1, 2, 3], _reg(count=2))


def test_map_decode_roundtrip_hot():
    """Decode the actual HOT defs with plausible inverter values."""
    from pvlogger.deye_sg05lp3 import HOT
    table = {d.address: d for d in HOT}
    raw = {
        500: 2,        # run state: normal
        586: 1025,     # battery temp +2.5 °C
        587: 5123,     # battery 51.23 V
        588: 78,       # SOC 78 %
        590: 1500,     # battery discharging 1500 W
        591: 290,      # battery current +2.9 A
        609: 5000,     # grid 50.00 Hz
        619: -250,     # exporting 250 W
        636: 1300,     # inverter output
        653: 1750,     # load 1750 W
        672: 1200,     # PV1
        673: 1100,     # PV2
    }
    words = {a: [raw[a]] for a in raw}
    assert decode_register(words[500], table[500]) == 2
    assert decode_register(words[586], table[586]) == pytest.approx(2.5)
    assert decode_register(words[587], table[587]) == pytest.approx(51.23)
    assert decode_register(words[588], table[588]) == 78
    assert decode_register(words[590], table[590]) == 1500
    assert decode_register(words[591], table[591]) == pytest.approx(2.9)
    assert decode_register(words[609], table[609]) == pytest.approx(50.0)
    assert decode_register(words[619], table[619]) == -250
    assert decode_register(words[672], table[672]) == 1200


def test_32bit_energy_defs_roundtrip():
    """A 'lifetime' counter of exactly 1 000 000 kWh decodes from the 32-bit defs."""
    from pvlogger.deye_sg05lp3 import COLD
    table = {(d.address, d.count): d for d in COLD if d.count == 2}
    reg = table[(534, 2)]  # PV lifetime total
    target_kwh = 1_000_000
    raw_units = int(target_kwh / reg.scale)  # 10_000_000
    lo, hi = raw_units & 0xFFFF, raw_units >> 16
    assert decode_register([lo, hi], reg) == pytest.approx(target_kwh)
