#!/usr/bin/env python3
"""ds-gateway: a concurrency-limiting reverse proxy in front of one upstream.

Owner's word 2026-12-21: at most 16 tabs may talk to the DeepSeek server at
once, fewer when it answers slowly -- down to one in the worst case. Requests
beyond the limit wait in a FIFO queue; nobody is refused or cut off, and the
wait itself must not trip a client timeout (there is no queue timeout).

The limit moves on its own: any bad signal in a window (connect error, reset
mid-stream, 5xx/429, slow first byte, stalled stream) halves it; a clean
window raises it by one. Every number lives in the config file.

The proxy is transparent: it forwards bytes both ways as they arrive, holds no
credentials of its own (Authorization passes through), and never buffers a
whole response. State -- the current limit, in-flight and waiting counts,
first-byte latency -- is written to a JSON file every second for status tools.

Stdlib only: the gateway sits on the critical path of every DeepSeek tab, so
it must not grow a dependency that a broken venv could take down with it.
"""

import argparse
import asyncio
import contextlib
import json
import os
import ssl
import sys
import time
from collections import deque

# Hop-by-hop headers (RFC 2616 13.5.1): the proxy speaks Connection: close on
# both sides and must not forward these verbatim.
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-connection", "te", "trailer",
    "transfer-encoding", "upgrade", "proxy-authenticate", "proxy-authorization",
}

DEFAULT_CONFIG = {
    "listen_hosts": ["192.168.1.226", "127.0.0.1"],
    "port": 11150,
    "upstream_host": "llm.exan.tech",
    "upstream_port": 443,
    "upstream_tls": True,
    # Empty string = connect to the upstream directly; otherwise an
    # http://host:port proxy is asked for a CONNECT tunnel.
    "upstream_proxy": "",
    "limit_start": 16,
    "limit_min": 1,
    "limit_max": 16,
    # Control window: bad signals halve the limit, a clean window adds one.
    "window_sec": 30,
    # First-byte latency above this (p95 of the window) counts as "the server
    # is slow". Placeholder until the healthy norm is measured on live
    # traffic; the state file carries p50/p95 to calibrate against.
    "ttfb_slow_ms": 30000,
    "connect_timeout_sec": 15,
    # No response head for this long after the request left = bad signal.
    "response_head_timeout_sec": 120,
    # No bytes for this long mid-stream = the stream is dead = bad signal.
    "stall_timeout_sec": 300,
    # Reading the request head from the client is not limited by the gate;
    # this only bounds a broken client.
    "client_head_timeout_sec": 60,
    "state_file": "/run/ds-gateway/state.json",
    # Recent first-byte samples the percentiles are computed over.
    "history": 240,
}


def log(msg):
    print("%s ds-gateway: %s" % (time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()), msg), flush=True)


def load_config(path):
    cfg = dict(DEFAULT_CONFIG)
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            # JSON has no comments; the ansible_managed marker (and anything
            # else a human annotates) is stripped before parsing.
            text = "".join(
                line for line in f if not line.lstrip().startswith("#"))
        cfg.update(json.loads(text))
    for key in ("limit_start", "limit_min", "limit_max"):
        cfg[key] = int(cfg[key])
    return cfg


def percentile(values, pct):
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


class Gate:
    """A counting gate whose width can change while waiters are queued.

    acquire() blocks (FIFO among waiters) until a slot is free: in_flight is
    kept under limit. Shrinking the limit does not interrupt running requests
    -- they hold their slot until the response stream ends, as the owner asked.
    """

    def __init__(self, start):
        self.limit = start
        self.in_flight = 0
        self.waiting = 0
        self._cond = asyncio.Condition()

    async def acquire(self):
        async with self._cond:
            if self.in_flight >= self.limit:
                self.waiting += 1
                try:
                    await self._cond.wait_for(lambda: self.in_flight < self.limit)
                finally:
                    self.waiting -= 1
            self.in_flight += 1

    async def release(self):
        async with self._cond:
            self.in_flight -= 1
            self._cond.notify()

    async def set_limit(self, new_limit):
        async with self._cond:
            if new_limit == self.limit:
                return False
            self.limit = new_limit
            self._cond.notify_all()
            return True


