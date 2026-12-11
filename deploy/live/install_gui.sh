#!/bin/bash
# Run as the existing GUI service user, with the edge checkout as the working directory.
set -euo pipefail
edge=$(pwd)
app=/home/radxa/meshcore-gui
cd "$app"
panel=meshcore_gui/gui/edge_admin.py
if [[ -e "$panel" || -L "$panel" ]]; then
    [[ -f "$panel" && ! -L "$panel" ]] || { echo 'The existing panel is not a regular file.' >&2; exit 1; }
    git apply --reverse --check "$edge/gui/edge-menu.patch"
    if ! cmp -s "$edge/gui/edge_admin.py" "$panel"; then
        digest=$(sha256sum "$panel")
        case "${digest%% *}" in
            14a8bf09fa99521c7e067f294010785475f5fc68c3ea9912f1181a57513cfb07|cc76766628791b3183439c6615246a4e5cf9fbbb55cb56bd8ed8d4979c21d225|67bffa37480304712e7c7f57644467caaf4c10601fdf6fd414b727c825362dbe|1f3a55bac14462ed71a777d6052009f40f2e6f99ca176b2689601c3fe3d26569|abf113c1255ba594f812117e4f53b0699a89a6c6c51e76768930aaecebbf0b48|e4b131fcf51aa625fa495a7fb2f4197fc9b0ea15216da4a990607c1932b58793|711f58a81c87c5a3ba31723f5030d69429aa331ece217e0c614efc80ee404753) ;;
            *) echo 'The installed panel has local changes or an unknown version. Review it before updating.' >&2; exit 1 ;;
        esac
        temp=$(mktemp "$(dirname "$panel")/.edge_admin.XXXXXXXX")
        trap 'rm -f "$temp"' EXIT
        install -m 600 "$edge/gui/edge_admin.py" "$temp"
        mv -f "$temp" "$panel"
    fi
else
    git apply --check "$edge/gui/edge-menu.patch"
    install -m 600 "$edge/gui/edge_admin.py" "$panel"
    if ! git apply "$edge/gui/edge-menu.patch"; then
        rm "$panel"
        exit 1
    fi
fi
python3 - <<'PY'
import os, secrets
from pathlib import Path
directory = Path.home()/".config/mesh-edge"
directory.mkdir(mode=0o700, parents=True, exist_ok=True)
path = directory/"operator-token"
if not path.exists():
    with os.fdopen(os.open(path, os.O_CREAT|os.O_EXCL|os.O_WRONLY, 0o600), "w") as f:
        f.write(secrets.token_urlsafe(32) + "\n")
PY
