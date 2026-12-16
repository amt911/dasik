#!/bin/bash
# Plan-speed refactor (branch perf/plan-speed), driven for real.
#
# WHY A GUEST AND NOT ONLY UNIT TESTS: the refactor changes HOW plan asks the
# machine (one `pacman -Qo` for many paths, one `systemctl is-enabled` for many
# units, codex's install marker before `codex plugin list`), and each of those
# leans on the real output of the real tool — pacman's resolved paths and its
# error stream, systemd's one-line-per-unit answer, `su - <user>` reaching a
# CLI. The suite mocks all three. Here the SAME machine state is planned by the
# code of `main` (git archive inside the guest) and by this tree, and the two
# answers must be identical: in both directions (drift added, blocks dropped),
# after an apply, after a sync, after a rollback. Each scenario also greps the
# answer for the change it must contain, so an identical-but-empty pair cannot
# pass.
#
# CONVENTION: every PS-<step>-RC=0 line is a PASS; rc() counts the failures so
# the final PS-DONE rc=N is the verdict. PS-*-CMDS and PS-*-TIME lines are
# measurements, not assertions. Ends with PS-DONE, then powers off.
set -x
cd /root/repo || { echo "PS-DONE rc=91"; poweroff -f; }

FAILS=0
rc() { local v=$?; [ "$v" -eq 0 ] || FAILS=$((FAILS + 1)); echo "$1-RC=$v"; }
has() { grep -qF -- "$2" "$1"; }

W=/root/work
rm -rf "$W" /root/old /root/new && mkdir -p "$W" /root/old /root/new
git -c safe.directory='*' --git-dir=/root/repo/.git archive main | tar -x -C /root/old
test -f /root/old/dasik/__main__.py; rc PS-OLD-TREE
test ! -f /root/old/dasik/lib/actions/pacman_owner.py; rc PS-OLD-IS-MAIN
# Both trees on the guest's own disk: importing from the 9p mount is slower,
# which would make the TIME lines compare the mounts instead of the code.
cp -r /root/repo/dasik /root/new/
test -f /root/new/dasik/lib/actions/pacman_owner.py; rc PS-NEW-TREE
cp config/vm-plan-speed.json "$W/cfg.json"

# xtrace off inside: its "+ PYTHONPATH=..." line would land in the captured
# output and differ between the two trees on every comparison.
OLD() { ( { set +x; } 2>/dev/null; cd "$W" && PYTHONPATH=/root/old python -m dasik "$@"); }
NEW() { ( { set +x; } 2>/dev/null; cd "$W" && PYTHONPATH=/root/new python -m dasik "$@"); }

# both <tag> <config>: plan with main and with this tree; identical or red.
both() {
    local tag=$1 cfg=$2
    OLD plan "$cfg" --target / --no-log > "$W/$tag-old.txt" 2>&1; echo "PS-$tag-OLD-PLAN=$?"
    NEW plan "$cfg" --target / --no-log > "$W/$tag-new.txt" 2>&1; echo "PS-$tag-NEW-PLAN=$?"
    cat "$W/$tag-new.txt"
    diff "$W/$tag-old.txt" "$W/$tag-new.txt"; rc "PS-$tag-EQUIV"
    # measurements: processes each side started, and wall time
    rm -f "$W/o.log" "$W/n.log"
    OLD plan "$cfg" --target / --log "$W/o.log" > /dev/null 2>&1
    NEW plan "$cfg" --target / --log "$W/n.log" > /dev/null 2>&1
    echo "PS-$tag-CMDS old=$(grep -c '^\$ ' "$W/o.log") new=$(grep -c '^\$ ' "$W/n.log")"
    local s e
    s=$(date +%s%N); OLD plan "$cfg" --target / --no-log > /dev/null 2>&1; e=$(date +%s%N)
    echo "PS-$tag-TIME old_ms=$(( (e - s) / 1000000 ))"
    s=$(date +%s%N); NEW plan "$cfg" --target / --no-log > /dev/null 2>&1; e=$(date +%s%N)
    echo "PS-$tag-TIME new_ms=$(( (e - s) / 1000000 ))"
}

echo "PS: BEGIN (target / = the live booted host)"
NEW check "$W/cfg.json" --no-log; rc PS-CHECK

