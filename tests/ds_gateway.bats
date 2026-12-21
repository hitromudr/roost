#!/usr/bin/env bats
#
# ds_gateway: the concurrency-limiting proxy in front of the DeepSeek server
# (owner's word 2026-12-21: at most 16 tabs at once, fewer while the server
# is slow, down to one in the worst case). The scenarios are the owner's
# acceptance points: 30 clients never exceed the limit, a hanging server
# drives the limit to 1, a healthy one raises it back to 16, and queued
# requests are served undistorted.
#
# The self-test spins its own fake upstream and runs the real gateway script
# as a subprocess, so it needs no machine and no root.

@test "ds_gateway: 30 clients queue within the limit and get their bodies back" {
    run python3 "$BATS_TEST_DIRNAME/helpers/ds_gateway_selftest.py" queue
    [ "$status" -eq 0 ]
    echo "$output" | grep -q "queue: OK"
}

@test "ds_gateway: the TLS branch of the upstream connect proxies and verifies" {
    run python3 "$BATS_TEST_DIRNAME/helpers/ds_gateway_selftest.py" tls
    [ "$status" -eq 0 ]
    echo "$output" | grep -q "tls: OK"
}

@test "ds_gateway: a client gone mid-head frees its slot at once, no bad signal" {
    run python3 "$BATS_TEST_DIRNAME/helpers/ds_gateway_selftest.py" gone
    [ "$status" -eq 0 ]
    echo "$output" | grep -q "gone: OK"
}

@test "ds_gateway: a hanging server drives the limit to 1, recovery raises it to 16" {
    run python3 "$BATS_TEST_DIRNAME/helpers/ds_gateway_selftest.py" dynamics
    [ "$status" -eq 0 ]
    echo "$output" | grep -q "dynamics: hang -> limit 1 OK"
    echo "$output" | grep -q "dynamics: recovery -> limit 16 OK"
}

@test "ds_gateway: the config the role deploys parses and carries the owner's bounds" {
    run python3 - "$BATS_TEST_DIRNAME/../ansible/roles/ds_gateway/files/ds_gateway.py" <<'PY'
import sys
# Importing the script must not leave __pycache__ inside the role: the lint
# target walks files/ and a stray .pyc breaks it (2026-12-21).
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1].rsplit("/", 1)[0])
# Load the module without running main (the file is a script, not a package).
import importlib.util
spec = importlib.util.spec_from_file_location("ds_gateway", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
cfg = mod.DEFAULT_CONFIG
assert cfg["limit_max"] == 16, "the owner asked for 16, got %r" % cfg["limit_max"]
assert cfg["limit_min"] == 1, "the worst case is one tab, got %r" % cfg["limit_min"]
assert cfg["limit_start"] == 16
for key in ("window_sec", "ttfb_slow_ms", "connect_timeout_sec",
            "response_head_timeout_sec", "stall_timeout_sec", "state_file"):
    assert key in cfg, "missing config key %s" % key
print("config bounds OK")
PY
    [ "$status" -eq 0 ]
}
