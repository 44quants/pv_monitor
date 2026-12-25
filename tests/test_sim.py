"""The demo inverter must be believable: its energy books have to balance."""

import pytest

from pvlogger.deye_sg05lp3 import ALL, decode_register
from pvlogger.sim import DEMO_REGISTERS, DemoDay


def _value(registers: dict[int, int], metric: str, **labels) -> float:
    d = next(d for d in ALL if d.metric == metric and dict(d.labels) == labels)
    return decode_register([registers[d.address + i] for i in range(d.count)], d)


def test_two_simulated_days_balance():
    regs, sim = dict(DEMO_REGISTERS), DemoDay(day_seconds=1440)
    socs, resets, last_today = [], 0, 0.0
    for second in range(0, 2 * 1440):
        sim(regs, float(second))
        pv = _value(regs, "deye_pv_power_w", string="1") + _value(regs, "deye_pv_power_w", string="2")
        supply = pv + _value(regs, "deye_battery_power_w") + _value(regs, "deye_grid_power_w_total")
        assert supply == pytest.approx(_value(regs, "deye_load_power_w_total"), abs=4)
        assert all(0 <= v <= 0xFFFF for v in regs.values())
        socs.append(_value(regs, "deye_battery_soc_percent"))
        today = _value(regs, "deye_pv_energy_kwh_today", string="total")
        resets += today < last_today
        last_today = today
    assert resets == 2                          # both midnights
    assert min(socs) >= 14 and max(socs) > 80   # the battery really cycles
    books = sim.total
    assert books["pv"] > 9_120                  # lifetime totals keep growing


def test_day_seconds_must_be_positive():
    with pytest.raises(ValueError):
        DemoDay(0)
