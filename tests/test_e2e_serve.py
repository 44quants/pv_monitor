"""End-to-end: `pvlogger serve` CLI + /metrics HTTP server against a fake inverter.

Covers the paths the unit tests skip: argparse, CLI wiring, the HTTP handler,
and the full metric-rendering pipeline (including the serial label).
"""

import os
import subprocess
import sys
import time
import urllib.request

from pvlogger.sim import SimSlave

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 19942
URL = f"http://127.0.0.1:{PORT}"

SERIAL_WORDS = [0x4465, 0x7965, 0x3132, 0x3334, 0x3536]  # "Deye123456"
SERIAL_WORDS_ADDR_BASE = 3  # PDU address of the serial string (deye_sg05lp3.SERIAL_ADDRESS)

REGISTERS = {
    0: 0x0500,          # device type three-phase LV
    **{SERIAL_WORDS_ADDR_BASE + i: w for i, w in enumerate(SERIAL_WORDS)},
    500: 2,             # run state: normal
    586: 1025,          # battery temp +2.5 C
    587: 5123,          # 51.23 V
    588: 78,            # 78 %
    590: 1500,          # discharging 1500 W
    591: 290,           # +2.9 A
    609: 5000,          # 50.00 Hz
    619: 65286,         # -250 W (exporting)
    636: 1300,          # inverter output W
    653: 1750,          # load W
    672: 1200,          # PV1 W
    673: 1100,          # PV2 W
    # cold tier
    676: 315,           # PV1 31.5 V
    529: 125,           # 12.5 kWh today total
    534: 17,            # PV lifetime total (32-bit low)
    535: 10,            # PV lifetime total (32-bit high)
}


def _wait_for(predicate, deadline_s: float = 20.0):
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(URL + "/metrics", timeout=1) as r:
                body = r.read().decode()
            if predicate(body):
                return body
        except Exception:  # noqa: BLE001 — server not up yet
            pass
        time.sleep(0.3)
    raise AssertionError(f"metrics endpoint never produced expected data at {URL}")


def test_serve_end_to_end():
    slave = SimSlave(registers=REGISTERS)
    proc = subprocess.Popen(
        [sys.executable, "-m", "pvlogger", "serve",
         "--port", slave.device,
         "--hot", "1", "--cold", "2",
         "--metrics-port", str(PORT)],
        cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        # wait for the COLD tier too — hot metrics appear first and the
        # assertions below cover both tiers. A bare name match is NOT enough:
        # # HELP/# TYPE lines exist before the tier has set a sample, so check
        # for a line that starts with the metric name (a real sample line).
        body = _wait_for(lambda b: "deye_battery_soc_percent" in b
                         and any(ln.startswith("deye_pv_energy_kwh_total ")
                                 for ln in b.splitlines()))
        assert 'deye_pv_power_w{string="1"} 1200.0' in body or \
               'deye_pv_power_w{string="1"} 1200' in body
        assert "deye_battery_soc_percent 78.0" in body or \
               "deye_battery_soc_percent 78" in body
        assert "deye_battery_power_w 1500.0" in body or \
               "deye_battery_power_w 1500" in body
        assert "deye_grid_power_w_total -250.0" in body or \
               "deye_grid_power_w_total -250" in body
        # 32-bit lifetime total: (17 + 10*65536) * 0.1 = 65537.7
        assert "deye_pv_energy_kwh_total 65537.7" in body
        # serial from the STARTUP read
        assert 'serial="Deye123456"' in body
        # self-metrics
        assert "pvlogger_up 1.0" in body or "pvlogger_up 1" in body
        assert "pvlogger_inverter_info" in body
        # daily energy today (12.5)
        assert 'deye_pv_energy_kwh_today{string="total"} 12.5' in body
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        slave.close()


def test_calibrate_check_against_fake_inverter():
    slave = SimSlave(registers=REGISTERS)
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pvlogger", "calibrate", "--port", slave.device, "check"],
            cwd=REPO, capture_output=True, text=True, timeout=30,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert "device type      : 0x0500" in r.stdout
        assert "78" in r.stdout.split("battery SOC")[1].splitlines()[0]
        assert "1200 W" in r.stdout
        assert "Deye123456" in r.stdout
        # sign conventions reported
        assert "-250 W" in r.stdout
        assert "battery power" in r.stdout and "1500 W" in r.stdout
    finally:
        slave.close()


def test_healthz_endpoint():
    slave = SimSlave(registers=REGISTERS)
    proc = subprocess.Popen(
        [sys.executable, "-m", "pvlogger", "serve",
         "--port", slave.device, "--hot", "300", "--cold", "300",
         "--metrics-port", str(PORT)],
        cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 20
        ok = False
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(URL + "/healthz", timeout=1) as r:
                    body = r.read()
                    assert b'"ok": true' in body
                    assert b'"telemetry_up": true' in body
                    assert b'"last_poll_success_age_s"' in body
                with urllib.request.urlopen(URL + "/", timeout=1) as r:
                    assert b"Source: https://github.com/44quants/pv_monitor" in r.read()
                    ok = True
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.3)
        assert ok
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        slave.close()


def test_serve_once_smoke():
    """`serve --once`: serial+hot+cold pass, prints the /metrics body, exit 0."""
    slave = SimSlave(registers=REGISTERS)
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pvlogger", "serve",
             "--port", slave.device, "--once",
             "--metrics-port", str(PORT)],
            cwd=REPO, capture_output=True, text=True, timeout=60,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert "deye_battery_soc_percent 78" in r.stdout
        assert 'serial="Deye123456"' in r.stdout
        assert "pvlogger_up" in r.stdout
    finally:
        slave.close()


