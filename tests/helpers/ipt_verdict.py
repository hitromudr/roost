#!/usr/bin/env python3
"""Walk `iptables -S` output the way the kernel walks OUTPUT, for one packet.

Packet: owned by gid argv[2], leaving through a non-loopback interface to a
destination that no allow rule names. Prints ACCEPT, REJECT or OPEN (fell off
OUTPUT, policy ACCEPT). Enough of iptables for egress-firewall's rules only:
-o, -d, --gid-owner, -j; anything it does not know is a test failure, not a
guess.

usage: ipt_verdict.py <snapshot-file> <gid>   (snapshots split by '== ' lines,
one verdict printed per snapshot)
"""
import shlex
import sys


def parse(text):
    chains = {}
    for line in text.splitlines():
        if line.startswith("-N "):
            chains.setdefault(line.split()[1], [])
        elif line.startswith("-A "):
            tok = shlex.split(line)
            chains.setdefault(tok[1], []).append(tok[2:])
    return chains


def matches(rule, gid):
    i = 0
    while i < len(rule):
        t = rule[i]
        if t == "-o":
            if rule[i + 1] == "lo":
                return False
            i += 2
        elif t == "-d":
            return False  # loopback or an allowed destination: not our packet
        elif t == "--gid-owner":
            if rule[i + 1] != str(gid):
                return False
            i += 2
        elif t == "-m":
            i += 2
        elif t == "--comment":
            i += 2
        elif t == "-j":
            return True
        else:
            raise SystemExit(f"unknown token {t!r} in {rule}")
    return False


def walk(chains, chain, gid, depth=0):
    if depth > 8:
        raise SystemExit("loop")
    for rule in chains.get(chain, []):
        if not matches(rule, gid):
            continue
        target = rule[rule.index("-j") + 1]
        if target in ("ACCEPT", "REJECT", "DROP"):
            return "REJECT" if target == "DROP" else target
        res = walk(chains, target, gid, depth + 1)
        if res:
            return res
    return None


def main():
    text = open(sys.argv[1], encoding="utf-8").read()
    gid = sys.argv[2]
    for snap in text.split("== ")[1:]:
        head, _, body = snap.partition("\n")
        print(walk(parse(body), "OUTPUT", gid) or "OPEN", head)


main()
