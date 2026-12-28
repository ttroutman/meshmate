#!/bin/bash
# Upgrade an existing supervised one-handset pilot, retaining its database and RF ledger.
set -euo pipefail
umask 022
site=/opt/g3-openhop/venv/lib/python3.13/site-packages
py=/opt/g3-openhop/venv/bin/python
base=/opt/mesh-edge
cfg=/etc/mesh-edge
rfunit=/run/systemd/system/openhop-repeater.service.d/80-edge-help.conf
edgeunit=/run/systemd/system/mesh-edge.service.d/90-edge-commands.conf
archive=/run/systemd/system/mesh-edge-archive.service
test "$EUID" -eq 0
review_file=
if [[ "${1:-}" == "--reviewed-mentions" ]]; then
    [[ "$#" -ge 3 ]] || { echo 'Supply the review file and its approved channels.' >&2; exit 1; }
    review_file=$(realpath -e -- "$2")
    [[ -f "$review_file" && -s "$review_file" ]]
    shift 2
fi
test -s "$rfunit"
test -s "$cfg/openhop-policy.json"
test -f "$cfg/config.json"
for path in "$edgeunit" "$archive" "$cfg/command-policy.json" "$cfg/commands.json"; do
    if [[ -e "$path" ]]; then echo "Existing command deployment at $path"; exit 1; fi
done
if systemctl cat mesh-edge-archive.service >/dev/null 2>&1; then
    echo "An archive unit already exists. Review the existing deployment."
    exit 1
fi
release=$(mktemp -d "$base/commands-XXXXXXXX")
chmod 755 "$release"
install -d "$release/deploy"
cp -R mesh_edge gui fixtures tests tools "$release/"
install -m 644 pyproject.toml "$release/"
cp -R deploy/live deploy/openhop "$release/deploy/"
install -m 644 meshdiag_prompt.py "$release/"
install -m 644 deploy/linktest.json "$release/deploy/"
install -m 644 deploy/mesh-edge-command-boot.service deploy/mesh-edge-archive.service deploy/mesh-edge.service deploy/passive.json deploy/pilot-preparation.json "$release/deploy/"
cp *.md "$release/"
"$py" "$release/deploy/live/prepare_overlay.py" "$site/repeater" "$release/overlay"
for suite in test_directed_reply test_first_hop test_forward_latency test_pilot_auth test_command_roundtrip; do
    PYTHONPATH="$release/overlay:$release" "$py" "$release/deploy/live/$suite.py" -q
done
PYTHONPATH="$release/overlay:$release" "$py" "$release/deploy/openhop/test_pilot_rx.py" -q
install -d -m 700 "$release/previous"
cp -p "$rfunit" "$release/previous/80-edge-help.conf"
if ! (cd "$base" && runuser -u radxa -- python3 -m mesh_edge pilot status) > "$release/previous/status.json"; then
    echo 'The existing pilot must be healthy before upgrading.'; exit 1
fi
(cd "$release"; python3 - "$cfg" "$review_file" "$@" <<'PY'
import json,os,shutil,sys
from pathlib import Path
from mesh_edge.config import Config
base=Path(sys.argv[1])
cfg=json.loads((base/"config.json").read_text())
policy=json.loads((base/"openhop-policy.json").read_text())
peer,alias=next(iter(cfg["users"].items()))
assert (peer,cfg["pilot_companion_key"],cfg["pilot_companion_name"])==(policy["peer"],policy["station"],policy["name"])
review=Path(sys.argv[2]).read_text(encoding="utf-8").strip() if sys.argv[2] else ""
if sys.argv[2] and not review:
    raise SystemExit("The supplied review file is blank.")
channels=sys.argv[3:]
hold_policy="APPROVED_MENTIONS" if review else "EXPLICIT_HOLD"
cfg.update(live_commands=True,meshdiag=True,linkiq=True,wywo=True,ai=True,channels=channels,
           hold_policy=hold_policy,community_review=review)
Config(**cfg)
policy.pop("reply",None)
policy.update(mode="commands-v1",live_commands=True,alias=alias,channels=channels,
              hold_policy=hold_policy,community_review=review)
os.umask(0o077)
for name,data in [("commands.json",cfg),("command-policy.json",policy)]:
    with (base/name).open("x") as f: json.dump(data,f)
shutil.chown(base/"commands.json",user="root",group="radxa")
(base/"commands.json").chmod(0o640)
PY
)
cat > "$release/previous/rollback.sh" <<EOF
#!/bin/bash
set -eu
systemctl stop mesh-edge
cp -p '$release/previous/80-edge-help.conf' '$rfunit'
rm -f '$edgeunit'
systemctl stop mesh-edge-archive.service || true
rm -f '$archive'
systemctl daemon-reload
systemctl restart openhop-repeater
systemctl start mesh-edge
# Original worker starts disarmed. Quotas and consent data survive this rollback.
EOF
chmod 700 "$release/previous/rollback.sh"
trap '"$release/previous/rollback.sh"' ERR
systemctl stop mesh-edge
cat > "$rfunit" <<EOF
[Service]
BindReadOnlyPaths=$release/overlay/repeater:$site/repeater
BindReadOnlyPaths=$release/overlay/sx1262_wrapper.py:$site/openhop_core/hardware/sx1262_wrapper.py
LoadCredential=edge-policy:$cfg/command-policy.json
EOF
install -d -m 755 "$(dirname "$edgeunit")"
cat > "$edgeunit" <<EOF
[Unit]
Description=MeshMate MeshCore DM service
[Service]
WorkingDirectory=$release
ExecStart=
ExecStart=/usr/bin/python3 -m mesh_edge serve --config $cfg/commands.json --database /var/lib/mesh-edge/edge.sqlite --socket /run/mesh-edge/admin.sock
Environment=MESH_EDGE_STATS_TOKEN_FILE=%d/edge-token
EOF
sed "s|^WorkingDirectory=.*|WorkingDirectory=$release|" deploy/mesh-edge-archive.service > "$archive"
systemctl daemon-reload
systemctl start mesh-edge-archive
systemctl restart openhop-repeater
systemctl start mesh-edge
for ((i=0;i<40;i++)); do
    summary=$(cd "$release" && runuser -u radxa -- python3 -m mesh_edge pilot status 2>/dev/null || true)
    if [[ "$summary" == *'"connected": true'* ]]; then break; fi
    sleep 1
done
[[ "$summary" == *'"connected": true'* ]]
[[ "$summary" == *'"armed": false'* ]]
trap - ERR
echo "$summary"
if [[ ! -e "$base/resume-commands" && ! -L "$base/resume-commands" ]]; then
    ln -s "$release/deploy/live/resume_commands.sh" "$base/resume-commands"
fi
echo "Command release $release. Review available sources before arming."