class Signals:
    """What the control loop decides on: per-window bad events and latency."""

    def __init__(self, history):
        self.history = deque(maxlen=history)
        self.queue_history = deque(maxlen=history)
        self.window_bad = 0
        self.window_ttfb = []
        self.total_bad = 0
        self.total_ok = 0
        self.last_error = ""

    def bad(self, kind, detail=""):
        self.window_bad += 1
        self.total_bad += 1
        self.last_error = "%s %s" % (kind, detail) if detail else kind
        log("bad signal: %s %s" % (kind, detail))

    def ttfb(self, ms):
        self.window_ttfb.append(ms)
        self.history.append(ms)

    def ok(self):
        self.total_ok += 1

    def queue_wait(self, ms):
        self.queue_history.append(ms)

    def window_reset(self):
        bad = self.window_bad
        ttfbs = self.window_ttfb
        self.window_bad = 0
        self.window_ttfb = []
        return bad, ttfbs


def parse_head(head_bytes):
    """Request/response head -> (first line parts, [(name, value)])."""
    lines = head_bytes.split(b"\r\n")
    first = lines[0].decode("latin-1")
    headers = []
    for raw in lines[1:]:
        if not raw:
            continue
        name, _, value = raw.decode("latin-1").partition(":")
        headers.append((name.strip().lower(), value.strip()))
    return first, headers


def rebuild_head(first_line, headers, host=None):
    out = [first_line]
    for name, value in headers:
        if name in HOP_BY_HOP or name == "host":
            continue
        out.append("%s: %s" % (name, value))
    if host is not None:
        # Host first, as an origin server expects.
        out.insert(1, "Host: %s" % host)
    out.append("Connection: close")
    return ("\r\n".join(out) + "\r\n\r\n").encode("latin-1")


async def connect_upstream(cfg):
    """A plain or CONNECT-tunnelled connection, then TLS if asked for."""
    host, port = cfg["upstream_host"], int(cfg["upstream_port"])
    proxy = cfg.get("upstream_proxy") or ""
    if proxy:
        phost, _, pport = proxy.removeprefix("http://").partition(":")
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(phost, int(pport)), timeout=cfg["connect_timeout_sec"])
        writer.write(("CONNECT %s:%d HTTP/1.1\r\nHost: %s:%d\r\n\r\n"
                      % (host, port, host, port)).encode("ascii"))
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=cfg["connect_timeout_sec"])
        if b" 200 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError("proxy CONNECT refused: %r" % head.split(b"\r\n", 1)[0])
    else:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=cfg["connect_timeout_sec"])
    if cfg["upstream_tls"]:
        ctx = ssl.create_default_context()
        # Speak HTTP/1.1 only: offering h2 would let the server pick it and
        # turn our request line into an invalid preface.
        ctx.set_alpn_protocols(["http/1.1"])
        # The upgrade needs a FRESH protocol: reusing the one from
        # open_connection replays connection_made into a StreamReader whose
        # transport is already set ("Transport already set" assert inside
        # SSLProtocol), and the connection dies on the spot (s8 2026-12-21).
        loop = asyncio.get_running_loop()
        plain_writer = writer
        tls_reader = asyncio.StreamReader(limit=2 ** 16)
        protocol = asyncio.StreamReaderProtocol(tls_reader)
        # Timeout via asyncio.timeout, NOT wait_for: wait_for runs the
        # coroutine in a child task, and that task boundary made the upgrade
        # racy in testing. asyncio.timeout cancels this task instead of
        # spawning one.
        async with asyncio.timeout(cfg["connect_timeout_sec"]):
            transport = await loop.start_tls(
                writer.transport, protocol, ctx, server_hostname=host)
        reader = tls_reader
        writer = asyncio.StreamWriter(transport, protocol, reader, loop)
        # The plain-leg objects must outlive the upgrade: dropping the last
        # reference to the plain StreamWriter lets the collector close the
        # underlying socket, and the fresh TLS transport dies with
        # closing=True the moment the caller writes (s8 2026-12-21 -- the
        # request left, nothing arrived, the upstream saw a reset).
        writer._plain_leg = (plain_writer,)
    return reader, writer


