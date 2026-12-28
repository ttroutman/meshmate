#!/bin/bash
# Restore one installed G3 command release after reboot. Explicit arming stays separate.
set -euo pipefail
umask 022
[[ "$EUID" == 0 && "$#" == 0 ]] || { echo 'Run the installed resume script as root without arguments.' >&2; exit 1; }
script=$(readlink -f "$0")
release=$(cd "$(dirname "$script")/../.." && pwd -P)
[[ "$release" =~ ^/opt/mesh-edge/commands-[[:alnum:]]+$ ]] || { echo 'Expected a previously installed command release.' >&2; exit 1; }
cd "$release"
cfg=/etc/mesh-edge
site=/opt/g3-openhop/venv/lib/python3.13/site-packages
py=/opt/g3-openhop/venv/bin/python
units=/run/systemd/system
rfunit=$units/openhop-repeater.service.d/80-edge-help.conf
edgeunit=$units/mesh-edge.service.d/90-edge-commands.conf
archive=$units/mesh-edge-archive.service
exec 9>/run/mesh-edge-command-resume.lock
flock -n 9 || { echo 'Another resume is running.' >&2; exit 1; }
for unit in "$rfunit" "$edgeunit" "$archive"; do
    [[ ! -e "$unit" && ! -L "$unit" ]] || { echo "Runtime unit already exists: $unit" >&2; exit 1; }
done
systemctl is-active --quiet openhop-repeater.service
if systemctl is-active --quiet mesh-edge.service || systemctl cat mesh-edge-archive.service >/dev/null 2>&1; then
    echo 'An edge worker or archive unit already exists. Check pilot status before resuming.' >&2
    exit 1
fi
test -f deploy/mesh-edge-archive.service
test -s "$cfg/openhop-token"
# Authenticate the same identity pair and channel set that the operator previously commissioned.
PYTHONPATH="$release" python3 deploy/live/check_command_policy.py "$cfg"

work=$(mktemp -d /run/mesh-edge-command.XXXXXXXX)
restart_begun=false
units_added=false
cleanup() {
    rc=$?
    trap - EXIT INT TERM
    if (( rc != 0 )); then
        set +e
        if "$units_added"; then
            systemctl stop mesh-edge.service mesh-edge-archive.service
            rm -f "$edgeunit" "$archive" "$rfunit"
            systemctl daemon-reload
            if "$restart_begun"; then systemctl restart openhop-repeater.service; fi
        fi
        rm -rf "$work"
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

"$py" deploy/live/prepare_overlay.py "$site/repeater" "$work/overlay"
# Not test_first_hop.py: it measures pauses, and one failure in a busy boot would leave the bot off.
for suite in deploy/live/test_directed_reply.py deploy/live/test_forward_latency.py deploy/live/test_pilot_auth.py deploy/openhop/test_pilot_rx.py deploy/live/test_command_roundtrip.py; do
    PYTHONPATH="$work/overlay:$release" "$py" "$suite" -q
done

cat > "$work/repeater.conf" <<EOF
[Service]
BindReadOnlyPaths=$work/overlay/repeater:$site/repeater
BindReadOnlyPaths=$work/overlay/sx1262_wrapper.py:$site/openhop_core/hardware/sx1262_wrapper.py
LoadCredential=edge-policy:$cfg/command-policy.json
EOF
cat > "$work/commands.conf" <<EOF
[Unit]
Description=MeshMate MeshCore DM service
[Service]
WorkingDirectory=$release
ExecStart=
ExecStart=/usr/bin/python3 -m mesh_edge serve --config $cfg/commands.json --database /var/lib/mesh-edge/edge.sqlite --socket /run/mesh-edge/admin.sock
Environment=MESH_EDGE_STATS_TOKEN_FILE=%d/edge-token
EOF
sed "s|^WorkingDirectory=.*|WorkingDirectory=$release|" deploy/mesh-edge-archive.service > "$work/archive.service"
shadow_check=()
if [[ -f "$release/linktest-shadow.json" ]]; then
    python3 deploy/live/linktest_units.py "$release" "$release" "$work/commands.conf" "$work/archive.service"
    shadow_check=(--linktest-shadow)
fi
install -d -m 755 "$(dirname "$rfunit")" "$(dirname "$edgeunit")"
units_added=true
install -m 644 "$work/repeater.conf" "$rfunit"
install -m 644 "$work/commands.conf" "$edgeunit"
install -m 644 "$work/archive.service" "$archive"
systemctl daemon-reload
systemctl start mesh-edge-archive.service
restart_begun=true
systemctl restart openhop-repeater.service
systemctl start mesh-edge.service
for ((i=0;i<40;i++)); do
    status=$(runuser -u radxa -- python3 -m mesh_edge pilot status 2>/dev/null || true)
    if python3 deploy/live/check_runtime.py --disarmed "${shadow_check[@]}" --policy "$cfg/commands.json" <<<"$status"; then
        systemctl is-active --quiet mesh-edge-archive.service
        echo "$status"
        echo 'Edge service restored in its selected operating mode, disarmed.'
        exit 0
    fi
    sleep 1
done
echo 'Pilot did not reconnect disarmed. Restoring previous repeater service.' >&2
exit 1
