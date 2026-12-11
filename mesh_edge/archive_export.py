"""Optional local IPC for reading allowlisted numeric metadata under the archive owner's UID."""

import json
import os
import pwd
import socket
import sqlite3
import time
from pathlib import Path

from .telemetry import Collector, number

SOCKET = Path("/run/mesh-edge-archive/metadata.sock")


def read_snapshot(path=SOCKET):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(1)
        conn.connect(str(path))
        conn.sendall(b"sample\n")
        with conn.makefile("rb") as stream:
            data = stream.readline(262145)
        if len(data) > 262144:
            raise ValueError("oversized archive snapshot")
        result = json.loads(data)
        if (
            not isinstance(result, dict)
            or result.get("source") != "openhop_archive"
            or not number(result.get("timestamp"))
            or not isinstance(result.get("values"), dict)
            or not isinstance(result.get("sources"), dict)
            or not isinstance(result.get("observed_at", {}), dict)
            or not isinstance(result.get("packets"), list)
            or len(result["packets"]) > 512
            or not all(isinstance(packet, dict) for packet in result["packets"])
        ):
            raise ValueError("archive unavailable")
        return result


def read_linktest(path=SOCKET):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(2)
        conn.connect(str(path))
        conn.sendall(b"linktest\n")
        with conn.makefile("rb") as stream:
            data = stream.readline(262145)
    if len(data) > 262144 or not data.endswith(b"\n"):
        raise ValueError("link-test archive feed unavailable")
    batch = json.loads(data)
    if (not isinstance(batch, dict) or not isinstance(batch.get("events"), list)
            or len(batch["events"]) > 512):
        raise ValueError("invalid link-test archive feed")
    return batch


def respond(conn, collector, linktest=None):
    from .service import peer_uid

    if peer_uid(conn) != pwd.getpwnam("radxa").pw_uid:
        return
    with conn.makefile("rb") as stream:
        op = stream.readline(16)
    if op == b"linktest\n" and linktest is not None:
        try:
            batch = linktest.poll()
            data = json.dumps(batch, allow_nan=False, separators=(",", ":")).encode()
        except (OSError, sqlite3.Error, ImportError, ValueError, TypeError):
            data = b"{}"
        conn.sendall((data if len(data) <= 262144 else b"{}") + b"\n")
        return
    if op != b"sample\n":
        return
    result = {
        "timestamp": time.time(),
        "source": "openhop_archive",
        "values": {},
        "sources": {},
    }
    try:
        collector.archive_sample(result)
        payload = json.dumps(result, separators=(",", ":"), allow_nan=False).encode()
    except (OSError, sqlite3.Error, TypeError, ValueError, OverflowError):
        payload = b"{}"
    conn.sendall(payload + b"\n")


def main():
    os.umask(0o007)
    collector = Collector()
    linktest = None
    if config_path := os.getenv("MESH_EDGE_LINKTEST_CONFIG"):
        from .linktest_shadow import ArchiveFeed
        from .linktest_replay import read_config
        linktest = ArchiveFeed(collector.archive, read_config(config_path).get("bot_name", "<bot name>"))
    SOCKET.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(SOCKET))
        SOCKET.chmod(0o660)
        sock.listen(2)
        while True:
            conn, _ = sock.accept()
            with conn:
                conn.settimeout(1)
                try:
                    respond(conn, collector, linktest)
                except (TimeoutError, BrokenPipeError, ConnectionResetError):
                    pass


if __name__ == "__main__":
    main()
