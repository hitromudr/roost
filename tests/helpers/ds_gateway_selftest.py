#!/usr/bin/env python3
"""Self-test for ds_gateway.py against local fake upstreams.

Covers the owner's acceptance points (2026-12-21):
  * a slow/hanging server drives the limit down to 1;
  * a healthy server raises it back to 16;
  * 30 clients never make the upstream see more than L concurrent requests;
  * requests beyond L wait in the queue, complete, and are not distorted;
  * a client that vanishes while the response head is pending frees its slot
    at once (not after head-timeout) and without a bad signal.

Usage: ds_gateway_selftest.py [dynamics|queue|gone|tls|all]
"""

import asyncio
import contextlib
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
GATEWAY = os.path.join(HERE, "..", "..", "ansible", "roles", "ds_gateway", "files", "ds_gateway.py")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class FakeUpstream:
    """A controllable upstream: 'hang' never answers, 'ok' answers fast.

    Tracks how many requests it is serving at once; that counter is what the
    concurrency assertion reads -- the gateway's own accounting is not a fact.
    """

    def __init__(self):
        self.mode = "ok"          # ok | hang
        self.delay = 0.05         # seconds before the response head
        self.concurrent = 0
        self.max_concurrent = 0
        self.served = 0
        self.lock = asyncio.Lock()

    async def handle(self, reader, writer):
        async with self.lock:
            self.concurrent += 1
            self.max_concurrent = max(self.max_concurrent, self.concurrent)
        try:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            except asyncio.IncompleteReadError:
                return
            hmap = {}
            for line in head.split(b"\r\n")[1:]:
                if b":" in line:
                    k, _, v = line.partition(b":")
                    hmap[k.strip().lower().decode()] = v.strip().decode()
            body = b""
            if "content-length" in hmap:
                body = await asyncio.wait_for(
                    reader.readexactly(int(hmap["content-length"])), timeout=5)
            if self.mode == "hang":
                # Hold the connection only while the gateway holds it: once
                # the gateway gives up (head-timeout, client gone) and closes
                # its side, this request no longer counts against the server.
                # Without this, leftover 30 s sleeps from the hang phase stay
                # in "concurrent" and poison the recovery assert (17 > 16,
                # 2026-12-21).
                tasks = [asyncio.ensure_future(reader.read()),
                         asyncio.ensure_future(asyncio.sleep(30))]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in tasks:
                    t.cancel()
                    with contextlib.suppress(BaseException):
                        t.exception()
                return
            await asyncio.sleep(self.delay)
            payload = b'{"echo":' + body + b"}"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(payload)
                + payload)
            await writer.drain()
            self.served += 1
        finally:
            async with self.lock:
                self.concurrent -= 1
            writer.close()


async def start_upstream(fake):
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


def make_cert(tmp):
    """A self-signed cert the gateway trusts via SSL_CERT_FILE (which
    ssl.create_default_context() reads). Exercises the TLS branch of
    connect_upstream -- the branch a plain-HTTP fake never touches, and where
    the module-level asyncio.start_tls bug hid until a live probe caught it
    (2026-12-21)."""
    key = os.path.join(tmp, "test.key")
    crt = os.path.join(tmp, "test.crt")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", key, "-out", crt, "-days", "2",
         "-subj", "/CN=127.0.0.1",
         "-addext", "subjectAltName=IP:127.0.0.1"],
        check=True, capture_output=True)
    return key, crt


async def scenario_tls(tmp):
    """The TLS branch: same proxying, but the upstream is TLS with a
    self-signed cert the gateway is told to trust."""
    fake = FakeUpstream()
    key, crt = make_cert(tmp)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(crt, key)
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0, ssl=ctx)
    up_port = server.sockets[0].getsockname()[1]
    port = free_port()
    state = os.path.join(tmp, "tls-state.json")
    proc = spawn_gateway(
        port, up_port, state,
        {"upstream_tls": True, "upstream_host": "127.0.0.1"},
        env_extra={"SSL_CERT_FILE": crt})
    try:
        await asyncio.sleep(0.5)
        results = await asyncio.gather(*[
            one_request(port, {"i": i}) for i in range(5)])
        assert fake.served == 5, "TLS upstream served %d of 5" % fake.served
        for i, (status, data) in enumerate(results):
            assert status == 200, "client %d got %d" % (i, status)
            assert json.loads(data)["echo"]["i"] == i, "body distorted"
        print("tls: OK (5/5 through a TLS upstream)")
    finally:
        proc.terminate()
        server.close()
        await server.wait_closed()


