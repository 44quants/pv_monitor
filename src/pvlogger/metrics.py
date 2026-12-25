"""Prometheus metric store for pvlogger.

Conventions:
  * Every inverter metric is namespaced with the ``deye_`` prefix so it cannot
    collide with other exporters scraped on the same host. Inverter series only
    carry the labels declared in the map (``string``, ``phase``); the constant
    ``model``/``version``/``serial`` identity lives on ``pvlogger_up`` and
    ``pvlogger_inverter_info`` — the Prometheus way of attaching const labels.
  * Counters coming from the inverter that reset (daily energy) or could ever
    reset (firmware) are exposed as **gauges**; Prometheus counters must be
    monotonic and an inverter reset would corrupt rate() math. Lifetime totals
    (32-bit) are monotonic in practice but are still gauges for the same
    safety reason — PromQL's increase()/delta() work on gauges fine.
  * An inverter gauge is only exported while it holds a real reading. It appears
    with its first successful read and is dropped again once its register block
    has gone stale — a dashboard must never show a frozen or made-up value
    (0 % SOC, 0 V grid) as if it were live.
  * Self-metrics are namespaced ``pvlogger_*`` (up, poll success/error,
    duration, last-success timestamp, inverter identity).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    generate_latest,
)

from . import __version__
from .deye_sg05lp3 import MODEL, RegisterDef, Tier

_INFO_LABELS = ("model", "version")


@dataclass
class MetricStore:
    registry: CollectorRegistry
    gauges: dict[str, Gauge]
    labelkeys: dict[str, tuple[str, ...]]
    up: Gauge
    last_success_ts: Gauge
    poll_success_total: Counter
    poll_errors_total: Counter
    poll_duration_seconds: Gauge
    inverter_info: Gauge
    _up: float = 0.0
    _live: set[str] = field(default_factory=set)  # inverter gauges now exported

    @classmethod
    def build(cls, defs: list[RegisterDef]) -> "MetricStore":
        # Consistency guard: defs sharing a metric name must share the label
        # *keys* (prometheus_client allows one named metric per registry).
        label_keys: dict[str, frozenset[str]] = {}
        for d in defs:
            keys = frozenset(k for k, _ in d.labels)
            if label_keys.setdefault(d.metric, keys) != keys:
                raise ValueError(f"metric {d.metric!r} has inconsistent label keys")
        registry = CollectorRegistry()
        gauges: dict[str, Gauge] = {}
        labelkeys: dict[str, tuple[str, ...]] = {}
        for d in defs:
            if d.metric in gauges:
                continue
            labelkeys[d.metric] = tuple(k for k, _ in d.labels)
            gauges[d.metric] = Gauge(
                d.metric,
                d.description or f"{d.metric} (register {d.address})",
                list(labelkeys[d.metric]),
                registry=None,  # registered by set() on the first real reading
            )
        up = Gauge(
            "pvlogger_up",
            "1 if the last poll cycle of every tier succeeded, else 0",
            _INFO_LABELS,
            registry=registry,
        )
        up.labels(model=MODEL, version=__version__)
        last = Gauge(
            "pvlogger_last_poll_success_timestamp_seconds",
            "Unix time of the last successful polling cycle",
            _INFO_LABELS,
            registry=registry,
        )
        last.labels(model=MODEL, version=__version__)
        success = Counter(
            "pvlogger_poll_success_total",
            "Successful polling cycles, by tier",
            ("model", "tier"),
            registry=registry,
        )
        success.labels(model=MODEL, tier=Tier.HOT)
        success.labels(model=MODEL, tier=Tier.COLD)
        success.labels(model=MODEL, tier=Tier.STARTUP)
        errors = Counter(
            "pvlogger_poll_errors_total",
            "Failed register reads, by tier and reason",
            ("model", "tier", "reason"),
            registry=registry,
        )
        for tier in (Tier.HOT, Tier.COLD, Tier.STARTUP):
            for reason in ("timeout", "modbus", "exception_response",
                           "no_response", "connect", "bad_address", "io", "error"):
                errors.labels(model=MODEL, tier=tier, reason=reason)
        duration = Gauge(
            "pvlogger_poll_duration_seconds",
            "Wall-clock duration of the last polling cycle, by tier",
            ("model", "tier"),
            registry=registry,
        )
        for tier in (Tier.HOT, Tier.COLD, Tier.STARTUP):
            duration.labels(model=MODEL, tier=tier)
        info = Gauge(
            "pvlogger_inverter_info",
            "Constant 1 with inverter identity labels (serial once read)",
            ("model", "version", "serial"),
            registry=registry,
        )
        info.labels(model=MODEL, version=__version__, serial="unknown")
        return cls(
            registry=registry,
            gauges=gauges,
            labelkeys=labelkeys,
            up=up,
            last_success_ts=last,
            poll_success_total=success,
            poll_errors_total=errors,
            poll_duration_seconds=duration,
            inverter_info=info,
        )

    def set(self, metric: str, labels: tuple[tuple[str, str], ...], value: float) -> None:
        gauge = self.gauges[metric]
        if self.labelkeys.get(metric):
            gauge.labels(**dict(labels)).set(value)
        else:
            gauge.set(value)
        if metric not in self._live:
            self.registry.register(gauge)
            self._live.add(metric)

    def drop(self, metric: str, labels: tuple[tuple[str, str], ...]) -> None:
        """Stop exporting one series whose reading is no longer trustworthy."""
        if metric not in self._live:
            return
        gauge = self.gauges[metric]
        keys = self.labelkeys[metric]
        if keys:
            values = dict(labels)
            try:
                gauge.remove(*(values[k] for k in keys))
            except KeyError:
                pass  # this label set was never read
            if any(m.samples for m in gauge.collect()):
                return  # other label sets are still live
        self.registry.unregister(gauge)
        self._live.discard(metric)

    def note_success(self, tier: str, duration_s: float) -> None:
        self.poll_success_total.labels(model=MODEL, tier=tier).inc()
        self.poll_duration_seconds.labels(model=MODEL, tier=tier).set(duration_s)
        self.last_success_ts.labels(model=MODEL, version=__version__).set(time.time())

    def note_error(self, tier: str, reason: str) -> None:
        self.poll_errors_total.labels(model=MODEL, tier=tier, reason=reason).inc()

    def set_up(self, value: float) -> None:
        self._up = value
        self.up.labels(model=MODEL, version=__version__).set(value)

    @property
    def up_value(self) -> float:
        return self._up

    @property
    def last_success(self) -> float | None:
        """Unix time of the last good poll, None if there has not been one yet."""
        return self.registry.get_sample_value(
            "pvlogger_last_poll_success_timestamp_seconds",
            {"model": MODEL, "version": __version__},
        ) or None

    def set_serial(self, serial: str) -> None:
        # once the real serial is read, retire the placeholder series
        if serial != "unknown":
            self.inverter_info.labels(
                model=MODEL, version=__version__, serial="unknown"
            ).set(0)
        self.inverter_info.labels(model=MODEL, version=__version__, serial=serial).set(1)

    def render(self) -> bytes:
        return generate_latest(self.registry)

    def content_type(self) -> str:
        return CONTENT_TYPE_LATEST
