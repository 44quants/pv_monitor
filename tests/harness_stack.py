#!/usr/bin/env python3
"""Stack-level harness: real Prometheus + Alertmanager against the simulated
inverter — no Docker, no hardware.

Verifies the parts unit tests cannot:
  * Prometheus actually scrapes `pvlogger serve` /metrics
  * the shipped alert rules + daily recording rules evaluate
  * a fired alert reaches Alertmanager and is pushed to the (fake) ntfy webhook
  * the /federate endpoint used by prometheus-archive exposes *_day series

Run:  .venv/bin/python tests/harness_stack.py
Deps: downloads prometheus + alertmanager binaries into .harness/ once.
"""

from __future__ import annotations

import http.server
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STACKS = os.path.join(REPO, "stacks")
WORK = os.path.join(REPO, ".harness")

PROM_VER = "3.16.0"
AM_VER = "0.35.1"
METRICS_PORT = 19099
PROM_PORT = 19090
AM_PORT = 19093
NTFY_PORT = 19199


def fetch(url: str, dest: str) -> str:
    if os.path.exists(dest):
        return dest
    print(f"  downloading {url}")
    data = urllib.request.urlopen(url, timeout=120).read()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        member = next(m for m in tf.getmembers()
                      if m.name.endswith("/" + os.path.basename(dest)))
        member.name = os.path.basename(member.name)
        tf.extract(member, os.path.dirname(dest), filter="data")
    os.chmod(dest, 0o755)
    return dest


def prom_bin() -> str:
    return fetch(
        f"https://github.com/prometheus/prometheus/releases/download/"
        f"v{PROM_VER}/prometheus-{PROM_VER}.linux-amd64.tar.gz",
        os.path.join(WORK, "prometheus"),
    )


def am_bin() -> str:
    return fetch(
        f"https://github.com/prometheus/alertmanager/releases/download/"
        f"v{AM_VER}/alertmanager-{AM_VER}.linux-amd64.tar.gz",
        os.path.join(WORK, "alertmanager"),
    )