def spawn_gateway(port, upstream_port, state_file, extra, env_extra=None):
    cfg = {
        "listen_hosts": ["127.0.0.1"],
        "port": port,
        "upstream_host": "127.0.0.1",
        "upstream_port": upstream_port,
        "upstream_tls": False,
        "upstream_proxy": "",
        "limit_start": 16,
        "limit_min": 1,
        "limit_max": 16,
        "window_sec": 1,
        "ttfb_slow_ms": 200,
        "connect_timeout_sec": 2,
        "response_head_timeout_sec": 1.5,
        "stall_timeout_sec": 5,
        "client_head_timeout_sec": 5,
        "state_file": state_file,
        "history": 240,
    }
    cfg.update(extra)
    tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(cfg, tmp)
    tmp.close()
    env = dict(os.environ)
    env.update(env_extra or {})
    proc = subprocess.Popen(
        [sys.executable, GATEWAY, "--config", tmp.name],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    return proc


def read_state(state_file):
    try:
        with open(state_file) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


async def wait_for_state(state_file, pred, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = read_state(state_file)
        if st is not None and pred(st):
            return st
        await asyncio.sleep(0.2)
    return None


async def one_request(port, payload, timeout=30):
    """A client request through the gateway; returns the response body."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    body = json.dumps(payload).encode()
    writer.write(
        b"POST /v1/messages HTTP/1.1\r\nHost: x\r\n"
        b"Content-Type: application/json\r\n"
        + b"Content-Length: %d\r\n\r\n" % len(body) + body)
    await writer.drain()
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
    status = int(head.split(b" ", 2)[1])
    hmap = {}
    for line in head.split(b"\r\n")[1:]:
        if b":" in line:
            k, _, v = line.partition(b":")
            hmap[k.strip().lower().decode()] = v.strip().decode()
    data = b""
    if "content-length" in hmap:
        data = await asyncio.wait_for(
            reader.readexactly(int(hmap["content-length"])), timeout=timeout)
    writer.close()
    return status, data


async def scenario_queue(tmp):
    """30 clients, a 0.3 s upstream: all served, never more than 16 at once."""
    fake = FakeUpstream()
    fake.delay = 0.3
    server, up_port = await start_upstream(fake)
    port = free_port()
    state = os.path.join(tmp, "queue-state.json")
    proc = spawn_gateway(port, up_port, state, {})
    try:
        await asyncio.sleep(0.5)
        results = await asyncio.gather(*[
            one_request(port, {"i": i}) for i in range(30)])
        assert fake.max_concurrent <= 16, \
            "upstream saw %d concurrent, limit is 16" % fake.max_concurrent
        assert fake.max_concurrent >= 10, \
            "upstream saw only %d concurrent -- the gate should let 16 through" % fake.max_concurrent
        assert fake.served == 30, "served %d of 30" % fake.served
        for i, (status, data) in enumerate(results):
            assert status == 200, "client %d got %d" % (i, status)
            got = json.loads(data)["echo"]
            assert got["i"] == i, "client %d got a distorted body: %r" % (i, got)
        print("queue: OK (max concurrent %d, 30/30 served, bodies intact)"
              % fake.max_concurrent)
    finally:
        proc.terminate()
        server.close()
        await server.wait_closed()


async def scenario_dynamics(tmp):
    """Hanging upstream drives L to 1; recovery raises it back to 16."""
    fake = FakeUpstream()
    server, up_port = await start_upstream(fake)
    port = free_port()
    state = os.path.join(tmp, "dyn-state.json")
    proc = spawn_gateway(port, up_port, state, {})
    clients = []
    try:
        await asyncio.sleep(0.5)

        async def client_loop():
            # Keep a few requests flowing; hanging ones will time out at the
            # gateway's head timeout (1.5 s) with a 502 to us -- that is fine,
            # the bad signal is what drives the limit down.
            while time.monotonic() < deadline:
                try:
                    await one_request(port, {"p": 1}, timeout=10)
                except Exception:
                    pass
                await asyncio.sleep(0.1)

        # Phase 1: the server hangs -> L halves every window until 1.
        deadline = time.monotonic() + 25
        fake.mode = "hang"
        clients = [asyncio.create_task(client_loop()) for _ in range(3)]
        st = await wait_for_state(state, lambda s: s["limit"] == 1, 20)
        assert st is not None, "limit never reached 1 (last: %r)" % read_state(state)
        print("dynamics: hang -> limit 1 OK (bad=%d)" % st["total_bad"])

        # Phase 2: the server recovers -> L climbs back to 16. The climb is
        # one clean window per step: 15 windows plus the couple of windows
        # the still-in-flight hanging requests keep marking bad, so the
        # budget must survive a loaded machine.
        deadline = time.monotonic() + 90
        fake.mode = "ok"
        fake.delay = 0.05
        st = await wait_for_state(state, lambda s: s["limit"] == 16, 60)
        assert st is not None, "limit never reached 16 (last: %r)" % read_state(state)
        assert fake.max_concurrent <= 16, \
            "upstream saw %d concurrent while limit was climbing" % fake.max_concurrent
        print("dynamics: recovery -> limit 16 OK")
    finally:
        for c in clients:
            c.cancel()
        proc.terminate()
        server.close()
        await server.wait_closed()


async def scenario_client_gone(tmp):
    """A client that walks away while the head is pending: the slot must
    free at once (well before the 8 s head timeout) with no bad signal --
    a killed tab is not a server problem (2026-12-21)."""
    fake = FakeUpstream()
    fake.mode = "hang"
    server, up_port = await start_upstream(fake)
    port = free_port()
    state = os.path.join(tmp, "gone-state.json")
    proc = spawn_gateway(port, up_port, state, {"response_head_timeout_sec": 8})
    try:
        await asyncio.sleep(0.5)
        # One client sends its request, then vanishes (a tab's Ctrl-C).
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        body = b'{"gone":1}'
        writer.write(
            b"POST /v1/messages HTTP/1.1\r\nHost: x\r\n"
            b"Content-Length: %d\r\n\r\n" % len(body) + body)
        await writer.drain()
        # The gateway must pick the request up first (in_flight goes to 1);
        # otherwise "in_flight == 0" would pass before the test even starts.
        st = await wait_for_state(state, lambda s: s["in_flight"] == 1, 5)
        assert st is not None, "request never entered flight (last: %r)" % read_state(state)
        writer.close()
        # EOF delivered; the slot must come back long before the 8 s timeout.
        st = await wait_for_state(
            state,
            lambda s: s["in_flight"] == 0 and s["total_bad"] == 0, 5)
        assert st is not None, \
            "slot not freed (or bad counted) before the 8s head-timeout (last: %r)" % read_state(state)
        print("gone: OK (slot freed at once, no bad signal)")
    finally:
        proc.terminate()
        server.close()
        await server.wait_closed()


async def amain():
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    with tempfile.TemporaryDirectory(prefix="ds-gw-test-") as tmp:
        if which in ("queue", "all"):
            await scenario_queue(tmp)
        if which in ("gone", "all"):
            await scenario_client_gone(tmp)
        if which in ("tls", "all"):
            await scenario_tls(tmp)
        if which in ("dynamics", "all"):
            await scenario_dynamics(tmp)
    print("SELFTEST OK")


if __name__ == "__main__":
    asyncio.run(amain())
