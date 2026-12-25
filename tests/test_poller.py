"""Poller + MetricStore behavior with an in-memory register fake (no serial)."""

import threading
import time

import pytest

from pvlogger.deye_sg05lp3 import (
    COLD,
    HOT,
    SERIAL_ADDRESS,
    Tier,
    plan_blocks,
)
from pvlogger.main import STOP, Poller
from pvlogger.metrics import MetricStore
from pvlogger.modbus_rtu import BusError
from pvlogger.tracing import configure_tracing

FAKES = {
    500: 2,          # run state normal
    586: 1025,       # +2.5 °C
    587: 5123,       # 51.23 V
    588: 78,         # 78 %
    590: 1500,       # +1500 W
    591: 290,        # +2.9 A
    609: 5000,       # 50.00 Hz
    619: -250,       # -250 W (export)
    636: 1300,       # W
    653: 1750,       # W
    672: 1200,
    673: 1100,
    # a cold value
    676: 315,        # PV1 31.5 V
}


class FakeReader:
    def __init__(self, values: dict[int, int] | None = None):
        self.values = dict(values if values is not None else FAKES)
        self.failures: list[str | Exception] = []  # BusError reason or exception
        self.calls: list[tuple[int, int]] = []
        self.reconnects = 0

    def read_range(self, start: int, count: int) -> list[int]:
        self.calls.append((start, count))
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            raise BusError(failure)
        return [self.values.get(start + i, 0) for i in range(count)]

    def reconnect(self) -> None:
        self.reconnects += 1


def make_store() -> MetricStore:
    return MetricStore.build(HOT + COLD)


@pytest.fixture
def store() -> MetricStore:
    s = make_store()
    # exercise the label path once so gauges exist
    s.set("deye_pv_power_w", (("string", "1"),), 0.0)
    return s


def sample(store: MetricStore, name: str, **labels) -> float | None:
    return store.registry.get_sample_value(name, labels)


def test_hot_cycle_publishes_expected_values(store: MetricStore):
    reader = FakeReader()
    poller = Poller(reader, store, configure_tracing(), stale_after_failures=3)
    assert poller.cycle(Tier.HOT) is True
    assert sample(store, "deye_pv_power_w", string="1") == 1200
    assert sample(store, "deye_pv_power_w", string="2") == 1100
    assert sample(store, "deye_battery_soc_percent") == 78
    assert sample(store, "deye_battery_power_w") == 1500
    assert sample(store, "deye_grid_frequency_hz") == 50.0
    assert sample(store, "deye_grid_power_w_total") == -250
    assert sample(store, "deye_load_power_w_total") == 1750
    assert sample(store, "deye_inverter_run_state") == 2
    assert sample(store, "pvlogger_up",
                  model="Deye SUN-10K-SG05LP3-EU-SM2", version=pv_version()) == 1


def test_cycle_marks_metrics_and_counters(store: MetricStore):
    reader = FakeReader()
    poller = Poller(reader, store, configure_tracing())
    poller.cycle(Tier.HOT)
    val = store.registry.get_sample_value(
        "pvlogger_poll_success_total",
        {"model": "Deye SUN-10K-SG05LP3-EU-SM2", "tier": Tier.HOT},
    )
    assert val == 1
    dur = store.registry.get_sample_value(
        "pvlogger_poll_duration_seconds",
        {"model": "Deye SUN-10K-SG05LP3-EU-SM2", "tier": Tier.HOT},
    )
    assert dur is not None and dur >= 0


def test_failure_path_sets_up_zero_and_counts_reason(store: MetricStore):
    reader = FakeReader()
    reader.failures = ["timeout"] * 5
    poller = Poller(reader, store, configure_tracing(), stale_after_failures=3)
    assert poller.cycle(Tier.HOT) is False
    assert sample(store, "pvlogger_up",
                  model="Deye SUN-10K-SG05LP3-EU-SM2", version=pv_version()) == 0
    err = store.registry.get_sample_value(
        "pvlogger_poll_errors_total",
        {"model": "Deye SUN-10K-SG05LP3-EU-SM2", "tier": Tier.HOT, "reason": "timeout"},
    )
    assert err >= 1
    assert reader.calls, "reader should have been attempted"


