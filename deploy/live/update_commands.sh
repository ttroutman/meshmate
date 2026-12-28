#!/bin/bash
# Update an already running full command release. Keep the same station, peer and RF ledger.
set -euo pipefail
umask 022
base=/opt/mesh-edge
cfg=/etc/mesh-edge
units=/run/systemd/system
site=/opt/g3-openhop/venv/lib/python3.13/site-packages
py=/opt/g3-openhop/venv/bin/python
rfunit=$units/openhop-repeater.service.d/80-edge-help.conf
edgeunit=$units/mesh-edge.service.d/90-edge-commands.conf
archive=$units/mesh-edge-archive.service
link=$base/resume-commands
shadow=inherit
if [[ "${1:-}" == --linktest-shadow ]]; then
    [[ "$#" == 2 && ( "$2" == on || "$2" == off ) ]] || { echo 'Expected --linktest-shadow on|off.' >&2; exit 1; }
    shadow=$2
    shift 2
fi
# Allow the audience and its optional WYWO service to be installed in one restart.
visitor_wywo=
if [[ "${1:-}" == --visitor-wywo ]]; then
    [[ "${2:-}" == on || "${2:-}" == off ]] || { echo 'Expected --visitor-wywo on|off.' >&2; exit 1; }
    visitor_wywo=$2
    shift 2
    [[ "$#" == 0 || "$1" == --visitors ]] || { echo 'Use --visitor-wywo alone or with --visitors.' >&2; exit 1; }
fi
# --visitors: who is answered besides the approved handset (LIVE_HELP.md). The stage alone,
# or "named" with one to four full keys, or "open" with the review file the operator wrote.
visitor_args=false
if [[ "${1:-}" == --visitors ]]; then
    case "${2:-}" in
        off|count|shadow) [[ "$#" == 2 ]] && visitor_args=true ;;
        named) [[ "$#" -ge 3 && "$#" -le 6 ]] && visitor_args=true ;;
        open) [[ "$#" == 3 && -f "$3" && ! -L "$3" ]] && visitor_args=true ;;
    esac
fi
[[ "$EUID" == 0 && ( "$#" == 0 || "$visitor_args" == true || ( "${1:-}" == --reviewed-mentions && "$#" -ge 3 ) || ( ( "${1:-}" == --trial-channel || "${1:-}" == --manual-discovery || "${1:-}" == --enable-reviewed-service || "${1:-}" == --linktest-live ) && "$#" == 2 ) ) ]] || {
    echo "Run as root from staged source. Optional: --linktest-live dm|#bot|off, --linktest-shadow on|off, --trial-channel '#testing'|off, --manual-discovery on|off, --enable-reviewed-service FILE, --reviewed-mentions FILE CHANNEL..., or --visitors off|count|shadow, --visitors named KEY..., --visitors open FILE. Use --visitor-wywo on|off alone or before --visitors." >&2; exit 1;
}
if [[ -n "$visitor_wywo" ]]; then set -- --visitor-wywo "$visitor_wywo" "$@"; fi
exec 9>/run/mesh-edge-command-resume.lock
flock -n 9 || { echo 'Another pilot deployment is running.' >&2; exit 1; }
old=$(systemctl show mesh-edge.service --property=WorkingDirectory --value)
[[ "$old" =~ ^/opt/mesh-edge/commands-[[:alnum:]]+$ && "$old" == "$(realpath -e "$old")" ]]
[[ -L "$link" && "$(readlink -f "$link")" == "$old/deploy/live/resume_commands.sh" ]]
for unit in openhop-repeater mesh-edge-archive mesh-edge; do systemctl is-active --quiet "$unit.service"; done
for path in "$rfunit" "$edgeunit" "$archive" "$cfg/command-policy.json" "$cfg/commands.json"; do
    [[ -s "$path" && ! -L "$path" ]]
done
for path in "$edgeunit" "$archive"; do grep -Fxq "WorkingDirectory=$old" "$path"; done
grep -Fxq "LoadCredential=edge-policy:$cfg/command-policy.json" "$rfunit"
(cd "$old" && runuser -u radxa -- python3 -m mesh_edge pilot status) |
    python3 deploy/live/check_runtime.py