echo "PS-A: the installed machine, full config"
both A "$W/cfg.json"

echo "PS-B: drift in every touched domain, both directions"
rm -f /etc/modprobe.d/dasik-speed.conf
echo "hand-edited" > /etc/issue
systemctl disable fstrim.timer getty@tty2.service
systemctl enable remote-fs.target
pacman -R --noconfirm htop
both B "$W/cfg.json"
has "$W/B-new.txt" "[files] create /etc/modprobe.d/dasik-speed.conf"; rc PS-B-FILE-CREATE
has "$W/B-new.txt" "[files] modify /etc/issue"; rc PS-B-FILE-MODIFY
has "$W/B-new.txt" "overrides the filesystem package"; rc PS-B-SHADOW-WARNING
has "$W/B-new.txt" "[systemd] enable fstrim.timer"; rc PS-B-ENABLE
has "$W/B-new.txt" "[systemd] enable getty@tty2.service"; rc PS-B-ENABLE-TEMPLATE
has "$W/B-new.txt" "[systemd] disable remote-fs.target  (explicitly disabled)"; rc PS-B-FORCED-OFF
has "$W/B-new.txt" "[packages] install htop"; rc PS-B-INSTALL

echo "PS-C: the blocks dropped — owned items go, a package's file stays"
python - "$W/cfg.json" "$W/dropped.json" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
cfg["files"] = [f for f in cfg["files"]
                if f["path"] not in ("/etc/modprobe.d/dasik-speed.conf", "/etc/issue")]
del cfg["systemd"]
json.dump(cfg, open(sys.argv[2], "w"), indent=2)
PY
both C "$W/dropped.json"
has "$W/C-new.txt" "owned by filesystem"; rc PS-C-PACKAGE-FILE-KEPT
has "$W/C-new.txt" "[systemd] disable systemd-timesyncd.service"; rc PS-C-DISABLE-OWNED
has "$W/C-new.txt" "[systemd] disable fstrim.timer"; rc PS-C-DISABLE-OWNED-2

echo "PS-D: plan -> apply -> plan, silent with both"
NEW apply "$W/cfg.json" --target / --yes --no-log > "$W/apply.txt" 2>&1; rc PS-D-APPLY
tail -15 "$W/apply.txt"
both D "$W/cfg.json"
has "$W/D-new.txt" "No changes"; rc PS-D-SILENT
test "$(cat /etc/issue)" != "hand-edited"; rc PS-D-ISSUE-RESTORED
systemctl is-enabled getty@tty2.service | grep -qx enabled; rc PS-D-TEMPLATE-ENABLED
! systemctl is-enabled remote-fs.target | grep -qx enabled; rc PS-D-FORCED-OFF

echo "PS-E: sync -> check -> plan, silent"
cp "$W/cfg.json" "$W/synced.json"
NEW sync "$W/synced.json" --target / --no-log > "$W/sync.txt" 2>&1; rc PS-E-SYNC
NEW check "$W/synced.json" --no-log; rc PS-E-CHECK
both E "$W/synced.json"
has "$W/E-new.txt" "No changes"; rc PS-E-SILENT

echo "PS-F: generations and rollback"
NEW generations --target / --no-log; rc PS-F-GENERATIONS
NEW rollback 1 --target / --yes --no-log > "$W/rollback.txt" 2>&1; rc PS-F-ROLLBACK
tail -5 "$W/rollback.txt"
both F "$W/cfg.json"

echo "PS-G: codex — the marker answers, the CLI only when it is missing"
# A shim, not codex: a remote-catalog install needs a signed-in account, which
# a guest cannot have. What this proves is the path dasik takes through the
# REAL `su - test` login and which listings it asks for, logged by the shim.
cat > /usr/local/bin/codex <<'SH'
#!/bin/sh
echo "$*" >> /tmp/codex-calls.log
case "$*" in
  "plugin marketplace list") echo "No plugin marketplaces in scope." ;;
  "plugin add "*)
    # what a real remote-catalog install leaves on disk: codex's marker
    p=${3%@*}; m=${3#*@}
    mkdir -p "$HOME/.codex/plugins/cache/$m/$p"
    echo '{"schema_version": 1}' > "$HOME/.codex/plugins/cache/$m/$p/.codex-remote-plugin-install.json" ;;
  "plugin remove "*) : ;;  # the worst case: a codex that leaves its marker behind
  "plugin list") printf 'Marketplace `openai-curated-remote`\nRemote catalog\n\nPLUGIN  STATUS  VERSION\nsuperpowers@openai-curated-remote   not installed       7.1.0\n' ;;
  *) echo "codex-cli 0.0.0-shim" ;;
