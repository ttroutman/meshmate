#!/bin/bash
# One boot recovery for an explicitly commissioned link-test service.
# Source this file to exercise the state transitions with synthetic units.
set -euo pipefail

restore_arm() {
    runuser -u radxa -- /usr/bin/python3 -B - <<'PY'
import sys
from mesh_edge.pilot import control

socket = "/run/mesh-edge/admin.sock"
try:
    state = control(socket, "pilot_status")
except (OSError, ValueError):
    sys.exit(75)  # worker is starting
if state.get("mode") in {"OFF", "PASSIVE", "SHADOW"}:
    print("Selected edge mode is receive-only or off.")
    sys.exit(0)
# Earlier workers only supported boot approval for the public feed.
stage = state.get("linktest_stage", "#bot")
if (state.get("mode") not in {"PILOT", "ENABLED"}
        or stage not in ("dm", "#bot")
        or state.get("connected") is not True or state.get("stream_error")
        or state.get("linktest_live_negotiated") is not True
        or state.get("linktest_channel_negotiated") is not (stage == "#bot")):
    sys.exit(75)
# The worker validates the durable operator decision and current binding.
# This recovery operation cannot override a kill or produce a mesh reply.
decision = control(socket, "restore_boot_arm")
if not isinstance(decision, dict) or type(decision.get("armed")) is not bool:
    sys.exit("Worker did not confirm its boot decision.")
print("Connected to", stage, "with replies", "armed" if decision["armed"] else "disarmed")
PY
}

recover() {
    local release=$1 resume=$2
    local worker archive retry
    systemctl is-active --quiet openhop-repeater.service || return 1
    worker=$(systemctl show -p ActiveState --value mesh-edge.service)
    archive=$(systemctl show -p ActiveState --value mesh-edge-archive.service)
    if [[ "$worker" == inactive && "$archive" == inactive ]]; then
        "$resume" || return 1
    elif [[ "$worker" != active || "$archive" != active ]]; then
        echo "Partial or transitional deployment. Existing units were left in place." >&2
        return 1
    fi
    for unit in mesh-edge.service mesh-edge-archive.service; do
        if ! systemctl is-active --quiet "$unit" || [[ "$(systemctl show -p WorkingDirectory --value "$unit")" != "$release" ]]; then
            echo "The active service differs from the selected command release." >&2
            return 1
        fi
    done
    for ((retry=0;retry<40;retry++)); do
        if restore_arm; then return 0; else
            [[ "$?" == 75 ]] || return 1
        fi
        sleep 1
    done
    echo "The worker did not connect to the selected link-test feed." >&2
    return 1
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    export PATH=/usr/sbin:/usr/bin:/sbin:/bin
    [[ "$EUID" == 0 && "$#" == 0 ]] || exit 1
    resume=/opt/mesh-edge/resume-commands
    script=$(readlink -f -- "$resume")
    [[ "$script" =~ ^(/opt/mesh-edge/commands-[[:alnum:]]+)/deploy/live/resume_commands\.sh$ ]] || exit 1
    release=${BASH_REMATCH[1]}
    [[ -f "$script" && -x "$script" && -f "$release/linktest-shadow.json" ]] || exit 1
    cd -- "$release"
    recover "$release" "$resume"
fi
