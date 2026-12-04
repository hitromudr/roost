#!/usr/bin/env bats
#
# The firewall script can print the rules it would apply instead of applying
# them. That is what makes the policy testable without root, and it is also
# what `roost doctor` compares a live machine against.

setup() {
    SCRIPT="$BATS_TEST_DIRNAME/../ansible/roles/egress_sandbox/files/egress-firewall"
    export EGRESS_GROUP=agent-sandbox
    export EGRESS_GID=4242
    export EGRESS_PROFILE=pinned
    export EGRESS_ALLOW=""
}


# no_iptables_path builds a PATH with everything the script needs except the one
# thing under test. bash included: the script's shebang is `env bash`, and
# without it the run fails with 127 before reaching any check — which is a test
# measuring its own PATH rather than the script.
no_iptables_path() {
    mkdir -p "$BATS_TEST_TMPDIR/bin"
    local t src
    for t in bash cat grep sed awk; do
        src="$(command -v "$t" 2>/dev/null)" || continue
        ln -sf "$src" "$BATS_TEST_TMPDIR/bin/$t"
    done
}

rules() {
    run "$SCRIPT" rules
    [ "$status" -eq 0 ]
}

@test "pinned: loopback allowed, everything else rejected" {
    rules
    [[ "$output" == *"-o lo"*"--gid-owner 4242"*"ACCEPT"* ]]
    [[ "$output" == *"-d 127.0.0.0/8"*"--gid-owner 4242"*"ACCEPT"* ]]
    [[ "$output" == *"--gid-owner 4242"*"REJECT"* ]]
}

@test "pinned: the reject rule comes last" {
    rules
    local reject_line accept_line
    reject_line=$(echo "$output" | grep -n "REJECT" | head -1 | cut -d: -f1)
    accept_line=$(echo "$output" | grep -n "127.0.0.0/8" | head -1 | cut -d: -f1)
    # A reject placed before the accepts would cut off the local proxy too.
    [ "$reject_line" -gt "$accept_line" ]
}

@test "ipv6 is covered, not just ipv4" {
    rules
    [[ "$output" == *"ip6tables"* ]]
    [[ "$output" == *"::1/128"* ]]
    # An ipv4-only policy leaks: a dual-stack host would happily use v6.
    [[ "$output" == *"ip6tables"*"REJECT"* ]]
}

@test "proxied: listed destinations are allowed on top of loopback" {
    EGRESS_PROFILE=proxied EGRESS_ALLOW="10.0.0.0/8 192.0.2.7" rules
    [[ "$output" == *"-d 10.0.0.0/8"*"ACCEPT"* ]]
    [[ "$output" == *"-d 192.0.2.7"*"ACCEPT"* ]]
    [[ "$output" == *"REJECT"* ]]
}

@test "direct: no rules at all" {
    EGRESS_PROFILE=direct rules
    [ -z "$(echo "$output" | grep -v '^#' | grep -v '^[[:space:]]*$')" ]
}

@test "unknown profile is refused" {
    EGRESS_PROFILE=whatever run "$SCRIPT" rules
    [ "$status" -ne 0 ]
    [[ "$output" == *"whatever"* ]]
}

@test "missing gid is refused rather than guessed" {
    unset EGRESS_GID
    run "$SCRIPT" rules
    [ "$status" -ne 0 ]
}