esac
SH
chmod 755 /usr/local/bin/codex
: > /tmp/codex-calls.log && chmod 666 /tmp/codex-calls.log
MARK=/home/test/.codex/plugins/cache/openai-curated-remote/superpowers
mkdir -p "$MARK"
echo '{"schema_version": 1, "remote_plugin_id": "plugins~shim"}' > "$MARK/.codex-remote-plugin-install.json"
chown -R test:test /home/test/.codex
python - "$W/cfg.json" "$W/codex.json" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
cfg["ai_skills"] = {"entries": [{"name": "superpowers", "method": "codex-plugin",
                                 "marketplace": {"name": "openai-curated-remote"}}]}
json.dump(cfg, open(sys.argv[2], "w"), indent=2)
PY
NEW check "$W/codex.json" --no-log; rc PS-G-CHECK
NEW plan "$W/codex.json" --target / --no-log > "$W/G1.txt" 2>&1
cat "$W/G1.txt"; cat /tmp/codex-calls.log
! grep -qx "plugin list" /tmp/codex-calls.log; rc PS-G-MARKER-NO-CLI
! has "$W/G1.txt" "create test:codex:plugin:superpowers"; rc PS-G-MARKER-CONVERGED
: > /tmp/codex-calls.log
OLD plan "$W/codex.json" --target / --no-log > /dev/null 2>&1
echo "PS-G-OLD-PLUGIN-LIST-CALLS=$(grep -cx 'plugin list' /tmp/codex-calls.log)"
rm -rf "$MARK"
: > /tmp/codex-calls.log
NEW plan "$W/codex.json" --target / --no-log > "$W/G2.txt" 2>&1
cat "$W/G2.txt"; cat /tmp/codex-calls.log
test "$(grep -cx 'plugin list' /tmp/codex-calls.log)" -eq 1; rc PS-G-NO-MARKER-ONE-CLI
test "$(grep -cx 'plugin marketplace list' /tmp/codex-calls.log)" -le 1; rc PS-G-ONE-MARKETPLACE-LIST
has "$W/G2.txt" "create test:codex:plugin:superpowers@openai-curated-remote"; rc PS-G-NO-MARKER-PLANNED

echo "PS-H: apply installs, plan goes silent, dropping it removes the marker too"
NEW apply "$W/codex.json" --target / --yes --no-log > "$W/H1.txt" 2>&1; rc PS-H-APPLY-ADD
tail -8 "$W/H1.txt"
test -f "$MARK/.codex-remote-plugin-install.json"; rc PS-H-MARKER-WRITTEN
NEW plan "$W/codex.json" --target / --no-log > "$W/H2.txt" 2>&1
has "$W/H2.txt" "No changes"; rc PS-H-SILENT
: > /tmp/codex-calls.log
NEW apply "$W/cfg.json" --target / --yes --no-log > "$W/H3.txt" 2>&1; rc PS-H-APPLY-REMOVE
tail -8 "$W/H3.txt"; cat /tmp/codex-calls.log
grep -qx "plugin remove superpowers@openai-curated-remote" /tmp/codex-calls.log; rc PS-H-REMOVE-RAN
test ! -e "$MARK/.codex-remote-plugin-install.json"; rc PS-H-MARKER-GONE
test -d "$MARK"; rc PS-H-FOLDER-KEPT
NEW plan "$W/codex.json" --target / --no-log > "$W/H4.txt" 2>&1
has "$W/H4.txt" "create test:codex:plugin:superpowers@openai-curated-remote"; rc PS-H-REDECLARE-PLANNED
rm -f /usr/local/bin/codex

echo "PS-DONE rc=$FAILS"
poweroff -f
