"""The stack configs must agree with each other and with the exporter.

A dashboard or alert that names a metric nobody exports fails silently: the
panel says "No data", the alert never fires. These tests catch that.
"""

import json
import re
from pathlib import Path

import pytest
import yaml

from pvlogger.deye_sg05lp3 import COLD, HOT
from pvlogger.metrics import MetricStore

STACKS = Path(__file__).parent.parent / "stacks"
DASHBOARDS = sorted((STACKS / "grafana/dashboards").glob("*.json"))
METRIC = re.compile(r"\b(?:deye|pvlogger)_[a-z0-9_]+")

STORE = MetricStore.build(HOT + COLD)
EXPORTED = {d.metric for d in HOT + COLD} | {
    s.name for m in STORE.registry.collect() for s in m.samples}


def _load(name: str):
    return yaml.safe_load((STACKS / name).read_text())


def _exprs(path: Path) -> list[str]:
    return [t["expr"] for p in json.loads(path.read_text())["panels"]
            for t in p.get("targets", [])]


@pytest.mark.parametrize("path", DASHBOARDS, ids=lambda p: p.stem)
def test_dashboard_only_uses_exported_metrics(path):
    used = {m for e in _exprs(path) for m in METRIC.findall(e)}
    assert used <= EXPORTED, f"unknown metrics: {used - EXPORTED}"


def test_alerts_only_use_exported_metrics():
    for group in _load("prometheus/rules/alerts.yaml")["groups"]:
        for rule in group["rules"]:
            used = set(METRIC.findall(rule["expr"]))
            assert used <= EXPORTED, f"{rule['alert']}: {used - EXPORTED}"
            assert {"summary", "description"} <= rule["annotations"].keys()


def test_archive_keeps_every_series_the_history_dashboard_needs():
    params = _load("prometheus/prometheus-archive.yml")["scrape_configs"][0]["params"]
    patterns = []
    for match in params["match[]"]:
        m = re.fullmatch(r'\{__name__=~"(.+)"\}', match)
        patterns.append(m.group(1) if m else re.escape(match))
    used = {m for e in _exprs(STACKS / "grafana/dashboards/pv_history.json")
            for m in METRIC.findall(e)}
    assert used
    for metric in used:
        assert any(re.fullmatch(p, metric) for p in patterns), metric


def test_dashboards_are_unique_and_use_provisioned_datasources():
    sources = {d["uid"] for d in
               _load("grafana/provisioning/datasources/datasources.yml")["datasources"]}
    boards = [json.loads(p.read_text()) for p in DASHBOARDS]
    assert len({b["uid"] for b in boards}) == len(boards)
    for b in boards:
        ids = [p["id"] for p in b["panels"]]
        assert len(ids) == len(set(ids))
        assert {p["datasource"]["uid"] for p in b["panels"] if "datasource" in p} <= sources


def test_compose_hostnames_and_ports_line_up():
    services = _load("docker-compose.yml")["services"]
    # state must live where the image's unprivileged user can write
    for name, path in (("prometheus", "/prometheus"), ("prometheus-archive", "/prometheus"),
                       ("alertmanager", "/alertmanager")):
        assert any(v.endswith(f":{path}") for v in services[name]["volumes"]), name
    url = _load("alertmanager/alertmanager.yml")["receivers"][0]["webhook_configs"][0]["url"]
    host, template = re.fullmatch(r"http://([^/:]+)/pv\?template=(\w+)", url).groups()
    assert services[host]["command"] == "serve"
    assert services[host]["ports"] == ["8080:80"]
    assert (STACKS / f"ntfy/templates/{template}.yml").exists()
    for job in _load("prometheus/prometheus.yml")["scrape_configs"]:
        target = job["static_configs"][0]["targets"][0].split(":")[0]
        assert target in services or target == "localhost", target


def test_value_tiles_never_show_an_old_reading_as_current():
    """Regression: tiles with a range query kept the last value on screen
    during an outage. An instant query returns nothing once data stops."""
    for path in DASHBOARDS:
        for p in json.loads(path.read_text())["panels"]:
            if p["type"] in ("stat", "gauge"):
                assert all(t.get("instant") for t in p["targets"]), (path.stem, p["title"])