def test_recovery_restores_up(store: MetricStore):
    reader = FakeReader()
    reader.failures = ["timeout", "timeout", "timeout"]
    poller = Poller(reader, store, configure_tracing(), stale_after_failures=1)
    poller.cycle(Tier.HOT)
    assert sample(store, "pvlogger_up", model="Deye SUN-10K-SG05LP3-EU-SM2",
                  version=pv_version()) == 0
    poller.cycle(Tier.HOT)
    assert sample(store, "pvlogger_up", model="Deye SUN-10K-SG05LP3-EU-SM2",
                  version=pv_version()) == 1


def pv_version() -> str:
    from pvlogger import __version__

    return __version__


def test_cold_cycle_publishes_energy_32bit(store: MetricStore):
    fake = dict(FAKES)
    # PV lifetime total: 1 234 567.8 kWh
    kwh = 1_234_567.8
    units = int(kwh / 0.1)
    fake[534] = units & 0xFFFF
    fake[535] = units >> 16
    reader = FakeReader(fake)
    poller = Poller(reader, store, configure_tracing())
    assert poller.cycle(Tier.COLD) is True
    val = sample(store, "deye_pv_energy_kwh_total")
    assert val == pytest.approx(kwh, rel=1e-6)


def test_empty_tier_cycle_is_noop_success(store: MetricStore):
    reader = FakeReader({0: 42})
    poller = Poller(reader, store, configure_tracing())
    assert poller.cycle(Tier.STARTUP) is True


# ------------------------------------------------------------ regression

def up_value(store: MetricStore) -> float | None:
    return sample(store, "pvlogger_up",
                  model="Deye SUN-10K-SG05LP3-EU-SM2", version=pv_version())


def test_up_starts_at_zero(store: MetricStore):
    """No poll has ever succeeded → exporter must not look healthy."""
    assert up_value(store) == 0


def test_cold_failures_set_stale_despite_hot_success(store: MetricStore):
    """Regression: a dead cold tier must flip `up` even while hot polling is
    healthy — before, one shared failure counter was reset by every hot cycle
    and TelemetryStale could never fire."""
    reader = FakeReader()
    poller = Poller(reader, store, configure_tracing(), stale_after_failures=2)
    cold_blocks = len(plan_blocks(Tier.COLD))
    for _ in range(2):
        reader.failures = ["timeout"] * cold_blocks
        assert poller.cycle(Tier.COLD) is False
        assert poller.cycle(Tier.HOT) is True  # hot still works
    assert up_value(store) == 0
    # ...and one cold recovery clears it again
    assert poller.cycle(Tier.COLD) is True
    assert up_value(store) == 1


def test_unexpected_reader_exception_counts_as_error(store: MetricStore):
    """A reader that raises something other than BusError must not kill the
    loop; it lands in errors_total{reason="error"} and the cycle fails."""
    reader = FakeReader()
    reader.failures = [RuntimeError("serial gone")] * len(plan_blocks(Tier.HOT))
    poller = Poller(reader, store, configure_tracing(), stale_after_failures=1)
    assert poller.cycle(Tier.HOT) is False
    err = store.registry.get_sample_value(
        "pvlogger_poll_errors_total",
        {"model": "Deye SUN-10K-SG05LP3-EU-SM2", "tier": Tier.HOT,
         "reason": "error"},
    )
    assert err >= 1


def test_reconnect_called_when_stale_not_every_failure(store: MetricStore):
    reader = FakeReader()
    reader.failures = ["timeout"] * (len(plan_blocks(Tier.HOT)) * 7)
    poller = Poller(reader, store, configure_tracing(), stale_after_failures=3)
    for _ in range(7):
        poller.cycle(Tier.HOT)
    # reconnect on entering stale (3rd) then every 3rd further failure: at 3 and 6
    assert reader.reconnects == 2


def test_serial_read_only_once_at_boot(store: MetricStore):
    """Regression: run_forever used to call read_serial a second time on the
    first loop iteration (next_startup was `now`)."""
    reader = FakeReader()
    poller = Poller(reader, store, configure_tracing(),
                    hot_interval=60, cold_interval=60, startup_interval=3600)
    t = threading.Thread(target=poller.run_forever, daemon=True)
    t.start()
    time.sleep(0.8)
    STOP.set()
    t.join(5)
    STOP.clear()
    serial_reads = sum(1 for (a, _) in reader.calls if a == SERIAL_ADDRESS)
    assert serial_reads == 1


