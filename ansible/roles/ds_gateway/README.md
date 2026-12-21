# ds_gateway

The concurrency-limiting proxy in front of the DeepSeek server
(`llm.exan.tech`). Owner's word 2026-12-21: at most 16 tabs may talk to the
server at once; the slower it answers, the fewer may write to it — down to
one in the worst case; requests beyond the limit wait in a queue, nobody is
refused or cut off.

## What it is

One `python3` script (`files/ds_gateway.py`, stdlib only — it sits on the
critical path of every DeepSeek tab and must not die with a broken venv), a
JSON config the role templates into `/etc/roost/ds-gateway.json`, and a
systemd unit running as the unprivileged user. It holds no credentials:
`Authorization` passes through untouched, so the exit path and the account
are exactly what the tabs had.

How the limit moves:

* any bad signal in a window (connect error, reset mid-stream, 5xx/429, no
  response head for `response_head_timeout_sec`, first byte slower than
  `ttfb_slow_ms` at p95, a stalled stream) halves the limit;
* a clean window raises it by one;
* bounds are `limit_min`..`limit_max` (1..16), the start is 16.

Every number is a config key; nothing is a constant in the code.

## Where it runs

On one stand — `ds_gateway_enabled` in `group_vars/stand.yml` (s8). The
other stands only point their `claude-ds` profile at the gateway's LAN
address (`ANTHROPIC_BASE_URL: http://192.168.1.226:11150`), so the limit is
global across s8 and a6. `192.168/16` is open in the sandbox egress policy,
which is what makes one address serve every stand.

The upstream egress goes through the same exit pool the tabs used
(`ds_gateway_upstream_proxy`, the `PROXY_URL` from the claude-ds profile), so
the server keeps seeing the same exit.

## State

`/run/ds-gateway/state.json` (rewritten every second): the current limit,
in-flight and waiting counts, first-byte p50/p95, queue wait p95, bad-signal
counters, and a ready one-line summary in `line` for status tools.

## Deploy

```
ansible-playbook -i ansible/inventory ansible/playbooks/ds_gateway.yml --check
ansible-playbook -i ansible/inventory ansible/playbooks/ds_gateway.yml
```

The role is also part of `stand.yml` behind `ds_gateway_enabled`, and
`teardown.yml` takes the unit, the script, and the config back out.

## Tests

`tests/ds_gateway.bats` — the owner's acceptance points against local fake
upstreams: 30 clients never exceed the limit and get their bodies back
undistorted; a hanging server drives the limit to 1; a healthy one raises it
back to 16.
