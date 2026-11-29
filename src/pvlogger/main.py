"""pvlogger — polling loop, metrics server and CLI.

Usage:
  pvlogger serve --port /dev/ttyUSB0 [--slave 1] [--hot 5] [--cold 60]
                  [--metrics-port 9999] [--otlp http://jaeger:4317]
  pvlogger calibrate --port /dev/ttyUSB0 check
  pvlogger calibrate --port /dev/ttyUSB0 dump 0 64
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .deye_sg05lp3 import (
    MODEL,
    EXPECTED_DEVICE_TYPE,
    SERIAL_ADDRESS,
    SERIAL_WORDS,
    ReadRange,
    Tier,
    definitions_for,
    decode_register,
    plan_blocks,
)
from .metrics import MetricStore
from .modbus_rtu import BusError, ModbusRtuReader, Reader
from .tracing import configure_tracing, shutdown_tracing

log = logging.getLogger("pvlogger")

STOP = threading.Event()


# --------------------------------------------------------------------- Poller

class Poller:
    """Tiered read-only polling of the inverter, publishing to a MetricStore."""

    def __init__(
        self,
        reader: Reader,
        store: MetricStore,
        tracer,
        hot_interval: float = 5.0,
        cold_interval: float = 60.0,
        startup_interval: float = 86400.0,
        stale_after_failures: int = 3,
    ) -> None:
        self._reader = reader
        self._store = store
        self._tracer = tracer
        self._tiers: dict[str, tuple[list[ReadRange], dict[int, list[int]]]] = {}
        for tier in (Tier.HOT, Tier.COLD):
            blocks = plan_blocks(tier)
            self._tiers[tier] = (blocks, {b.start: b.count for b in blocks})
        self._hot_interval = hot_interval
        self._cold_interval = cold_interval
        self._startup_interval = startup_interval
        self._stale_after = stale_after_failures
        self._consecutive_failures = 0
        self._support_read = getattr(reader, "reconnect", None)

    # -- one tier ----------------------------------------------------------
    def cycle(self, tier: str) -> bool:
        blocks, _ = self._tiers.get(tier, ([], {}))
        t0 = time.monotonic()
        ok = True
        with self._tracer.start_as_current_span(
            f"deye.poll.{tier}",
            attributes={"pvlogger.tier": tier, "pvlogger.blocks": len(blocks)},
        ) as span:
            for b in blocks:
                with self._tracer.start_as_current_span(
                    "deye.modbus.read",
                    attributes={
                        "pvlogger.tier": tier,
                        "deye.address": b.start,
                        "deye.registers": b.count,
                    },
                ) as read_span:
                    try:
                        words = self._reader.read_range(b.start, b.count)
                    except BusError as exc:
                        ok = False
                        self._store.note_error(tier, exc.reason)
                        read_span.set_attribute("pvlogger.error", exc.reason)
                        log.warning("%s: read(%d,%d) failed: %s", tier, b.start, b.count, exc)
                        continue
                self._publish(tier, b, words)
        span.set_attribute("pvlogger.ok", ok)
        if ok:
            self._consecutive_failures = 0
            self._store.note_success(tier, time.monotonic() - t0)
        else:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self._stale_after:
                self._store.set_stale()
                if self._support_read:
                    try:
                        self._support_read()
                    except Exception as exc:  # noqa: BLE001 — log & keep trying
                        log.error("reconnect failed: %r", exc)
        return ok

    def _publish(self, tier: str, block: ReadRange, words: list[int]) -> None:
        """Write every def of `tier` covered by `block` into the store."""
        defs = definitions_for(tier)
        base = block.start
        for d in defs:
            if d.address < base or d.address >= base + block.count:
                continue
            i = d.address - base
            raw = words[i : i + d.count]
            if len(raw) != d.count:
                log.error("%s: word slice out of range for %s", tier, d.metric)
                continue
            try:
                self._store.set(d.metric, d.labels, decode_register(raw, d))
            except Exception as exc:  # noqa: BLE001 — never take down the loop
                log.error("%s: decode failed for %s: %r", tier, d.metric, exc)

    # -- serial (STARTUP) ---------------------------------------------------
    def read_serial(self) -> bool:
        try:
            words = self._reader.read_range(SERIAL_ADDRESS, SERIAL_WORDS)
        except BusError as exc:
            # identity is best-effort; do not flip `up` for it
            self._store.note_error(Tier.STARTUP, exc.reason)
            return False
        payload = b"".join(w.to_bytes(2, "big") for w in words)
        serial = payload.decode("ascii", "replace").strip("\x00 \t").strip() or "unknown"
        self._store.set_serial(serial)
        log.info("inverter serial: %s", serial)
        # opportunistically validate family id
        try:
            dev = self._reader.read_range(0, 1)
            self._store.set(
                "deye_inverter_device_type", (), int(dev[0])
            )
            if int(dev[0]) != EXPECTED_DEVICE_TYPE:
                log.warning(
                    "device type 0x%04X differs from expected 0x%04X — "
                    "register map may not fit this firmware; verify with `pvlogger calibrate check`",
                    int(dev[0]), EXPECTED_DEVICE_TYPE,
                )
        except BusError as exc:
            log.debug("device-type read failed: %s", exc)
        return True

    # -- loop ----------------------------------------------------------------
    def run_forever(self) -> None:
        log.info(
            "starting poller: hot=%.1fs cold=%.1fs (serial at boot + every %ds)",
            self._hot_interval, self._cold_interval, self._startup_interval,
        )
        self.read_serial()
        next_hot = next_cold = next_startup = time.monotonic()
        while not STOP.is_set():
            now = time.monotonic()
            if now >= next_hot:
                self.cycle(Tier.HOT)
                next_hot = time.monotonic() + self._hot_interval
            if now >= next_cold:
                self.cycle(Tier.COLD)
                next_cold = time.monotonic() + self._cold_interval
            if now >= next_startup:
                self.read_serial()
                next_startup = time.monotonic() + self._startup_interval
            STOP.wait(0.2)
        log.info("poller stopped")


# ------------------------------------------------------------- metrics server

class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 — http.server API
        if self.path == "/metrics":
            body = self.server.store.render()  # type: ignore[attr-defined]
            self._reply(200, self.server.store.content_type(), body)  # type: ignore[attr-defined]
        elif self.path == "/healthz":
            body = json.dumps(
                {"ok": not STOP.is_set(), "version": __version__, "inverter": MODEL}
            ).encode()
            self._reply(200, "application/json", body)
        else:
            self._reply(404, "text/plain", b"not found\n")

    def _reply(self, code: int, ctype: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:  # keep stdout clean
        log.debug("http: %s", args[0] if args else "")


def serve_metrics(port: int, store: MetricStore) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("0.0.0.0", port), _Handler)
    httpd.store = store  # type: ignore[attr-defined]
    threading.Thread(target=httpd.serve_forever, name="metrics-http", daemon=True).start()
    return httpd


# --------------------------------------------------------------------- CLI

def _cmd_serve(args: argparse.Namespace) -> int:
    store = MetricStore.build(definitions_for(Tier.HOT) + definitions_for(Tier.COLD))
    tracer = configure_tracing(args.otlp)
    with ModbusRtuReader(
        args.port,
        slave_id=args.slave,
        baudrate=args.baudrate,
        parity=args.parity,
        stopbits=args.stopbits,
        timeout_s=args.timeout,
        pdu_offset=args.pdu_offset,
    ) as reader:
        poller = Poller(
            reader,
            store,
            tracer,
            hot_interval=args.hot,
            cold_interval=args.cold,
            startup_interval=args.startup,
        )
        httpd = serve_metrics(args.metrics_port, store)
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: STOP.set())
        try:
            poller.run_forever()
        finally:
            httpd.shutdown()
            shutdown_tracing()
    return 0


def _print_words(reader: Reader, start: int, count: int) -> None:
    words = reader.read_range(start, count)
    table = {(d.address, d.count): d for d in (
        *definitions_for(Tier.HOT), *definitions_for(Tier.COLD)
    )}
    print(f"{'addr':>6}  {'hex':>10}  {'dec':>12}  decoded")
    for i, w in enumerate(words):
        addr = start + i
        decoded = ""
        for (da, dc), d in table.items():
            if da == addr:
                try:
                    decoded = decode_register(words[addr - start : addr - start + dc], d)
                    decoded = f"{decoded:g}  [{d.metric}]"
                except Exception:  # noqa: BLE001
                    pass
                if d.count == 2:
                    i += 1  # swallow the high word of a 32-bit value
                break
        print(f"{addr:>6}  0x{w:04X}      {w:>12d}  {decoded}")


def _cmd_calibrate(args: argparse.Namespace) -> int:
    with ModbusRtuReader(
        args.port,
        slave_id=args.slave,
        baudrate=args.baudrate,
        parity=args.parity,
        stopbits=args.stopbits,
        timeout_s=args.timeout,
        pdu_offset=args.pdu_offset,
    ) as reader:
        if args.mode == "dump":
            _print_words(reader, args.start, args.count)
            return 0
        # check — the HMI cross-check sheet
        def rd(addr: int, count: int = 1) -> int:
            return reader.read_range(addr, count)[0]

        def signed(addr: int) -> int:
            v = rd(addr)
            return v - 0x10000 if v >= 0x8000 else v

        print(f"== calibrate / HMI cross-check against the inverter screen ({MODEL}) ==")
        dev = rd(0)
        print(f"device type      : 0x{dev:04X} (expect 0x{EXPECTED_DEVICE_TYPE:04X}) "
              f"{'OK' if dev == EXPECTED_DEVICE_TYPE else 'MISMATCH — wrong family map?'}")
        state = {0: "standby", 1: "self-check", 2: "normal", 3: "ALARM", 4: "FAULT"}
        print(f"run state        : {rd(500)} ({state.get(rd(500), '?')})")
        print(f"PV1 power        : {rd(672):.0f} W   [HMI: PV1 watts]")
        print(f"PV2 power        : {rd(673):.0f} W   [HMI: PV2 watts]")
        print(f"battery SOC      : {rd(588)} %    [HMI: battery SOC]")
        print(f"battery voltage  : {rd(587) * 0.01:.2f} V  [HMI: battery V]")
        print(f"battery power    : {signed(590)} W   (+ discharge / - charge — confirm sign!)")
        print(f"battery current  : {signed(591) / 100:.2f} A")
        print(f"battery temp     : {(rd(586) - 1000) / 10:.1f} C")
        print(f"grid power total : {signed(619):+d} W  [+ import / - export — confirm sign!]")
        print(f"load power total : {signed(653):+d} W   [HMI: home load]")
        words = reader.read_range(SERIAL_ADDRESS, SERIAL_WORDS)
        serial = b"".join(w.to_bytes(2, "big") for w in words).decode("ascii", "replace").strip("\x00 ")
        print(f"serial           : {serial or 'unreadable'}")
        print("Save this output (or screenshot the HMI) as the calibration record (PLAN.md Phase 1.4).")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="pvlogger", description=__doc__,
                               formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--log-level", default="INFO")
    sub = p.add_subparsers(dest="cmd")

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--port", required=True, help="serial device, e.g. /dev/ttyUSB0")
        sp.add_argument("--slave", type=int, default=1)
        sp.add_argument("--baudrate", type=int, default=9600)
        sp.add_argument("--parity", default="N", choices=("N", "E", "O"))
        sp.add_argument("--stopbits", type=int, default=1, choices=(1, 2))
        sp.add_argument("--timeout", type=float, default=1.0, help="modbus response timeout (s)")
        sp.add_argument("--pdu-offset", type=int, default=0,
                        help="add to every PDU address if the firmware is off-by-one (do not guess)")

    s = sub.add_parser("serve", help="run the poller (default)")
    common(s)
    s.add_argument("--hot", type=float, default=5.0, help="hot-tier interval seconds")
    s.add_argument("--cold", type=float, default=60.0, help="cold-tier interval seconds")
    s.add_argument("--startup", type=float, default=86400.0, help="serial/info re-read interval seconds")
    s.add_argument("--metrics-port", type=int, default=9999)
    s.add_argument("--otlp", default=None,
                   help="OTLP gRPC endpoint for traces, e.g. http://jaeger:4317")

    c = sub.add_parser("calibrate", help="HMI cross-check / raw register dump")
    common(c)
    c.add_argument("mode", choices=("check", "dump"))
    c.add_argument("start", nargs="?", type=int, default=0, help="dump: PDU start")
    c.add_argument("count", nargs="?", type=int, default=16, help="dump: number of registers")

    args = p.parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.cmd == "calibrate" or args.cmd is None:
        if args.cmd == "calibrate":
            return _cmd_calibrate(args)
        p.print_help()
        return 2
    return _cmd_serve(args)


if __name__ == "__main__":
    raise SystemExit(main())
