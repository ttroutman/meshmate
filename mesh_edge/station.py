"""Low-frequency, read-only systemd unit snapshots on the G3."""

import http.client
import json
import os
import subprocess
import sys
import time


def query_units(units, user=False):
    if sys.platform != "linux":
        return {}
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "SYSTEMD_PAGER": ""}
    if user:
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    cmd = ["/usr/bin/systemctl"]
    if user:
        cmd.append("--user")
    cmd += [
        "show",
        "--property=Id,LoadState,ActiveState,NRestarts,MemoryCurrent",
        *units,
    ]
    try:
        run = subprocess.run(cmd, env=env, capture_output=True, timeout=1, check=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return {}
    result = {}
    for block in run.stdout.strip().split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        name = fields.get("Id")
        if name not in units or fields.get("LoadState") != "loaded":
            continue
        restarts = fields.get("NRestarts", "")
        memory = fields.get("MemoryCurrent", "")
        result[name] = {
            "state": fields.get("ActiveState"),
            "restarts": int(restarts) if restarts.isdigit() else None,
            "cgroup_memory_mib": int(memory) / 1048576 if memory.isdigit() else None,
        }
    return result


class StationServices:
    def __init__(self):
        self.latest = {}
        self.observed_at = None
        self.model_available = None

    def sample(self, sample, *, model=False):
        now = time.monotonic()
        if self.observed_at is not None and now - self.observed_at < 60:
            return
        self.observed_at = now
        if model:
            conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=0.6)
            try:
                conn.request("GET", "/health")
                response = conn.getresponse()
                self.model_available = (
                    response.status == 200 and json.loads(response.read(1024)).get("status") == "ok"
                )
            except (OSError, ValueError, AttributeError, http.client.HTTPException):
                self.model_available = False
            finally:
                conn.close()
        self.latest = query_units(
            [
                "openhop-repeater.service",
                "g3-meshcore-gui.service",
                "g3-companion-serial.service",
            ]
        )
        self.latest.update(query_units(["g3-llm.service"], user=True))
        repeater = self.latest.get("openhop-repeater.service", {})
        values = {}
        if repeater.get("restarts") is not None:
            values["repeater_restarts"] = repeater["restarts"]
        if repeater.get("state") in ("active", "failed"):
            values["repeater_failed"] = int(repeater["state"] == "failed")
        sample["values"].update(values)
        sample["sources"].update({key: "systemd" for key in values})
