# MeshMate in MeshCore GUI

The optional **EDGE INTELLIGENCE** menu adds seven operator panels to a compatible MeshCore GUI installation. The panels use the MeshMate worker's local Unix socket. They share the existing GUI and leave its companion connection under GUI control. Handset users only need the [DM guide](LIVE_HELP.md).

## Install or update

Start with a [running worker](DEPLOYMENT.md) and a compatible MeshCore GUI checkout. The reference station uses NiceGUI 4.1.0, a local checkout in `/home/radxa/meshcore-gui` and the `g3-meshcore-gui` systemd service. Check the paths, account and service name before using these station-specific commands.

From the complete MeshMate source tree or an installed command release, run the following as the GUI service user. Restarting the GUI briefly interrupts its local companion session.

```sh
bash deploy/live/install_gui.sh &&
    sudo systemctl restart g3-meshcore-gui
systemctl is-active mesh-edge g3-meshcore-gui
```

The installer checks the menu patch and copies `gui/edge_admin.py` into the GUI checkout. It recognizes previously shipped panel versions and refuses unfamiliar changes. If verification fails, review the local differences before proceeding. A worker upgrade leaves the GUI's separate copy in place. Rerun the installer to update that copy.

The installer creates an operator token on first use and preserves it on updates. The default locations are

| Purpose | Default | GUI service environment override |
| --- | --- | --- |
| Operator token | `~/.config/mesh-edge/operator-token` | `MESH_EDGE_GUI_TOKEN_FILE` |
| Worker socket | `/run/mesh-edge/admin.sock` | `MESH_EDGE_SOCKET` |

## Open the panels

Use a private connection to the station's loopback GUI, such as an SSH tunnel bound to your local machine. Open **EDGE INTELLIGENCE → Overview**. Read the token in a private terminal as the GUI user and enter it in the unlock field. Keep the token out of DMs, URLs, screenshots and logs.

| Panel | What to check |
| --- | --- |
| Overview | Worker mode, service health, resource headroom, recent application transmissions and estimated airtime |
| WYWO | Registration and held-message counts, age, expirations, channel policy and retention |
| MeshDiag | Metric source, freshness, coverage and [diagnostic findings](DIAGNOSTICS.md). Missing samples leave gaps in charts |
| LinkIQ | Direct and relayed receptions, consented signal history, acknowledgements and the configured SNR reference |
| Experiments | Add a nonsecret marker, compare equal windows before and after a change, and export aggregate data |
| AI and resources | Model availability, limits, skipped jobs and latency |
| Privacy and RF controls | Operating mode, service limits, retention and per-key consent revocation or deletion |

Use **Refresh** to request a new summary. Review the exact key and scope before deleting data. **Stop edge transmissions** stops application transmissions and revokes saved boot approval. The repeater continues its own forwarding. Arming requires the station CLI described in [deployment](DEPLOYMENT.md).

## Access and privacy

Use **Lock** before stepping away. Each browser page requires its own login. Access expires after ten minutes of inactivity or on disconnect. Each request checks the credential again. The GUI expects a regular owner-only token file owned by its service account. Check the token file permissions and the worker's socket if access fails.

The login covers these panels only. Processes running as the worker account can reach the administration socket directly. The host GUI can store [readable incoming DMs in a separate archive](PRIVACY.md#what-else-does-the-station-keep). Locking MeshMate leaves that archive in place.

Restrict access to the whole GUI and its API. In the version used on G3, the read-only API can expose posts from slot zero and channels named with a leading `#`, advertised coordinates and channel names without a MeshMate login. [Check the GUI and its API](docs/privacy-audit.md#the-gui-and-its-api) and review [operating precautions](SECURITY.md#operating-precautions).

## Test and remove

From an isolated checkout, run `python3 -m unittest tests.test_gui tests.test_gui_daemon`. The optional browser checks require NiceGUI 4.1, Playwright and a local Chromium binary selected by `MESH_EDGE_TEST_CHROMIUM`.

To remove the extension, run the following as the GUI user from the MeshMate release that supplied the installed panel. The checks stop removal if the panel or menu differs from the expected version.

```sh
(
    set -eu
    edge=$(pwd)
    cd /home/radxa/meshcore-gui
    panel=meshcore_gui/gui/edge_admin.py
    cmp "$panel" "$edge/gui/edge_admin.py"
    git apply --reverse --check "$edge/gui/edge-menu.patch"
    git apply --reverse "$edge/gui/edge-menu.patch"
    rm "$panel"
    sudo systemctl restart g3-meshcore-gui
)
```

This leaves the worker, database and token file in place. Handle any remaining private data according to your retention policy.
