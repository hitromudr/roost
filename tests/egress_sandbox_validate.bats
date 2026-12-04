#!/usr/bin/env bats
#
# The egress_sandbox role against the configuration that cut two stands off
# their LAN on 2026-12-04: group_vars carried egress_sandbox_allow
# (192.168.0.0/16 and ROY), a plain `ansible-playbook stand.yml` did not pass
# the profile, the role fell back to pinned, and pinned ignores the allow list.
# The unit was rewritten, the rules shrank to loopback, nothing said a word.
#
# No root and no machine: the checks live in tasks/validate.yml and the
# templates render to a temporary directory. Skipped where ansible is absent.

setup() {
    command -v ansible-playbook >/dev/null || skip "ansible is not installed"
    ROLES="$BATS_TEST_DIRNAME/../ansible/roles"
    printf 'localhost ansible_connection=local\n' > "$BATS_TEST_TMPDIR/inventory"
    cat > "$BATS_TEST_TMPDIR/validate.yml" <<'YML'
---
- hosts: localhost
  gather_facts: false
  tasks:
    - ansible.builtin.include_role:
        name: egress_sandbox
        tasks_from: validate
YML
    cat > "$BATS_TEST_TMPDIR/render.yml" <<YML
---
- hosts: localhost
  gather_facts: false
  vars:
    egress_sandbox_group_info: {gid: 4242}
  tasks:
    - ansible.builtin.include_role:
        name: egress_sandbox
        tasks_from: validate
        public: true
    - ansible.builtin.template:
        src: "$ROLES/egress_sandbox/templates/{{ item }}.j2"
        dest: "$BATS_TEST_TMPDIR/{{ item }}"
        mode: "0644"
      loop: [agent-run.env, egress-firewall.service]
YML
}

play() {
    run env ANSIBLE_ROLES_PATH="$ROLES" ANSIBLE_NOCOLOR=1 ansible-playbook \
        -i "$BATS_TEST_TMPDIR/inventory" "$@" 2>&1
}

@test "an allow list on the pinned profile is refused before anything is written" {
    play "$BATS_TEST_TMPDIR/validate.yml" \
        -e egress_sandbox_profile=pinned \
        -e '{"egress_sandbox_allow": ["192.168.0.0/16", "130.49.143.223"]}'
    [ "$status" -ne 0 ]
    [[ "$output" == *"egress_sandbox_allow (192.168.0.0/16 130.49.143.223) is only honoured on the proxied profile"* ]]
}

@test "the profile left at its default with an allow list is refused too" {
    # Exactly the 2026-12-04 run: nobody said pinned, the default did.
    play "$BATS_TEST_TMPDIR/validate.yml" -e '{"egress_sandbox_allow": ["192.168.0.0/16"]}'
    [ "$status" -ne 0 ]
    [[ "$output" == *"and the profile is 'pinned'"* ]]
}

@test "an allow list on proxied passes" {
    play "$BATS_TEST_TMPDIR/validate.yml" \
        -e egress_sandbox_profile=proxied -e '{"egress_sandbox_allow": ["130.49.143.223"]}'
    [ "$status" -eq 0 ]
}

@test "the LAN on pinned passes and reaches both the unit and the launcher" {
    play "$BATS_TEST_TMPDIR/render.yml" \
        -e egress_sandbox_profile=pinned -e '{"egress_sandbox_lan": ["192.168.0.0/16"]}'
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    grep -qx 'Environment=EGRESS_PROFILE=pinned' "$BATS_TEST_TMPDIR/egress-firewall.service"
    grep -qx 'Environment="EGRESS_LAN=192.168.0.0/16"' "$BATS_TEST_TMPDIR/egress-firewall.service"
    grep -qx 'AGENT_DIRECT=192.168.0.0/16' "$BATS_TEST_TMPDIR/agent-run.env"
}

@test "on proxied the launcher keeps both the LAN and the allow list off the proxy" {
    play "$BATS_TEST_TMPDIR/render.yml" -e egress_sandbox_profile=proxied \
        -e '{"egress_sandbox_lan": ["192.168.0.0/16"], "egress_sandbox_allow": ["130.49.143.223"]}'
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    grep -qx 'AGENT_DIRECT=192.168.0.0/16 130.49.143.223' "$BATS_TEST_TMPDIR/agent-run.env"
    grep -qx 'Environment="EGRESS_ALLOW=130.49.143.223"' "$BATS_TEST_TMPDIR/egress-firewall.service"
}

@test "the rendered unit, fed to the firewall script, opens the LAN on pinned" {
    # The whole path: role variables -> unit -> rules. A unit that rendered but
    # did not reach the script would be this defect again.
    play "$BATS_TEST_TMPDIR/render.yml" \
        -e egress_sandbox_profile=pinned -e '{"egress_sandbox_lan": ["192.168.0.0/16"]}'
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    local -a envs=()
    local line
    while IFS= read -r line; do
        line="${line#Environment=}"
        line="${line#\"}"
        envs+=("${line%\"}")
    done < <(grep '^Environment=' "$BATS_TEST_TMPDIR/egress-firewall.service")
    run env -i PATH="$PATH" "${envs[@]}" "$ROLES/egress_sandbox/files/egress-firewall" rules
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    echo "$output" | grep -qx "iptables -d 192.168.0.0/16 -m owner --gid-owner 4242 -j ACCEPT -m comment --comment agent-sandbox-lan"
}
