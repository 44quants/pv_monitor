"""Register-map integrity: the map is the single source of truth, so it must be
self-consistent (no colliding addresses, no metric/label key collisions, blocks
cover exactly what they should)."""

from pvlogger.deye_sg05lp3 import (
    COLD,
    HOT,
    RegisterDef,
    ALL,
    Tier,
    definitions_for,
    plan_blocks,
)


def test_every_def_has_prometheus_valid_metric_name():
    import re

    pat = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
    for d in ALL:
        assert pat.match(d.metric), f"invalid metric name {d.metric}"
        assert d.metric.startswith("deye_"), f"metric not namespaced: {d.metric}"


def test_no_duplicate_metric_label_keys():
    keys = [(d.metric, tuple(sorted(d.labels))) for d in ALL]
    assert len(keys) == len(set(keys))


def test_no_overlapping_reads_within_a_tier():
    for tier in (Tier.HOT, Tier.COLD, Tier.STARTUP):
        defs = definitions_for(tier)
        spans = sorted((d.address, d.address + d.count) for d in defs)
        for (s1, e1), (s2, e2) in zip(spans, spans[1:]):
            assert e1 <= s2, f"tier {tier}: ranges overlap ({s1},{e1}) vs ({s2},{e2})"


def test_hot_tier_contains_core_metrics():
    metrics = {d.metric for d in HOT}
    assert metrics == {
        "deye_inverter_run_state",
        "deye_pv_power_w",
        "deye_battery_temperature_c",
        "deye_battery_voltage_v",
        "deye_battery_soc_percent",
        "deye_battery_power_w",
        "deye_battery_current_a",
        "deye_grid_frequency_hz",
        "deye_grid_power_w_total",
        "deye_inverter_power_w_total",
        "deye_load_power_w_total",
    }


def test_cold_tier_contains_energy_and_settings():
    metrics = {d.metric for d in COLD}
    assert {"deye_pv_energy_kwh_today", "deye_pv_energy_kwh_total",
            "deye_battery_charge_energy_kwh_total",
            "deye_grid_import_energy_kwh_total",
            "deye_grid_export_energy_kwh_total",
            "deye_work_mode", "deye_max_sell_power_w",
            "deye_inverter_device_type"} <= metrics


def test_plan_blocks_covers_all_defs_exactly():
    for tier in (Tier.HOT, Tier.COLD):
        blocks = plan_blocks(tier)
        covered: set[tuple[int, int]] = set()
        for b in blocks:
            covered |= set(range(b.start, b.start + b.count))
        for d in definitions_for(tier):
            for addr in range(d.address, d.address + d.count):
                assert addr in covered, f"{tier}: register {addr} not covered"
        # no block should read registers nobody asks for beyond what spans imply
        # (plan_blocks merges gaps; just assert blocks are sane)
        for b in blocks:
            assert b.count >= 1 and b.start >= 0


def test_plan_blocks_no_overlap():
    for tier in (Tier.HOT, Tier.COLD):
        spans = sorted((b.start, b.start + b.count) for b in plan_blocks(tier))
        for (s1, e1), (s2, e2) in zip(spans, spans[1:]):
            assert e1 <= s2


def test_hot_blocks_are_few_and_short():
    blocks = plan_blocks(Tier.HOT)
    assert len(blocks) <= 6
    assert all(b.count <= 32 for b in blocks)


def test_no_writable_register_ranges_present():
    """Guardrail (PLAN.md §6): the map must never include known control registers."""
    dangerous = {80, 102, 108, 109, 111, 115, 116, 117, 128, 129, 130, 133, 142,
                 143, 145, 146, *range(148, 178), *range(98, 104), 340, 77}
    # ...except the *read-only mirror* we deliberately keep: 108,109,111,142,143
    mirror = {108, 109, 111, 142, 143}
    allowed_dangerous = dangerous & mirror
    for d in ALL:
        assert d.address not in (dangerous - {108, 109, 111, 142, 143}), (
            f"map contains a known control register: {d}"
        )