def test_read_serial_records_startup_metrics(store: MetricStore):
    words = [0x4465, 0x7965, 0x3132, 0x3334, 0x3536]  # "Deye123456"
    reader = FakeReader({SERIAL_ADDRESS + i: w for i, w in enumerate(words)})
    poller = Poller(reader, store, configure_tracing())
    assert poller.read_serial() is True
    val = store.registry.get_sample_value(
        "pvlogger_poll_success_total",
        {"model": "Deye SUN-10K-SG05LP3-EU-SM2", "tier": Tier.STARTUP},
    )
    assert val == 1
    serial = store.registry.get_sample_value(
        "pvlogger_inverter_info",
        {"model": "Deye SUN-10K-SG05LP3-EU-SM2", "version": pv_version(),
         "serial": "Deye123456"},
    )
    assert serial == 1
    # placeholder retired
    unknown = store.registry.get_sample_value(
        "pvlogger_inverter_info",
        {"model": "Deye SUN-10K-SG05LP3-EU-SM2", "version": pv_version(),
         "serial": "unknown"},
    )
    assert unknown == 0


def test_read_serial_failure_is_best_effort(store: MetricStore):
    """Serial read failure counts an error but leaves `up` untouched."""
    reader = FakeReader()
    reader.failures = ["timeout"]
    poller = Poller(reader, store, configure_tracing(), stale_after_failures=1)
    assert poller.read_serial() is False
    # `up` is only set by tier cycles — serial alone must not mark it
    assert up_value(store) == 0
    err = store.registry.get_sample_value(
        "pvlogger_poll_errors_total",
        {"model": "Deye SUN-10K-SG05LP3-EU-SM2", "tier": Tier.STARTUP,
         "reason": "timeout"},
    )
    assert err == 1


def test_run_once_smoke(store: MetricStore):
    reader = FakeReader()
    poller = Poller(reader, store, configure_tracing())
    assert poller.run_once() is True
    assert sample(store, "deye_battery_soc_percent") == 78
    assert up_value(store) == 1


# ------------------------------------------- only real readings are exported

def test_nothing_is_exported_before_the_first_reading():
    """Regression: unread gauges used to export 0 (0 % SOC, 0 V grid), which
    looked like data and could trip BatteryLowSOC."""
    assert "deye_" not in make_store().render().decode()


def test_dead_bus_withdraws_values_and_recovery_restores_them(store: MetricStore):
    """Regression: the last values used to be served forever after a bus loss."""
    reader = FakeReader()
    poller = Poller(reader, store, configure_tracing(), stale_after_failures=2)
    blocks = len(plan_blocks(Tier.HOT))
    poller.cycle(Tier.HOT)
    reader.failures = ["timeout"] * blocks
    poller.cycle(Tier.HOT)
    assert sample(store, "deye_battery_soc_percent") == 78  # one glitch: keep
    reader.failures = ["timeout"] * blocks
    poller.cycle(Tier.HOT)
    assert sample(store, "deye_battery_soc_percent") is None
    assert sample(store, "deye_pv_power_w", string="1") is None
    poller.cycle(Tier.HOT)
    assert sample(store, "deye_battery_soc_percent") == 78
    assert sample(store, "deye_pv_power_w", string="1") == 1200


def test_one_dead_block_only_withdraws_its_own_values(store: MetricStore):
    reader = FakeReader()
    poller = Poller(reader, store, configure_tracing(), stale_after_failures=1)
    poller.cycle(Tier.HOT)
    reader.failures = ["timeout"]  # first block of the cycle: run state (500)
    poller.cycle(Tier.HOT)
    assert sample(store, "deye_inverter_run_state") is None
    assert sample(store, "deye_battery_soc_percent") == 78


def test_drop_keeps_other_label_sets():
    s = make_store()
    s.set("deye_pv_power_w", (("string", "1"),), 1.0)
    s.set("deye_pv_power_w", (("string", "2"),), 2.0)
    s.drop("deye_pv_power_w", (("string", "1"),))
    assert sample(s, "deye_pv_power_w", string="1") is None
    assert sample(s, "deye_pv_power_w", string="2") == 2.0
    s.drop("deye_pv_power_w", (("string", "2"),))
    assert "deye_pv_power_w" not in s.render().decode()