class Proxy:
    def __init__(self, cfg):
        self.cfg = cfg
        self.gate = Gate(cfg["limit_start"])
        self.signals = Signals(cfg["history"])

    async def handle(self, client_reader, client_writer):
        cfg = self.cfg
        sig = self.signals
        try:
            await self._handle(cfg, sig, client_reader, client_writer)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one broken request must not stop the proxy
            log("request failed: %r" % (exc,))
        finally:
            with contextlib.suppress(Exception):
                client_writer.close()

    async def _handle(self, cfg, sig, creader, cwriter):
        # 1. Read the request head. Not gated: a client must be able to hand
        #    us its request even when the queue ahead of it is long.
        try:
            head = await asyncio.wait_for(
                creader.readuntil(b"\r\n\r\n"), timeout=cfg["client_head_timeout_sec"])
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ConnectionResetError):
            return
        first, headers = parse_head(head)
        parts = first.split(" ")
        if len(parts) < 2:
            return
        method, path = parts[0], parts[1]
        hmap = dict(headers)

        # 2. Queue for a slot. Waiting is unbounded on purpose: the owner
        #    asked for "they wait, nobody is refused".
        queued_at = time.monotonic()
        await self.gate.acquire()
        wait_ms = (time.monotonic() - queued_at) * 1000.0
        if wait_ms > 5:
            sig.queue_wait(wait_ms)

        upstream_writer = None
        body_task = None
        try:
            # 3. Connect upstream and forward the request.
            try:
                ureader, upstream_writer = await connect_upstream(cfg)
            except (TimeoutError, OSError, ConnectionError) as exc:
                sig.bad("connect", repr(exc))
                self._reply_simple(cwriter, 502, "upstream connect failed")
                return

            up_head = rebuild_head(first, headers, host=cfg["upstream_host"])
            upstream_writer.write(up_head)

            content_length = int(hmap.get("content-length", 0) or 0)
            if content_length > 0:
                # Known body size: read it whole (prompt JSONs are small),
                # forward, and start the first-byte clock after it has left.
                try:
                    body = await asyncio.wait_for(
                        creader.readexactly(content_length), timeout=cfg["stall_timeout_sec"])
                except (asyncio.IncompleteReadError, TimeoutError, ConnectionResetError) as exc:
                    sig.bad("client-body", repr(exc))
                    return
                upstream_writer.write(body)
                await upstream_writer.drain()
                ttfb_clock = time.monotonic()
            elif hmap.get("transfer-encoding", "").lower() == "chunked":
                # Chunked upload: pipe client -> upstream until the terminal
                # chunk (upstream closes its side of the body) or the response
                # head arrives. The first-byte clock starts with the tunnel.
                ttfb_clock = time.monotonic()
                body_task = asyncio.create_task(
                    self._pipe(creader, upstream_writer))
            else:
                await upstream_writer.drain()
                ttfb_clock = time.monotonic()

            # 4. Response head. Silence here is the "server hangs" failure
            #    the whole gateway exists for. The wait races the client
            #    socket: a tab killed while the head is pending (Ctrl-C)
            #    must free its slot at once, not after head-timeout. A live
            #    client sends nothing between request and response, so
            #    read(1) on its socket just blocks; b"" or a reset means it
            #    is gone -- not a server problem, so no bad signal.
            head_task = asyncio.ensure_future(ureader.readuntil(b"\r\n\r\n"))
            client_gone = asyncio.ensure_future(creader.read(1))
            done, _ = await asyncio.wait(
                {head_task, client_gone},
                timeout=cfg["response_head_timeout_sec"],
                return_when=asyncio.FIRST_COMPLETED)
            if not done:
                head_task.cancel()
                client_gone.cancel()
                sig.bad("head-timeout", "%ds" % cfg["response_head_timeout_sec"])
                return
            if head_task not in done:
                # The client went away while we were waiting for the head.
                # (A stray byte lands here too: a well-behaved client sends
                # nothing at this point, and the connection closes after
                # this response anyway.) Free the slot quietly.
                head_task.cancel()
                client_gone.cancel()
                return
            client_gone.cancel()
            exc = head_task.exception()
            if exc is not None:
                if isinstance(exc, (asyncio.IncompleteReadError,
                                    asyncio.LimitOverrunError, ConnectionError)):
                    sig.bad("reset", repr(exc))
                    return
                raise exc
            resp_head = head_task.result()
            ttfb_ms = (time.monotonic() - ttfb_clock) * 1000.0

            rfirst, rheaders = parse_head(resp_head)
            status_parts = rfirst.split(" ")
            status = int(status_parts[1]) if len(status_parts) > 1 and status_parts[1].isdigit() else 0
            if status >= 500 or status == 429:
                # Forwarded as-is (the client must see the server's own 5xx),
                # but it is a bad signal for the limit.
                sig.bad("status", str(status))
                sig.ttfb(ttfb_ms)
            else:
                sig.ttfb(ttfb_ms)

            cwriter.write(rebuild_head(rfirst, rheaders))
            await cwriter.drain()

            # 5. Stream the body through as it arrives, with a stall watchdog.
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        ureader.read(65536), timeout=cfg["stall_timeout_sec"])
                except TimeoutError:
                    sig.bad("stall", "%ds mid-stream" % cfg["stall_timeout_sec"])
                    return
                except (ConnectionResetError, asyncio.IncompleteReadError):
                    sig.bad("reset", "mid-stream")
                    return
                if not chunk:
                    break  # clean EOF: the response is complete
                cwriter.write(chunk)
                try:
                    await cwriter.drain()
                except (ConnectionResetError, BrokenPipeError):
                    # The tab went away (Esc, Ctrl-C). Not a server problem:
                    # no bad signal, just stop.
                    return
            sig.ok()
        finally:
            if body_task is not None:
                body_task.cancel()
            if upstream_writer is not None:
                with contextlib.suppress(Exception):
                    upstream_writer.close()
            await self.gate.release()

    async def _pipe(self, reader, writer):
        """One-way byte pipe; ends on EOF or cancellation."""
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()

    @staticmethod
    def _reply_simple(writer, code, text):
        body = ("{\"error\":{\"type\":\"ds_gateway\",\"message\":\"%s\"}}" % text).encode("ascii")
        head = ("HTTP/1.1 %d %s\r\nContent-Type: application/json\r\n"
                "Content-Length: %d\r\nConnection: close\r\n\r\n"
                % (code, text, len(body)))
        writer.write(head.encode("ascii") + body)


