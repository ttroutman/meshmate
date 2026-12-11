#!/bin/bash
# First installation, invoked as root on the G3 after RF-silent staging tests.
set -euo pipefail
site=/opt/g3-openhop/venv/lib/python3.13/site-packages
dest=/opt/mesh-edge
cfg=/etc/mesh-edge
rfunit=/run/systemd/system/openhop-repeater.service.d/80-edge-help.conf
unit=/etc/systemd/system/mesh-edge.service
for obj in "$dest" "$cfg" "$rfunit" "$unit" /var/lib/mesh-edge /run/mesh-edge; do
    if [[ -e "$obj" ]]; then echo "First install refused: $obj exists"; exit 1; fi
done
test -f host-config.json
umask 022
install -d -m 755 "$dest" "$dest/overlay" "$dest/deploy"
cp -R mesh_edge "$dest/"
if [[ -f LIVE_HELP.md ]]; then install -m 644 LIVE_HELP.md "$dest/LIVE_HELP.md"; fi
cp -R deploy/live deploy/openhop "$dest/deploy/"
install -m 644 meshdiag_prompt.py "$dest/"
install -m 644 deploy/linktest.json "$dest/deploy/"
python=/opt/g3-openhop/venv/bin/python
"$python" "$dest/deploy/live/prepare_overlay.py" "$site/repeater" "$dest/overlay"
PYTHONPATH="$dest/overlay" "$python" "$dest/deploy/live/test_directed_reply.py" -q
PYTHONPATH="$dest/overlay" "$python" "$dest/deploy/live/test_pilot_auth.py" -q
install -d -m 750 -o root -g radxa "$cfg"
install -o root -g radxa -m 640 host-config.json "$cfg/config.json"
(cd "$dest"; /usr/bin/python3 - <<'PY'
import json, os, secrets
from pathlib import Path
from mesh_edge.config import Config
from mesh_edge.live_help import HELP_TEXT
base = Path("/etc/mesh-edge")
cfg = Config.load(base / "config.json")
assert cfg.live_help
token = secrets.token_hex(32)
os.umask(0o077)
(base / "openhop-token").write_text(token)
(base / "openhop-policy.json").write_text(json.dumps(dict(token=token, peer=next(iter(cfg.users)),
    station=cfg.pilot_companion_key, name=cfg.pilot_companion_name, reply=HELP_TEXT)))
PY
)
install -d -m 755 "$(dirname "$rfunit")" /etc/systemd/system/mesh-edge.service.d
cat > "$rfunit" <<EOF
[Service]
BindReadOnlyPaths=$dest/overlay/repeater:$site/repeater
LoadCredential=edge-policy:$cfg/openhop-policy.json
EOF
install -m 644 deploy/mesh-edge.service "$unit"
cat > /etc/systemd/system/mesh-edge.service.d/80-help.conf <<EOF
[Unit]
Description=MeshMate supervised HELP pilot
After=openhop-repeater.service
[Service]
LoadCredential=edge-token:$cfg/openhop-token
Environment=MESH_EDGE_PILOT_TOKEN_FILE=%d/edge-token
EOF
systemctl daemon-reload
# A failed startup restores the stock view of the package without changing any RF configuration.
recover() {
    systemctl stop mesh-edge.service || true
    rm -f "$rfunit"
    systemctl daemon-reload
    systemctl restart openhop-repeater.service
}
trap recover ERR
systemctl restart openhop-repeater.service
for ((i=0;i<40;i++)); do
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 1 http://127.0.0.1:8000/api/companion/pilot_events || true)
    if [[ "$code" = 403 ]]; then break; fi
    sleep 1
done
test "$code" = 403
systemctl start mesh-edge.service
cd "$dest"
for ((i=0;i<20;i++)); do
    result=$(runuser -u radxa -- /usr/bin/python3 -m mesh_edge pilot status 2>/dev/null || true)
    if [[ "$result" == *'"connected": true'* ]]; then break; fi
    sleep 1
done
test "$result" != ""
[[ "$result" == *'"connected": true'* ]]
[[ "$result" == *'"armed": false'* ]]
trap - ERR
echo "$result"