def test_calibrate_dump_marks_mapped_registers():
    slave = SimSlave(registers=REGISTERS)
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pvlogger", "calibrate",
             "--port", slave.device, "dump", "586", "6"],
            cwd=REPO, capture_output=True, text=True, timeout=30,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        # 587 battery voltage 51.23 V and 588 SOC must be annotated
        assert "deye_battery_voltage_v" in r.stdout
        assert "deye_battery_soc_percent" in r.stdout
        assert "586" in r.stdout and "0x0401" in r.stdout  # 1025 raw
    finally:
        slave.close()


def test_calibrate_dump_swallows_32bit_high_word():
    """Regression: the old dump printed a phantom row for the high word of a
    32-bit register (the `i += 1` inside a for-loop did nothing)."""
    slave = SimSlave(registers={534: 17, 535: 10})
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pvlogger", "calibrate",
             "--port", slave.device, "dump", "534", "4"],
            cwd=REPO, capture_output=True, text=True, timeout=30,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        lines = [ln for ln in r.stdout.splitlines() if ln.strip().startswith("5")]
        # 534 decoded + 536/537 raw — register 535 must NOT get its own row
        assert [ln[:6].strip() for ln in lines] == ["534", "536", "537"]
        assert "65537.7" in r.stdout
    finally:
        slave.close()


def _cli(*args, timeout=20):
    return subprocess.run([sys.executable, "-m", "pvlogger", *args],
                          cwd=REPO, capture_output=True, text=True, timeout=timeout)


def test_calibrate_on_silent_bus_explains_instead_of_traceback():
    slave = SimSlave(silent_ranges={(0, 1)})
    try:
        r = _cli("calibrate", "--port", slave.device, "--timeout", "0.2", "dump", "0", "1")
    finally:
        slave.close()
    assert r.returncode == 1
    assert "FAILED (timeout)" in r.stderr and "swap A+ and B-" in r.stderr
    assert "Traceback" not in r.stderr


def test_missing_port_fails_fast_for_one_shot_commands():
    for cmd in (("calibrate", "--port", "/dev/nope", "check"),
                ("serve", "--port", "/dev/nope", "--once")):
        r = _cli(*cmd)
        assert r.returncode != 0
        assert "does not exist" in r.stderr and "Traceback" not in r.stderr


def test_serve_without_dongle_still_answers_and_stops_cleanly():
    """/metrics must be up (pvlogger_up 0) while the serial port is missing."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "pvlogger", "serve", "--port", "/dev/nope",
         "--metrics-port", str(PORT)],
        cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        body = _wait_for(lambda b: "pvlogger_up{" in b)
        assert any(ln.startswith("pvlogger_up{") and ln.endswith(" 0.0")
                   for ln in body.splitlines())
        assert "deye_" not in body
        proc.terminate()
        assert proc.wait(timeout=5) == 0
    finally:
        proc.kill()


def test_demo_serves_a_live_inverter():
    proc = subprocess.Popen(
        [sys.executable, "-m", "pvlogger", "demo", "--metrics-port", str(PORT)],
        cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _wait_for(lambda b: "deye_load_power_w_total " in b
                  and "deye_pv_energy_kwh_total " in b)
        proc.terminate()
        assert proc.wait(timeout=5) == 0
    finally:
        proc.kill()
