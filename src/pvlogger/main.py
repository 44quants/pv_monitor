"""pvlogger — polling loop, metrics server and CLI.

Usage:
  pvlogger serve --port /dev/ttyUSB0 [--slave 1] [--hot 5] [--cold 60]
                  [--metrics-port 9999] [--otlp http://jaeger:4317]
  pvlogger serve --port /dev/ttyUSB0 --once   # one pass, print /metrics, exit
  pvlogger calibrate --port /dev/ttyUSB0 check
  pvlogger calibrate --port /dev/ttyUSB0 dump 0 64
  pvlogger demo                               # fake inverter + poller in one process
  pvlogger sim                                # fake inverter alone, on a pty
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from opentelemetry.trace import StatusCode

from . import SOURCE_URL, __version__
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
        self._tiers: dict[str, list[ReadRange]] = {
            tier: plan_blocks(tier) for tier in (Tier.HOT, Tier.COLD)
        }
        self._hot_interval = hot_interval
        self._cold_interval = cold_interval
        self._startup_interval = startup_interval
        self._stale_after = stale_after_failures
        self._consec: dict[str, int] = {Tier.HOT: 0, Tier.COLD: 0}
        self._block_fails: dict[tuple[str, ReadRange], int] = {}
        self._reconnect = getattr(reader, "reconnect", None)

    # -- one tier ----------------------------------------------------------
    def cycle(self, tier: str) -> bool:
        blocks = self._tiers.get(tier, [])
        t0 = time.monotonic()
        ok = True
        with self._tracer.start_as_current_span(
            f"deye.poll.{tier}",
            attributes={"pvlogger.tier": tier, "pvlogger.blocks": len(blocks)},
        ) as span:
            for b in blocks:
                if STOP.is_set():  # a dead bus costs seconds per block;
                    return False   # don't make `docker stop` wait for all of them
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
                        reason = exc.reason
                    except Exception as exc:  # noqa: BLE001 — never let one bad
                        reason = "error"      # read kill the whole loop
                        log.exception("%s: read(%d,%d) unexpected failure",
                                      tier, b.start, b.count)
                    else:
                        self._publish(tier, b, words)
                        self._block_fails[tier, b] = 0
                        continue
                    ok = False
                    self._store.note_error(tier, reason)
                    read_span.set_attribute("pvlogger.error", reason)
                    read_span.set_status(StatusCode.ERROR, reason)
                    fails = self._block_fails.get((tier, b), 0) + 1
                    self._block_fails[tier, b] = fails
                    if fails == self._stale_after:
                        self._drop(tier, b)
                    log.warning("%s: read(%d,%d) failed: %s", tier, b.start, b.count,
                                reason)
            span.set_attribute("pvlogger.ok", ok)
        self._consec[tier] = 0 if ok else self._consec.get(tier, 0) + 1
        if ok:
            self._store.note_success(tier, time.monotonic() - t0)
        # pvlogger_up is 0 whenever ANY tier has hit the stale threshold —
        # a healthy hot tier must not mask a dead cold tier. A below-threshold
        # failure alone never flips the flag in either direction.
        if any(c >= self._stale_after for c in self._consec.values()):
            self._store.set_up(0.0)
        elif ok:
            self._store.set_up(1.0)
        # reconnect on entering stale, then periodically while it stays dead
        if (
            self._consec.get(tier, 0) >= self._stale_after
            and self._consec[tier] % self._stale_after == 0
            and self._reconnect
        ):
            try:
                self._reconnect()
            except Exception as exc:  # noqa: BLE001 — log & keep trying
                log.error("reconnect failed: %r", exc)
        return ok

    def _drop(self, tier: str, block: ReadRange) -> None:
        """Withdraw a dead block's values so they can't pass for live data."""
        for d in definitions_for(tier):
            if block.start <= d.address < block.start + block.count:
                self._store.drop(d.metric, d.labels)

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
        t0 = time.monotonic()
        with self._tracer.start_as_current_span(
            "deye.poll.startup", attributes={"pvlogger.tier": Tier.STARTUP}
        ) as span:
            try:
                words = self._reader.read_range(SERIAL_ADDRESS, SERIAL_WORDS)
            except BusError as exc:
                # identity is best-effort; do not flip `up` for it
                self._store.note_error(Tier.STARTUP, exc.reason)
                span.set_attribute("pvlogger.error", exc.reason)
                return False
            except Exception:  # noqa: BLE001
                self._store.note_error(Tier.STARTUP, "error")
                span.set_attribute("pvlogger.error", "error")
                log.exception("serial read failed unexpectedly")
                return False
            payload = b"".join(w.to_bytes(2, "big") for w in words)
            serial = payload.decode("ascii", "replace").strip("\x00 \t").strip() or "unknown"
            self._store.set_serial(serial)
            log.info("inverter serial: %s", serial)
            # opportunistically validate family id
            try:
                dev = self._reader.read_range(0, 1)
                self._store.set("deye_inverter_device_type", (), int(dev[0]))
                if int(dev[0]) != EXPECTED_DEVICE_TYPE:
                    log.warning(
                        "device type 0x%04X differs from expected 0x%04X — "
                        "register map may not fit this firmware; "
                        "verify with `pvlogger calibrate check`",
                        int(dev[0]), EXPECTED_DEVICE_TYPE,
                    )
            except BusError as exc:
                log.debug("device-type read failed: %s", exc)
            self._store.note_success(Tier.STARTUP, time.monotonic() - t0)
            return True

    # -- one-shot ------------------------------------------------------------
    def run_once(self) -> bool:
        """Serial + one hot + one cold pass. Used by `serve --once` smoke runs."""
        self.read_serial()
        ok = self.cycle(Tier.HOT)
        ok = self.cycle(Tier.COLD) and ok
        return ok

    # -- loop ----------------------------------------------------------------
    def run_forever(self) -> None:
        log.info(
            "starting poller: hot=%.1fs cold=%.1fs (serial at boot + every %ds)",
            self._hot_interval, self._cold_interval, self._startup_interval,
        )
        self.read_serial()
        next_hot = next_cold = time.monotonic()
        next_startup = time.monotonic() + self._startup_interval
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

# The AGPL asks modified versions to offer their source to network users:
# if you change pvlogger and let others reach it, point SOURCE_URL at your code.
_INDEX = (
    f"pvlogger {__version__}\n\n/metrics   Prometheus metrics\n/healthz   status\n\n"
    f"Free software, AGPL-3.0-or-later. Source: {SOURCE_URL}\n"
).encode()


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 — http.server API
        store: MetricStore = self.server.store  # type: ignore[attr-defined]
        if self.path == "/metrics":
            self._reply(200, store.content_type(), store.render())
        elif self.path == "/healthz":
            last = store.last_success
            body = json.dumps(
                {
                    "ok": not STOP.is_set(),
                    "version": __version__,
                    "inverter": MODEL,
                    "telemetry_up": bool(store.up_value),
                    "last_poll_success_age_s": (
                        round(time.time() - last, 1) if last is not None else None
                    ),
                }
            ).encode()
            self._reply(200, "application/json", body)
        elif self.path == "/":
            self._reply(200, "text/plain; charset=utf-8", _INDEX)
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


def serve_metrics(host: str, port: int, store: MetricStore) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), _Handler)
    httpd.store = store  # type: ignore[attr-defined]
    threading.Thread(target=httpd.serve_forever, name="metrics-http", daemon=True).start()
    return httpd


# --------------------------------------------------------------------- CLI

def _cmd_serve(args: argparse.Namespace) -> int:
    store = MetricStore.build(definitions_for(Tier.HOT) + definitions_for(Tier.COLD))
    tracer = configure_tracing(args.otlp)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: STOP.set())
    reader = ModbusRtuReader(
        args.port,
        slave_id=args.slave,
        baudrate=args.baudrate,
        parity=args.parity,
        stopbits=args.stopbits,
        timeout_s=args.timeout,
        pdu_offset=args.pdu_offset,
        local_echo=args.local_echo,
    )
    httpd = None
    try:
        if not args.once:
            # up before the serial port is: /healthz and pvlogger_up=0 must be
            # reachable precisely when the dongle is missing
            try:
                httpd = serve_metrics(args.metrics_host, args.metrics_port, store)
            except OSError as exc:
                log.error("cannot listen on %s:%d: %s — is another pvlogger running? "
                          "(use --metrics-port)", args.metrics_host, args.metrics_port, exc)
                return 2
            log.info("metrics on http://localhost:%d/metrics", args.metrics_port)
        # keep retrying the serial port — the dongle may appear late (udev)
        while True:
            try:
                reader.connect()
                break
            except BusError as exc:
                if args.once:
                    _explain(exc, args.port)
                    return 2
                log.error("%s — retrying in 5 s", exc)
                if STOP.wait(5.0):
                    return 0
        poller = Poller(
            reader,
            store,
            tracer,
            hot_interval=args.hot,
            cold_interval=args.cold,
            startup_interval=args.startup,
        )
        if args.once:
            ok = poller.run_once()
            sys.stdout.write(store.render().decode())
            return 0 if ok else 1
        poller.run_forever()
    finally:
        if httpd:
            httpd.shutdown()
            httpd.server_close()
        reader.close()
        shutdown_tracing()
    return 0


def _print_words(reader: Reader, start: int, count: int) -> None:
    words = reader.read_range(start, count)
    table = {
        d.address: d
        for d in (*definitions_for(Tier.HOT), *definitions_for(Tier.COLD))
    }
    print(f"{'addr':>6}  {'hex':>10}  {'dec':>12}  decoded")
    i = 0
    while i < len(words):
        addr, w = start + i, words[i]
        decoded = ""
        d = table.get(addr)
        if d is not None:
            try:
                decoded = f"{decode_register(words[i : i + d.count], d):g}  [{d.metric}]"
            except Exception:  # noqa: BLE001 — window may cut a 32-bit def short
                pass
            i += d.count - 1  # swallow trailing word(s) of a 32-bit value
        print(f"{addr:>6}  0x{w:04X}      {w:>12d}  {decoded}")
        i += 1


def _explain(exc: BusError, port: str) -> None:
    """Turn a bus failure into the next thing to try, instead of a traceback."""
    if exc.reason == "connect":
        if not os.path.exists(port):
            hint = "that device does not exist — is the adapter plugged in? (ls /dev/ttyUSB*)"
        elif not os.access(port, os.R_OK | os.W_OK):
            hint = "no permission — run `sudo usermod -aG uucp $USER`, then log out and in"
        else:
            hint = "the port exists but could not be opened"
    elif exc.reason == "timeout":
        hint = (
            "the port works, but no valid answer came back.\n"
            "  - testing the adapter with nothing wired to it? this is the expected result\n"
            "  - otherwise swap A+ and B-, then check: inverter powered, the RJ45 labelled\n"
            "    \"Modbus\", slave id (HMI: Modbus SN), 9600 baud, no other bus master"
        )
    elif exc.reason == "exception_response":
        hint = "the inverter answered but refused these registers (wiring is fine)"
    else:
        hint = "see docs/USB-RS485.md, Troubleshooting"
    print(f"\nFAILED ({exc.reason}) on {port}: {hint}", file=sys.stderr)


def _cmd_calibrate(args: argparse.Namespace) -> int:
    if args.mode == "dump" and not 1 <= args.count <= 125:
        print("dump: count must be 1..125 (Modbus limit per request)", file=sys.stderr)
        return 2
    try:
        return _calibrate(args)
    except BusError as exc:
        _explain(exc, args.port)
        return 1


def _calibrate(args: argparse.Namespace) -> int:
    with ModbusRtuReader(
        args.port,
        slave_id=args.slave,
        baudrate=args.baudrate,
        parity=args.parity,
        stopbits=args.stopbits,
        timeout_s=args.timeout,
        pdu_offset=args.pdu_offset,
        local_echo=args.local_echo,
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
        run = rd(500)
        print(f"run state        : {run} ({state.get(run, '?')})")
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
        print("Save this output (or screenshot the HMI).")
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    """Fake inverter and real poller in one process, joined by a real pty."""
    from .sim import DEMO_REGISTERS, DemoDay, SimSlave

    with SimSlave(dict(DEMO_REGISTERS), tick=DemoDay(args.day_seconds)) as sim:
        log.info("DEMO: simulated inverter on %s, one day every %g s",
                 sim.device, args.day_seconds)
        return main(["--log-level", args.log_level, "serve", "--port", sim.device,
                     "--hot", "5", "--cold", "10",
                     "--metrics-port", str(args.metrics_port)])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="pvlogger", description=__doc__,
                               formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--log-level", default="INFO", type=str.upper,
                   choices=("DEBUG", "INFO", "WARNING", "ERROR"))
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
        sp.add_argument("--local-echo", action="store_true",
                        help="USB-RS485 adapter echoes transmitted bytes back (try if "
                             "reads time out although the RXD LED blinks)")

    s = sub.add_parser("serve", help="run the poller")
    common(s)
    s.add_argument("--hot", type=float, default=5.0, help="hot-tier interval seconds")
    s.add_argument("--cold", type=float, default=60.0, help="cold-tier interval seconds")
    s.add_argument("--startup", type=float, default=86400.0, help="serial/info re-read interval seconds")
    s.add_argument("--metrics-port", type=int, default=9999)
    s.add_argument("--metrics-host", default="0.0.0.0",
                   help="bind address for /metrics + /healthz (0.0.0.0 needed in docker)")
    s.add_argument("--otlp", default=os.environ.get("OTLP_ENDPOINT"),
                   help="OTLP gRPC endpoint for traces, e.g. http://jaeger:4317 "
                        "(env: OTLP_ENDPOINT)")
    s.add_argument("--once", action="store_true",
                   help="run one serial+hot+cold pass, print the /metrics body, exit "
                        "(0 ok / 1 failed) — smoke test without a daemon")

    c = sub.add_parser("calibrate", help="HMI cross-check / raw register dump")
    common(c)
    c.add_argument("mode", choices=("check", "dump"))
    c.add_argument("start", nargs="?", type=int, default=0, help="dump: PDU start")
    c.add_argument("count", nargs="?", type=int, default=16, help="dump: number of registers")

    si = sub.add_parser(
        "sim",
        help="run a fake Deye inverter on a pty — demo/test the whole pipeline "
             "with no hardware (then `serve --port <printed path>`)",
    )
    si.add_argument("--slave", type=int, default=1)
    si.add_argument("--static", action="store_true",
                    help="freeze the demo registers (no sun-curve animation)")
    dm = sub.add_parser(
        "demo", help="simulated inverter + poller in one process, no hardware needed")
    for sp in (si, dm):
        sp.add_argument("--day-seconds", type=float, default=1440.0,
                        help="length of one simulated day (default 1440: 1 s = 1 min)")
    dm.add_argument("--metrics-port", type=int, default=9999)

    args = p.parse_args(argv)
    logging.basicConfig(level=args.log_level,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.log_level != "DEBUG":
        # every failure is already reported by us, once and classified
        logging.getLogger("pymodbus").setLevel(logging.CRITICAL)
    if args.cmd == "demo":
        return _cmd_demo(args)
    if args.cmd == "serve":
        return _cmd_serve(args)
    if args.cmd == "calibrate":
        return _cmd_calibrate(args)
    if args.cmd == "sim":
        from .sim import run_sim

        return run_sim(slave_id=args.slave, static=args.static,
                       day_seconds=args.day_seconds)
    p.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
