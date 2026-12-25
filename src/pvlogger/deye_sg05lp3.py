"""Deye three-phase low-voltage hybrid inverter — read-only register map.

Family: SUN-5/6/8/10/12K-SG04LP3 / SG05LP3 (device type 0x0500).
Target: Deye SUN-10K-SG05LP3-EU-SM2. Decodes are cross-checked against the sources
below; the on-site HMI comparison (PLAN.md Phase 1.4) is still to be done.

Sources (cross-checked 2026-11):
  * Deye "MODBUS RTU three-phase energy storage" protocol (holding registers, FC03 read)
  * github.com/Developer089/deye-modbus-ha  — sun_3ph_hybrid.yaml (sensor table)
  * github.com/kbialek/deye-inverter-mqtt   — three-phase metric groups
  * github.com/FMDHET/deye-inverter-modbus-master — hot/cold register clustering
  * marklabs.pl/en/deye-modbus-complete-register-list — SG05LP3 coverage

Conventions:
  * Addresses are Modbus PDU addresses, 0-based, exactly as in the sources.
    (If a firmware variant turns out to be off-by-one, use --pdu-offset at the
    CLI; do NOT renumber the map by hand.)
  * Function codes: FC03 (read holding registers) ONLY. This file contains no
    writable control registers on purpose (see PLAN.md §6 "accidental inverter
    control" risk).
  * 32-bit values: two words, LOW word at the base address (Deye little-endian
    word order) — decode with decode_register().
  * Signed values are two's complement.
  * Deye battery power sign convention: positive = discharging,
    negative = charging (to be confirmed once during calibration).

Polling tiers:
  HOT     — fast-moving values (powers, SOC, run state, frequencies)
  COLD    — voltages, currents, temperatures, daily/total energy, settings mirror
  STARTUP — identity strings, read at boot and once a day
"""

from __future__ import annotations

from dataclasses import dataclass


class Tier:
    HOT = "hot"
    COLD = "cold"
    STARTUP = "startup"


MODEL = "Deye SUN-10K-SG05LP3-EU-SM2"
EXPECTED_DEVICE_TYPE = 0x0500  # three-phase LV hybrid (value of PDU register 0)


@dataclass(frozen=True)
class RegisterDef:
    """One Prometheus metric sourced from one (or two) holding registers."""

    metric: str            # Prometheus metric name (deye_ prefix)
    address: int           # PDU start address, 0-based
    labels: tuple[tuple[str, str], ...] = ()   # extra labels, e.g. ("string", "1")
    count: int = 1         # 1 = 16-bit, 2 = 32-bit low-word-first
    scale: float = 1.0
    offset: float = 0.0    # added to the raw word(s) before scaling (temps: -1000)
    signed: bool = False
    tier: str = Tier.HOT
    unit: str = ""
    description: str = ""
    enum: dict[int, str] | None = None  # human-readable state table (state gauges)


def decode_register(raw_words: list[int], reg: RegisterDef) -> float:
    """Turn raw register words into a float, per the def's word order/sign/scale."""
    if len(raw_words) != reg.count:
        raise ValueError(f"expected {reg.count} words, got {len(raw_words)}")
    if reg.count == 1:
        raw = raw_words[0]
        if reg.signed and raw >= 1 << 15:
            raw -= 1 << 16
    else:
        # low word first (Deye 32-bit convention)
        raw = raw_words[0] | (raw_words[1] << 16)
        if reg.signed and raw >= 1 << 31:
            raw -= 1 << 32
    # round away binary float noise (655377 * 0.1 = 65537.700000000004)
    return round((raw + reg.offset) * reg.scale, 4)


def _r(metric: str, address: int, **kw) -> RegisterDef:
    return RegisterDef(metric, address, **kw)


# --------------------------------------------------------------------------- HOT
HOT: list[RegisterDef] = [
    _r("deye_inverter_run_state", 500,
       unit="state",
       description="0 standby / 1 self-check / 2 normal / 3 alarm / 4 fault",
       enum={0: "standby", 1: "self-check", 2: "normal", 3: "alarm", 4: "fault"}),
    _r("deye_pv_power_w", 672, labels=(("string", "1"),)),
    _r("deye_pv_power_w", 673, labels=(("string", "2"),)),
    _r("deye_battery_temperature_c", 586, scale=0.1, offset=-1000, unit="C"),
    _r("deye_battery_voltage_v", 587, scale=0.01, unit="V"),
    _r("deye_battery_soc_percent", 588, unit="%",
       description="battery state of charge"),
    _r("deye_battery_power_w", 590, signed=True, unit="W",
       description="positive = discharging, negative = charging (confirm at calibration)"),
    _r("deye_battery_current_a", 591, signed=True, scale=0.01, unit="A"),
    _r("deye_grid_frequency_hz", 609, scale=0.01, unit="Hz"),
    _r("deye_grid_power_w_total", 619, signed=True, unit="W",
       description="signed external-CT/meter power; + import, - export (confirm at calibration)"),
    _r("deye_inverter_power_w_total", 636, signed=True, unit="W"),
    _r("deye_load_power_w_total", 653, signed=True, unit="W"),
]