async def control_loop(cfg, gate, sig):
    while True:
        await asyncio.sleep(cfg["window_sec"])
        bad, ttfbs = sig.window_reset()
        p95 = percentile(ttfbs, 95)
        slow = p95 is not None and p95 > cfg["ttfb_slow_ms"]
        if bad or slow:
            new = max(cfg["limit_min"], gate.limit // 2)
            why = ("bad=%d" % bad) if bad else ("p95 ttfb %.0fms > %dms" % (p95, cfg["ttfb_slow_ms"]))
        else:
            new = min(cfg["limit_max"], gate.limit + 1)
            why = "clean window"
        if await gate.set_limit(new):
            log("limit %d -> %d (%s)" % (gate.limit if gate.limit != new else new, new, why))


async def reporter_loop(cfg, gate, sig):
    while True:
        p50 = percentile(sig.history, 50)
        p95 = percentile(sig.history, 95)
        qp95 = percentile(sig.queue_history, 95)
        state = {
            "ts": round(time.time(), 1),
            "limit": gate.limit,
            "in_flight": gate.in_flight,
            "waiting": gate.waiting,
            "ttfb_ms_p50": round(p50, 1) if p50 is not None else None,
            "ttfb_ms_p95": round(p95, 1) if p95 is not None else None,
            "ttfb_samples": len(sig.history),
            "queue_ms_p95": round(qp95, 1) if qp95 is not None else None,
            "window_bad": sig.window_bad,
            "total_bad": sig.total_bad,
            "total_ok": sig.total_ok,
            "last_error": sig.last_error,
            "upstream": cfg["upstream_host"],
            "line": "ds L=%d infl=%d wait=%d ttfb p50=%s p95=%s bad=%d" % (
                gate.limit, gate.in_flight, gate.waiting,
                ("%.1fs" % (p50 / 1000)) if p50 is not None else "-",
                ("%.1fs" % (p95 / 1000)) if p95 is not None else "-",
                sig.total_bad),
        }
        path = cfg["state_file"]
        tmp = path + ".tmp"
        with contextlib.suppress(OSError):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f)
            os.replace(tmp, path)
        await asyncio.sleep(1)


async def main_async(cfg):
    proxy = Proxy(cfg)
    servers = []
    for host in cfg["listen_hosts"]:
        server = await asyncio.start_server(proxy.handle, host, int(cfg["port"]))
        servers.append(server)
        log("listening on %s:%d -> %s:%d" % (
            host, cfg["port"], cfg["upstream_host"], cfg["upstream_port"]))
    asyncio.ensure_future(control_loop(cfg, proxy.gate, proxy.signals))
    asyncio.ensure_future(reporter_loop(cfg, proxy.gate, proxy.signals))
    await asyncio.Event().wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="/etc/roost/ds-gateway.json")
    args = parser.parse_args()
    cfg = load_config(args.config)
    log("start: limit=%d..%d start=%d window=%ds proxy=%r" % (
        cfg["limit_min"], cfg["limit_max"], cfg["limit_start"],
        cfg["window_sec"], cfg.get("upstream_proxy") or "direct"))
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main_async(cfg))


if __name__ == "__main__":
    main()