# Own only the candidate allocated by this run. The active and older rollback releases stay intact.
release=
activation_started=false
cleanup() {
    rc=$?
    trap - EXIT HUP INT TERM
    if ((rc != 0)); then
        if "$activation_started"; then
            echo "Activation failed. Restoring $old disarmed." >&2
            "$prev/rollback.sh" --during-upgrade || { echo "Recovery needs operator attention: $prev/rollback.sh" >&2; exit 1; }
        elif [[ "$release" == "$base"/commands-???????? && "$release" != "$old" && -d "$release" && ! -L "$release" ]]; then
            rm -rf -- "$release"
        fi
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
release=$(mktemp -d "$base/commands-XXXXXXXX")
chmod 755 "$release"
install -d "$release/deploy"
cp -R mesh_edge gui fixtures tests tools "$release/"
install -m 644 pyproject.toml "$release/"
cp -R deploy/live deploy/openhop "$release/deploy/"
install -m 644 meshdiag_prompt.py "$release/"
install -m 644 deploy/linktest.json "$release/deploy/"
shadow_check=()
if [[ "${1:-}" == --linktest-live && "${2:-}" != off ]]; then shadow=on; fi
if [[ "$shadow" != off && ( "$shadow" == on || -f "$old/linktest-shadow.json" ) ]]; then
    source_config="$release/deploy/linktest.json"
    if [[ -f "$old/linktest-shadow.json" ]]; then source_config="$old/linktest-shadow.json"; fi
    install -m 644 "$source_config" "$release/linktest-shadow.json"
    shadow_check=(--linktest-shadow)
fi
install -m 644 deploy/mesh-edge-command-boot.service deploy/mesh-edge-archive.service deploy/mesh-edge.service deploy/passive.json deploy/pilot-preparation.json "$release/deploy/"
cp ./*.md "$release/"
prev=$release/previous
stage=$prev/staged
install -d -m 700 "$prev" "$stage"
cp -p "$rfunit" "$prev/repeater.conf"
cp -p "$edgeunit" "$prev/worker.conf"
cp -p "$archive" "$prev/archive.service"
cp -p "$cfg/commands.json" "$cfg/command-policy.json" "$prev/"
(umask 077; PYTHONPATH="$release" python3 "$release/deploy/live/check_command_policy.py" "$cfg" --stage "$stage" "$@")
"$py" "$release/deploy/live/prepare_overlay.py" "$site/repeater" "$release/overlay"
for suite in deploy/live/test_directed_reply.py deploy/live/test_first_hop.py deploy/live/test_forward_latency.py deploy/live/test_pilot_auth.py deploy/openhop/test_pilot_rx.py deploy/live/test_command_roundtrip.py; do
    PYTHONPATH="$release/overlay:$release" "$py" "$release/$suite" -q
done
# Keep existing unit settings, updating only the two known mount sources and working directories.
python3 - "$rfunit" "$site" "$stage/repeater.conf" "$release" "$#" "$stage/command-policy.json" <<'PY'
from pathlib import Path
import json
import os
import subprocess
import sys
unit, site, output, release, policy_changes, policy = sys.argv[1:]
lines = Path(unit).read_text().splitlines(keepends=True)
updated = lines.copy()
needs_restart = int(policy_changes) != 0
for name, destination in (("repeater", "repeater"), ("sx1262_wrapper.py", "openhop_core/hardware/sx1262_wrapper.py")):
    ending = ":" + site + "/" + destination
    matches = [i for i, line in enumerate(lines) if line.startswith("BindReadOnlyPaths=/") and line.rstrip().endswith(ending)]
    if len(matches) != 1:
        raise SystemExit("Unexpected openHop overlay mount configuration.")
    previous = lines[matches[0]].rstrip().removeprefix("BindReadOnlyPaths=")[:-len(ending)]
    candidate = f"{release}/overlay/{name}"
    diff = subprocess.run(["diff", "-qr", "-x", "__pycache__", "-x", "*.pyc", previous, candidate],
                          stdout=subprocess.PIPE, text=True, env=os.environ | {"LC_ALL": "C"})
    rc = diff.returncode
    if rc not in (0, 1):
        raise SystemExit("Could not verify the active openHop overlay.")
    # A disabled discovery endpoint cannot run on the current station. Turning
    # it on always reloads the native code and its matching scoped credential.
    dormant_only = (name == "repeater" and not int(policy_changes)
                    and json.loads(Path(policy).read_text()).get("allow_manual_advert", False) is False
                    and diff.stdout.strip() ==
                    f"Files {previous}/web/manual_advert.py and {candidate}/web/manual_advert.py differ")
    needs_restart |= rc == 1 and not dormant_only
    updated[matches[0]] = f"BindReadOnlyPaths={candidate}{ending}\n"
Path(output).write_text("".join(updated if needs_restart else lines))
PY
restart_rf=false
cmp -s "$stage/repeater.conf" "$prev/repeater.conf" || restart_rf=true
sed "s|^WorkingDirectory=$old$|WorkingDirectory=$release|" "$edgeunit" > "$stage/worker.conf"
sed "s|^WorkingDirectory=$old$|WorkingDirectory=$release|" "$archive" > "$stage/archive.service"
python3 "$release/deploy/live/linktest_units.py" "$release" "$old" "$stage/worker.conf" "$stage/archive.service"
# Store exact old configuration and units privately. Never roll back SQLite or rate limits.
cat > "$prev/rollback.sh" <<EOF
#!/bin/bash
set -euo pipefail
if [[ "\${1:-}" != --during-upgrade ]]; then
    exec 9>/run/mesh-edge-command-resume.lock
    flock -n 9
    [[ "\$(systemctl show mesh-edge.service --property=WorkingDirectory --value)" == '$release' ]]
    cmp -s '$rfunit' '$stage/repeater.conf'
fi
systemctl stop mesh-edge.service mesh-edge-archive.service
cp -p '$prev/command-policy.json' '$cfg/command-policy.json'
cp -p '$prev/commands.json' '$cfg/commands.json'
install -m 644 '$prev/repeater.conf' '$rfunit'
install -m 644 '$prev/worker.conf' '$edgeunit'
install -m 644 '$prev/archive.service' '$archive'
ln -sfnT '$old/deploy/live/resume_commands.sh' '$link'
systemctl daemon-reload
if $restart_rf; then systemctl restart openhop-repeater.service; fi
systemctl start mesh-edge-archive.service mesh-edge.service
EOF
chmod 700 "$prev/rollback.sh"
activation_started=true
systemctl stop mesh-edge.service mesh-edge-archive.service
if (( $# )); then
    install -m 600 "$stage/command-policy.json" "$cfg/command-policy.json"
    install -o root -g radxa -m 640 "$stage/commands.json" "$cfg/commands.json"
fi
install -m 644 "$stage/repeater.conf" "$rfunit"
install -m 644 "$stage/worker.conf" "$edgeunit"
install -m 644 "$stage/archive.service" "$archive"
systemctl daemon-reload
if "$restart_rf"; then
    systemctl restart openhop-repeater.service
else
    echo 'Active native capabilities and station policy verified unchanged. Keeping the running repeater.'
fi
systemctl start mesh-edge-archive.service mesh-edge.service
for ((i=0;i<40;i++)); do
    summary=$(cd "$release" && runuser -u radxa -- python3 -m mesh_edge pilot status 2>/dev/null || true)
    if python3 "$release/deploy/live/check_runtime.py" --disarmed "${shadow_check[@]}" --policy "$cfg/commands.json" <<<"$summary"; then
        for unit in openhop-repeater mesh-edge-archive mesh-edge; do systemctl is-active --quiet "$unit.service"; done
        ln -sfnT "$release/deploy/live/resume_commands.sh" "$link"
        echo "$summary"
        echo "Updated command release $release is ready and disarmed. Rollback: $prev/rollback.sh"
        exit 0
    fi
    sleep 1
done
echo 'The updated pilot did not reconnect disarmed.' >&2
exit 1