class WebhookSink:
    """Minimal stand-in for the ntfy container: records every POST body."""

    def __init__(self, port: int) -> None:
        self.hits: list[bytes] = []

        sink = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                sink.hits.append(body)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a) -> None:
                pass

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def wait_hit(self, needle: str, timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if any(needle.encode() in h for h in self.hits):
                return True
            time.sleep(0.5)
        return False


def api(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.loads(r.read())


def wait_for(desc: str, fn, timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if fn():
                print(f"  [ok] {desc}")
                return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.0)
    raise SystemExit(f"FAIL: timed out waiting for {desc}")


def main() -> int:
    os.makedirs(WORK, exist_ok=True)
    # wipe persisted state — alertmanager's nflog would dedupe alerts it
    # already notified about in a previous harness run
    import shutil

    for d in ("am-data", "prom-data"):
        shutil.rmtree(os.path.join(WORK, d), ignore_errors=True)
    procs: list[subprocess.Popen] = []
    try:
        print("1. binaries")
        prometheus = prom_bin()
        alertmanager = am_bin()

        print("2. starting the simulated inverter + pvlogger")
        sim_py = (
            "from pvlogger.sim import SimSlave, DEMO_REGISTERS; "
            "s = SimSlave(dict(DEMO_REGISTERS)); "
            "print(s.device, flush=True); "
            "import signal; signal.pause()"
        )
        sim = subprocess.Popen(
            [sys.executable, "-c", sim_py],
            stdout=subprocess.PIPE, text=True, cwd=REPO,
            env={**os.environ, "PYTHONPATH": os.path.join(REPO, "src")},
        )
        procs.append(sim)
        device = sim.stdout.readline().strip()
        assert re.match(r"/dev/pts/\d+", device), device
        print(f"  sim inverter on {device}")

        serve = subprocess.Popen(
            [sys.executable, "-m", "pvlogger", "serve",
             "--port", device, "--hot", "2", "--cold", "2",
             "--metrics-port", str(METRICS_PORT)],
            cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONPATH": os.path.join(REPO, "src")},
        )
        procs.append(serve)

        wait_for(
            "pvlogger /metrics live",
            lambda: "deye_battery_soc_percent" in urllib.request.urlopen(
                f"http://127.0.0.1:{METRICS_PORT}/metrics", timeout=2
            ).read().decode(),
        )

        print("3. alertmanager + fake ntfy receiver")
        sink = WebhookSink(NTFY_PORT)
        am_cfg = os.path.join(WORK, "alertmanager.yml")
        with open(am_cfg, "w") as f:
            f.write(
                "route:\n"
                "  receiver: ntfy\n"
                "  group_wait: 5s\n"
                "  repeat_interval: 1m\n"
                "receivers:\n"
                "  - name: ntfy\n"
                "    webhook_configs:\n"
                f"      - url: http://127.0.0.1:{NTFY_PORT}/pv\n"
                "        send_resolved: true\n"
            )
        procs.append(subprocess.Popen(
            [alertmanager,
             "--config.file", am_cfg,
             "--storage.path", os.path.join(WORK, "am-data"),
             f"--web.listen-address=127.0.0.1:{AM_PORT}"],
            stdout=open(os.path.join(WORK, "alertmanager.log"), "w"),
            stderr=subprocess.STDOUT,
        ))

        print("4. real Prometheus with the shipped configs + rules")
        # ship the real daily rules but at 5s eval so the *_day series
        # materialize inside the harness run (15m would be too slow)
        daily_fast = os.path.join(WORK, "daily-fast.yaml")
        with open(os.path.join(STACKS, "prometheus/rules/daily.yaml")) as f:
            daily = f.read().replace("interval: 15m", "interval: 5s")
        with open(daily_fast, "w") as f:
            f.write(daily)
        prom_cfg = os.path.join(WORK, "prometheus.yml")
        with open(prom_cfg, "w") as f:
            f.write(
                "global:\n"
                "  scrape_interval: 5s\n"
                "  evaluation_interval: 5s\n"
                "rule_files:\n"
                f"  - {STACKS}/prometheus/rules/alerts.yaml\n"
                f"  - {daily_fast}\n"
                "alerting:\n"
                "  alertmanagers:\n"
                "    - static_configs:\n"
                f"        - targets: ['127.0.0.1:{AM_PORT}']\n"
                "scrape_configs:\n"
                "  - job_name: pvlogger\n"
                "    static_configs:\n"
                f"      - targets: ['127.0.0.1:{METRICS_PORT}']\n"
            )
        procs.append(subprocess.Popen(
            [prometheus,
             "--config.file", prom_cfg,
             "--storage.tsdb.path", os.path.join(WORK, "prom-data"),
             f"--web.listen-address=127.0.0.1:{PROM_PORT}"],
            stdout=open(os.path.join(WORK, "prometheus.log"), "w"),
            stderr=subprocess.STDOUT,
        ))

        wait_for(
            "pvlogger scrape target UP",
            lambda: any(
                t["health"] == "up" and t["labels"].get("job") == "pvlogger"
                for t in api(f"http://127.0.0.1:{PROM_PORT}/api/v1/targets")
                ["data"]["activeTargets"]
            ),
        )
        wait_for(
            "deye_battery_soc_percent scraped",
            lambda: api(
                f"http://127.0.0.1:{PROM_PORT}/api/v1/query"
                f"?query=deye_battery_soc_percent"
            )["data"]["result"],
        )
        wait_for(
            "alert + daily rule groups loaded",
            lambda: len(api(
                f"http://127.0.0.1:{PROM_PORT}/api/v1/rules"
            )["data"]["groups"]) >= 2,
        )
        wait_for(
            "alertmanager alive",
            lambda: urllib.request.urlopen(
                f"http://127.0.0.1:{AM_PORT}/-/healthy", timeout=2
            ).status == 200,
        )

        print("5. pushing the inverter into FAULT (run_state=4)")
        # poke the sim's register table through the sim process? The sim is a
        # subprocess — instead flip it via a second tiny sim write. Easier:
        # the sim process owns its registers; use a silent-range trick —
        # kill pvlogger's data by pointing it at a dead device would only
        # prove staleness. So: restart sim with run_state=4 in-process:
        sim.terminate()
        sim.wait(10)
        procs.remove(sim)
        regs = (
            "from pvlogger.sim import SimSlave, DEMO_REGISTERS; "
            "r = dict(DEMO_REGISTERS); r[500] = 4; "
            "s = SimSlave(r); "
            "print(s.device, flush=True); "
            "import signal; signal.pause()"
        )
        sim = subprocess.Popen(
            [sys.executable, "-c", regs],
            stdout=subprocess.PIPE, text=True, cwd=REPO,
            env={**os.environ, "PYTHONPATH": os.path.join(REPO, "src")},
        )
        procs.append(sim)
        new_device = sim.stdout.readline().strip()
        # point pvlogger at the faulting inverter (same pty path likely, but
        # restart serve to be deterministic)
        serve.terminate()
        serve.wait(10)
        procs.remove(serve)
        serve = subprocess.Popen(
            [sys.executable, "-m", "pvlogger", "serve",
             "--port", new_device, "--hot", "2", "--cold", "2",
             "--metrics-port", str(METRICS_PORT)],
            cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONPATH": os.path.join(REPO, "src")},
        )
        procs.append(serve)

        wait_for(
            "InverterFault FIRING in prometheus",
            lambda: any(
                a["labels"].get("alertname") == "InverterFault"
                and a["state"] == "firing"
                for a in api(f"http://127.0.0.1:{PROM_PORT}/api/v1/alerts")
                ["data"]["alerts"]
            ),
            timeout=90,
        )
        assert sink.wait_hit("InverterFault", timeout=60), \
            "alertmanager never delivered InverterFault to the ntfy webhook"
        print("  [ok] InverterFault pushed to the ntfy webhook")

        print("6. federation endpoint (what prometheus-archive scrapes)")
        qs = urllib.parse.urlencode({"match[]": '{__name__=~"deye_.+"}'})
        fed = urllib.request.urlopen(
            f"http://127.0.0.1:{PROM_PORT}/federate?{qs}", timeout=10,
        ).read().decode()
        assert "deye_battery_soc_percent" in fed, "federate missing pv metrics"
        print("  [ok] /federate serves the scraped series")

        wait_for(
            "daily recording rule deye_pv_kwh_day evaluated",
            lambda: api(
                f"http://127.0.0.1:{PROM_PORT}/api/v1/query"
                "?query=deye_pv_kwh_day"
            )["data"]["result"],
        )
        qs = urllib.parse.urlencode({"match[]": '{__name__=~".+_day"}'})
        fed = urllib.request.urlopen(
            f"http://127.0.0.1:{PROM_PORT}/federate?{qs}", timeout=10,
        ).read().decode()
        assert "deye_pv_kwh_day" in fed, "federate missing *_day series"
        print("  [ok] *_day aggregates federate — the archive's data path works")

        print("\nHARNESS PASS — scrape → rules → alertmanager → webhook → federate "
              "all verified end-to-end")
        return 0
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    raise SystemExit(main())