# -------------------------------------------------------------------------- COLD
COLD: list[RegisterDef] = [
    # identity (PDU register 0 carries the family device type)
    _r("deye_inverter_device_type", 0, tier=Tier.COLD,
       description="family id; expect 0x0500 (1280) for SG04LP3/SG05LP3 three-phase LV"),
    # PV strings
    _r("deye_pv_voltage_v", 676, tier=Tier.COLD, labels=(("string", "1"),), scale=0.1, unit="V"),
    _r("deye_pv_current_a", 677, tier=Tier.COLD, labels=(("string", "1"),), scale=0.1, unit="A"),
    _r("deye_pv_voltage_v", 678, tier=Tier.COLD, labels=(("string", "2"),), scale=0.1, unit="V"),
    _r("deye_pv_current_a", 679, tier=Tier.COLD, labels=(("string", "2"),), scale=0.1, unit="A"),
    # battery extras
    _r("deye_battery_corrected_capacity_ah", 592, tier=Tier.COLD, unit="Ah"),
    # grid per-phase
    _r("deye_grid_voltage_v", 598, tier=Tier.COLD, labels=(("phase", "L1"),), scale=0.1, unit="V"),
    _r("deye_grid_voltage_v", 599, tier=Tier.COLD, labels=(("phase", "L2"),), scale=0.1, unit="V"),
    _r("deye_grid_voltage_v", 600, tier=Tier.COLD, labels=(("phase", "L3"),), scale=0.1, unit="V"),
    _r("deye_grid_power_w", 616, tier=Tier.COLD, labels=(("phase", "L1"),), signed=True, unit="W"),
    _r("deye_grid_power_w", 617, tier=Tier.COLD, labels=(("phase", "L2"),), signed=True, unit="W"),
    _r("deye_grid_power_w", 618, tier=Tier.COLD, labels=(("phase", "L3"),), signed=True, unit="W"),
    _r("deye_grid_internal_power_w", 607, tier=Tier.COLD, signed=True, unit="W",
       description="inverter-internal grid power estimate (no CT needed)"),
    _r("deye_inverter_frequency_hz", 638, tier=Tier.COLD, scale=0.01, unit="Hz"),
    # load per-phase
    _r("deye_load_voltage_v", 644, tier=Tier.COLD, labels=(("phase", "L1"),), scale=0.1, unit="V"),
    _r("deye_load_voltage_v", 645, tier=Tier.COLD, labels=(("phase", "L2"),), scale=0.1, unit="V"),
    _r("deye_load_voltage_v", 646, tier=Tier.COLD, labels=(("phase", "L3"),), scale=0.1, unit="V"),
    _r("deye_load_power_w", 650, tier=Tier.COLD, labels=(("phase", "L1"),), signed=True, unit="W"),
    _r("deye_load_power_w", 651, tier=Tier.COLD, labels=(("phase", "L2"),), signed=True, unit="W"),
    _r("deye_load_power_w", 652, tier=Tier.COLD, labels=(("phase", "L3"),), signed=True, unit="W"),
    # temperatures
    _r("deye_ac_temperature_c", 541, tier=Tier.COLD, scale=0.1, offset=-1000, unit="C",
       description="inverter AC-side temperature"),
    _r("deye_dc_temperature_c", 540, tier=Tier.COLD, scale=0.1, offset=-1000, unit="C",
       description="inverter DC-side temperature"),
    # generator / micro-inverter port
    _r("deye_generator_voltage_v", 661, tier=Tier.COLD, scale=0.1, unit="V"),
    _r("deye_generator_power_w", 667, tier=Tier.COLD, signed=True, unit="W"),
    # daily energy (counters reset at midnight — gauges, not Prometheus counters)
    _r("deye_pv_energy_kwh_today", 529, tier=Tier.COLD, scale=0.1, unit="kWh",
       labels=(("string", "total"),)),
    _r("deye_pv_energy_kwh_today", 530, tier=Tier.COLD, scale=0.1, unit="kWh", labels=(("string", "1"),)),
    _r("deye_pv_energy_kwh_today", 531, tier=Tier.COLD, scale=0.1, unit="kWh", labels=(("string", "2"),)),
    _r("deye_battery_charge_energy_kwh_today", 514, tier=Tier.COLD, scale=0.1, unit="kWh"),
    _r("deye_battery_discharge_energy_kwh_today", 515, tier=Tier.COLD, scale=0.1, unit="kWh"),
    _r("deye_grid_import_energy_kwh_today", 520, tier=Tier.COLD, scale=0.1, unit="kWh"),
    _r("deye_grid_export_energy_kwh_today", 521, tier=Tier.COLD, scale=0.1, unit="kWh"),
    _r("deye_load_energy_kwh_today", 526, tier=Tier.COLD, scale=0.1, unit="kWh"),
    _r("deye_production_energy_kwh_today", 501, tier=Tier.COLD, scale=0.1, unit="kWh",
       description="inverter-reported daily AC generation"),
    # lifetime energy totals — 32-bit, low word first
    _r("deye_pv_energy_kwh_total", 534, tier=Tier.COLD, count=2, scale=0.1, unit="kWh"),
    _r("deye_battery_charge_energy_kwh_total", 516, tier=Tier.COLD, count=2, scale=0.1, unit="kWh"),
    _r("deye_battery_discharge_energy_kwh_total", 518, tier=Tier.COLD, count=2, scale=0.1, unit="kWh"),
    _r("deye_grid_import_energy_kwh_total", 522, tier=Tier.COLD, count=2, scale=0.1, unit="kWh"),
    _r("deye_grid_export_energy_kwh_total", 524, tier=Tier.COLD, count=2, scale=0.1, unit="kWh"),
    _r("deye_load_energy_kwh_total", 527, tier=Tier.COLD, count=2, scale=0.1, unit="kWh"),
    # settings mirror (read-only; never written by this project)
    _r("deye_battery_max_charge_current_a", 108, tier=Tier.COLD, unit="A",
       description="inverter setting: max battery charge current"),
    _r("deye_battery_max_discharge_current_a", 109, tier=Tier.COLD, unit="A",
       description="inverter setting: max battery discharge current"),
    _r("deye_max_sell_power_w", 143, tier=Tier.COLD, unit="W",
       description="inverter setting: max export power setpoint"),
    _r("deye_work_mode", 142, tier=Tier.COLD,
       description="inverter setting: 0 sell-first / 1 zero-export-to-load / 2 zero-export-to-CT",
       enum={0: "sell-first", 1: "zero-export-to-load", 2: "zero-export-to-CT"}),
    _r("deye_battery_control_mode", 111, tier=Tier.COLD,
       description="inverter setting: 0 voltage / 1 SOC / 2 no-battery",
       enum={0: "voltage", 1: "soc", 2: "no-battery"}),
]

