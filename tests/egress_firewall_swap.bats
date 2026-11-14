#!/usr/bin/env bats
#
# apply swaps the policy without a gap (14.11.2026). Until then a restart was
# `clear` then `apply`, and on 12.11 the sandbox had about a second of plain v4
# egress in between. Real iptables in a throwaway user+net namespace: every
# change the script makes is followed by a snapshot, and every snapshot after
# the first install must still reject the group's outbound packet.

setup() {
    SCRIPT="$BATS_TEST_DIRNAME/../ansible/roles/egress_sandbox/files/egress-firewall"
    VERDICT="$BATS_TEST_DIRNAME/helpers/ipt_verdict.py"
    unshare -rn iptables -S >/dev/null 2>&1 || skip "no iptables in a user namespace here"
    WRAP="$BATS_TEST_TMPDIR/wrap"
    mkdir -p "$WRAP"
    local b real
    for b in iptables ip6tables; do
        real=$(command -v "$b")
        cat >"$WRAP/$b" <<SH
#!/bin/bash
"$real" "\$@"; rc=\$?
case "\$1" in -S|-C|-L) ;; *) { echo "== $b \$*"; "$real" -S; } >>"$BATS_TEST_TMPDIR/log.$b" ;; esac
exit \$rc
SH
        chmod +x "$WRAP/$b"
    done
    # gid 0 inside the namespace: the only gid the namespace maps.
    export EGRESS_GROUP=agent-sandbox EGRESS_GID=0 EGRESS_PROFILE=pinned EGRESS_ALLOW=""
}

# ns <commands>: run in one namespace, our wrappers first on PATH.
ns() {
    run unshare -rn env PATH="$WRAP:$PATH" SCRIPT="$SCRIPT" OLD="${OLD:-}" bash -c "set -e; $1"
}

# absent <regex> <text>: a plain `! grep` inside a bats test never fails it.
absent() {
    ! grep -q -- "$1" <<<"$2"
}

verdicts() {
    python3 "$VERDICT" "$BATS_TEST_TMPDIR/log.$1" 0
}

@test "a second apply never leaves the group's egress open" {
    ns '"$SCRIPT" apply; : >"'"$BATS_TEST_TMPDIR"'/log.iptables"; : >"'"$BATS_TEST_TMPDIR"'/log.ip6tables"; "$SCRIPT" apply; iptables -S; ip6tables -S'
    [ "$status" -eq 0 ]
    for b in iptables ip6tables; do
        run verdicts "$b"
        [ "$status" -eq 0 ]
        [ -n "$output" ]
        absent '^OPEN\|^ACCEPT' \"$output\"
    done
}

@test "after apply: one jump in OUTPUT, the rules in their chain" {
    ns '"$SCRIPT" apply; "$SCRIPT" apply; iptables -S'
    [ "$status" -eq 0 ]
    [ "$(grep -c '^-A OUTPUT' <<<"$output")" -eq 1 ]
    grep -q '^-A OUTPUT -m owner --gid-owner 0 .*-j egress-agent-sandbox$' <<<"$output"
    grep -q '^-A egress-agent-sandbox .*-j REJECT' <<<"$output"
    absent 'egress-agent-sandbox-n' \"$output\"
}

@test "the legacy layout (rules in OUTPUT) is replaced without a gap" {
    OLD="$BATS_TEST_TMPDIR/egress-firewall.old"
    git -C "$BATS_TEST_DIRNAME/.." show 0923d08:ansible/roles/egress_sandbox/files/egress-firewall >"$OLD"
    chmod +x "$OLD"
    ns '"$OLD" apply; : >"'"$BATS_TEST_TMPDIR"'/log.iptables"; "$SCRIPT" apply; iptables -S'
    [ "$status" -eq 0 ]
    [ "$(grep -c '^-A OUTPUT' <<<"$output")" -eq 1 ]
    run verdicts iptables
    [ -n "$output" ]
    absent '^OPEN\|^ACCEPT' \"$output\"
}

@test "a narrower profile drops the allow rules of the wider one" {
    ns 'EGRESS_PROFILE=proxied EGRESS_ALLOW="192.168.0.0/16" "$SCRIPT" apply; "$SCRIPT" apply; iptables -S'
    [ "$status" -eq 0 ]
    absent '192.168.0.0/16' \"$output\"
}

@test "clear removes the jump and both chains" {
    ns '"$SCRIPT" apply; "$SCRIPT" clear; iptables -S; ip6tables -S'
    [ "$status" -eq 0 ]
    absent 'agent-sandbox' \"$output\"
}

@test "clear works with the gid unknown, as teardown calls it" {
    ns '"$SCRIPT" apply; EGRESS_GID=4242 "$SCRIPT" clear; iptables -S'
    [ "$status" -eq 0 ]
    absent 'agent-sandbox' \"$output\"
}

@test "show lists the chain's rules" {
    ns '"$SCRIPT" apply; "$SCRIPT" show'
    [ "$status" -eq 0 ]
    grep -q -- '-j REJECT' <<<"$output"
    grep -q -- 'agent-sandbox-jump' <<<"$output"
}

@test "the instrument sees the gap of the old restart (clear, then apply)" {
    OLD="$BATS_TEST_TMPDIR/egress-firewall.old"
    git -C "$BATS_TEST_DIRNAME/.." show 0923d08:ansible/roles/egress_sandbox/files/egress-firewall >"$OLD"
    chmod +x "$OLD"
    ns '"$OLD" apply; : >"'"$BATS_TEST_TMPDIR"'/log.iptables"; "$OLD" clear; "$OLD" apply'
    [ "$status" -eq 0 ]
    run verdicts iptables
    grep -q '^OPEN' <<<"$output"
}

@test "stopping the unit does not open the sandbox" {
    # Restart is stop + start: an ExecStop that clears is the gap itself.
    # Opening is `egress-firewall clear`, explicit (teardown does it).
    unit="$BATS_TEST_DIRNAME/../ansible/roles/egress_sandbox/templates/egress-firewall.service.j2"
    absent '^ExecStop' "$(cat "$unit")"
}
