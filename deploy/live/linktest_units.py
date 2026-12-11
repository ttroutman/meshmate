"""Render the optional link-test settings into staged edge systemd units."""

import argparse
from pathlib import Path

SETTING = "Environment=MESH_EDGE_LINKTEST_CONFIG="
SYSTEM = "/usr/bin/python3"
OPENHOP = "/opt/g3-openhop/venv/bin/python"


def render(unit, release, previous, *, archive, enabled):
    lines = unit.splitlines(keepends=True)
    start = lines.index("[Service]\n") + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("[")), len(lines))
    service = lines[start:end]
    old_setting = f"{SETTING}{previous}/linktest-shadow.json\n"
    settings = [line for line in service if line.startswith(SETTING)]
    if settings and settings != [old_setting]:
        raise ValueError("unexpected existing link-test environment")
    if settings:
        service.remove(old_setting)
    if archive:
        default = f"ExecStart={SYSTEM} -m mesh_edge.archive_export\n"
        native = f"ExecStart={OPENHOP} -m mesh_edge.archive_export\n"
        existing = native if settings else default
        if service.count(existing) != 1:
            if enabled or settings:
                raise ValueError("unexpected archive exporter command")
        else:
            service[service.index(existing)] = native if enabled else default
    if enabled:
        service.insert(0, f"{SETTING}{release}/linktest-shadow.json\n")
    return "".join(lines[:start] + service + lines[end:])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release", type=Path)
    parser.add_argument("previous", type=Path)
    parser.add_argument("worker", type=Path)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    for unit in (args.worker, args.archive):
        unit.write_text(render(unit.read_text(), args.release, args.previous,
                               archive=unit == args.archive,
                               enabled=(args.release / "linktest-shadow.json").is_file()))