# ----------------------------------------------------------------------- STARTUP
STARTUP: list[RegisterDef] = []  # see SERIAL_* below (string register, handled specially)

ALL = HOT + COLD + STARTUP

# Serial number: 5 holding registers starting at PDU 3 = 10 ASCII bytes
# (read once at boot, exposed as a constant-1 gauge with a `serial` label).
SERIAL_ADDRESS = 3
SERIAL_WORDS = 5


BLOCK_MAX_GAP = 4    # bridge holes of at most this many registers inside one request
BLOCK_MAX_LEN = 30   # keep each RTU request short (modbusmanager.com guidance)


@dataclass(frozen=True)
class ReadRange:
    start: int
    count: int


def plan_blocks(
    tier: str,
    max_gap: int = BLOCK_MAX_GAP,
    max_len: int = BLOCK_MAX_LEN,
) -> list[ReadRange]:
    """Merge a tier's registers into the fewest safe contiguous RTU reads.

    A register joins the open range only if the *gap* before it is at most
    `max_gap` registers and the merged range stays within `max_len`. Holes in
    the Deye map return garbage/zeros but every wasted word is bus time, and a
    block that reaches far past its last real register risks an
    illegal-data-address response on stricter firmware.
    """
    defs = sorted(
        (r for r in ALL if r.tier == tier),
        key=lambda r: (r.address, -r.count),
    )
    spans: list[list[int]] = []  # [start, end_exclusive]
    for d in defs:
        end = d.address + d.count
        if (
            spans
            and d.address - spans[-1][1] <= max_gap
            and end - spans[-1][0] <= max_len
        ):
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([d.address, end])
    return [ReadRange(s, e - s) for s, e in spans]


def definitions_for(tier: str) -> list[RegisterDef]:
    return [r for r in ALL if r.tier == tier]


def find_def(metric_substr: str) -> list[RegisterDef]:
    """Test/calibration helper: defs whose metric contains the substring."""
    return [r for r in ALL if metric_substr in r.metric]