@test "every rule carries the comment tag, so clear removes exactly ours" {
    rules
    while read -r line; do
        [[ -z "$line" || "$line" == \#* ]] && continue
        [[ "$line" == *"--comment"*"$EGRESS_GROUP"* ]]
    done <<< "$output"
}

# What happens on a host that has no iptables at all.
#
# Measured 2026-08-10 installing a stand into a clean Debian 13 container: the
# unit exited 127 with `egress-firewall: line 78: iptables: command not found`,
# and `roost install` reported "Unable to start service egress-firewall" — a
# sentence about systemd, on a machine whose sandbox was simply not installable
# yet. Such a host has nftables instead, and what bridges the two is a package.
@test "apply names the missing tool instead of failing on line 78" {
    # A PATH with the shell's own tools and no iptables. Not an empty PATH: the
    # script is bash and needs its own utilities to get as far as the check.
    no_iptables_path
    run env PATH="$BATS_TEST_TMPDIR/bin" "$SCRIPT" apply
    [ "$status" -ne 0 ]
    [[ "$output" == *"iptables"* ]]
    [[ "$output" == *"not installed"* ]]
}

@test "direct needs no iptables, and must not ask for one" {
    # The profile that installs nothing has no use for the tool, and a host
    # that chose it must not be refused a sandbox over a package it will never
    # call.
    no_iptables_path
    run env PATH="$BATS_TEST_TMPDIR/bin" EGRESS_PROFILE=direct "$SCRIPT" apply
    [ "$status" -eq 0 ]
}

@test "egress-firewall.service.j2 quotes EGRESS_ALLOW so systemd keeps multiple destinations" {
    local unit_tpl="$BATS_TEST_DIRNAME/../ansible/roles/egress_sandbox/templates/egress-firewall.service.j2"
    # systemd splits unquoted Environment= on whitespace and silently drops the
    # second entry when there is no '=' in it; the template must quote EGRESS_ALLOW.
    grep -q '^Environment="EGRESS_ALLOW={{ egress_sandbox_allow | join' "$unit_tpl"
}

# --- EGRESS_LAN: the home network on every restricted profile (2026-12-04) ---

@test "pinned: EGRESS_LAN opens the LAN, EGRESS_ALLOW still does not" {
    EGRESS_LAN="192.168.0.0/16 fd00::/8" EGRESS_ALLOW="130.49.143.223" rules
    [ "$(echo "$output" | grep -c -- '-j ACCEPT -m comment --comment agent-sandbox-lan$')" -eq 2 ]
    echo "$output" | grep -qx "iptables -d 192.168.0.0/16 -m owner --gid-owner 4242 -j ACCEPT -m comment --comment agent-sandbox-lan"
    echo "$output" | grep -qx "ip6tables -d fd00::/8 -m owner --gid-owner 4242 -j ACCEPT -m comment --comment agent-sandbox-lan"
    # The public address stays closed on pinned.
    ! echo "$output" | grep -q "130.49.143.223"
}

@test "proxied: EGRESS_LAN and EGRESS_ALLOW are both opened" {
    EGRESS_PROFILE=proxied EGRESS_LAN="192.168.0.0/16" EGRESS_ALLOW="130.49.143.223" rules
    echo "$output" | grep -qx "iptables -d 192.168.0.0/16 -m owner --gid-owner 4242 -j ACCEPT -m comment --comment agent-sandbox-lan"
    echo "$output" | grep -qx "iptables -d 130.49.143.223 -m owner --gid-owner 4242 -j ACCEPT -m comment --comment agent-sandbox-allow"
}

@test "EGRESS_LAN accepts come before the reject" {
    EGRESS_LAN="192.168.0.0/16" rules
    local lan_line reject_line
    lan_line=$(echo "$output" | grep -n -- "-d 192.168.0.0/16" | cut -d: -f1)
    reject_line=$(echo "$output" | grep -n "^iptables .*REJECT" | cut -d: -f1)
    [ "$lan_line" -lt "$reject_line" ]
}

@test "EGRESS_LAN accepts every private range" {
    local dest
    for dest in 10.0.0.0/8 10.1.2.3 172.16.0.0/12 172.31.255.0/24 192.168.0.0/16 192.168.1.222 169.254.0.0/16 fc00::/7 fd12:3456::/48 fe80::/10; do
        run env EGRESS_LAN="$dest" "$SCRIPT" rules
        [ "$status" -eq 0 ] || { echo "refused private $dest: $output"; return 1; }
    done
}

@test "EGRESS_LAN refuses anything that reaches outside the private ranges" {
    local dest
    for dest in 1.1.1.1 130.49.143.223 0.0.0.0/0 192.168.0.0/15 10.0.0.0/7 172.32.0.0/16 172.15.0.0/16 172.16.0.0/11 192.169.0.0/16 192.168.1.256 ::/0 2001:db8::/32 fc00::/6 fe80::/9 garbage; do
        run env EGRESS_LAN="$dest" "$SCRIPT" rules
        [ "$status" -ne 0 ] || { echo "accepted public $dest"; return 1; }
        [[ "$output" == *"EGRESS_LAN entry '$dest' is not a private range"* ]]
    done
}

@test "egress-firewall.service.j2 passes EGRESS_LAN quoted" {
    local unit_tpl="$BATS_TEST_DIRNAME/../ansible/roles/egress_sandbox/templates/egress-firewall.service.j2"
    grep -qx "Environment=\"EGRESS_LAN={{ egress_sandbox_lan | join(' ') }}\"" "$unit_tpl"
}
