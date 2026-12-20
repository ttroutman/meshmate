import argparse
import json
import math
import os
from pathlib import Path

from .config import Config
from .openhop import ShadowFrames
from .service import Platform, serve
from .diagnostics import mesh_report
from .storage import connect
from .transports import ReplayTransport

DEMO_KEY = "ab" * 32


def replay(stream, skill=None, config=None):
    config = config or Config(
        mode="SHADOW",
        meshdiag=True,
        wywo=True,
        linkiq=True,
        users={DEMO_KEY: "Dave"},
        channels=("#edge-test",),
    )
    if config.mode != "SHADOW":
        raise ValueError("replay requires SHADOW config")
    if skill:
        config = config.updated(
            {k: getattr(config, k) and k == skill for k in ("wywo", "meshdiag", "linkiq")}
        )
    db = connect()
    now = [0.0]
    platform = Platform(db, config, lambda: now[0])
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES('tx_kill','false')")
    # Fixed synthetic contact roster, selected by operator configuration, for fixture decoding.
    frames = ShadowFrames(bytes.fromhex(key) for key in config.users)
    transport = ReplayTransport()
    try:
        for line, event in enumerate(transport.events(stream), 1):
            stamp = event.get("timestamp")
            if (
                type(stamp) not in (int, float)
                or not math.isfinite(stamp)
                or not 0 < stamp <= 4102444800
            ):
                yield {"line": line, "decision": "invalid or missing fixture timestamp"}
                continue
            if stamp < now[0]:
                yield {"line": line, "decision": "out-of-order fixture timestamp"}
                continue
            now[0] = stamp
            platform.commands.prune()
            platform.governor.prune()
            decoded_frame = event.get("type") == "frame"
            if decoded_frame:
                try:
                    decoded = frames.decode(bytes.fromhex(event.get("hex", "")))
                except (TypeError, ValueError):
                    decoded = {"type": "rejected", "reason": "invalid hex frame"}
                event = decoded | {
                    "timestamp": stamp,
                    "simulation": event.get("simulation", {}),
                }
            kind = event.get("type")
            report = {"line": line, "type": kind, "rf_transmissions": 0}
            if kind == "telemetry" and config.meshdiag:
                try:
                    accepted = platform.diag.ingest(event)
                except (ValueError, TypeError, AttributeError, OverflowError):
                    report["decision"] = "invalid measurement or source"
                    yield report
                    continue
                summary = platform.diag.summary(now=stamp)
                report.update(
                    decision="passive observation"
                    if accepted["accepted"]
                    else "no supported measurements",
                    metrics={
                        n: v["value"]
                        for n, v in summary["metrics"].items()
                        if v["value"] is not None
                    },
                    evidence=summary.get("findings", []),
                )
            elif kind == "channel":
                report["decision"] = platform.commands.collect(event)
            elif kind == "dm":
                reply = platform.commands.dispatch(
                    event, mesh_report(platform.diag.summary(now=stamp))
                )
                if reply is None:
                    report["decision"] = (
                        "ignored (identity, consent, duplicate, feature or command)"
                    )
                else:
                    transport.outcome = event.get("outcome", "ack")
                    if transport.outcome not in ("ack", "timeout", "error"):
                        transport.outcome = "timeout"
                    outcome = platform.governor.simulate(event, reply, transport)
                    report.update(
                        decision=outcome,
                        bytes=len(reply.text.encode()),
                        candidate_reply=reply.text,
                    )
                    cmd = event["text"].strip().upper()
                    if cmd in ("REG", "LINK ON") and outcome != "ACKNOWLEDGED":
                        with db:
                            db.execute(
                                "DELETE FROM pending_consent WHERE public_key=?",
                                (event["public_key"],),
                            )
                    if cmd == "LEAVE":
                        with db:
                            platform.governor.forget(event["public_key"])
            elif kind in ("sent", "ack") and decoded_frame:
                report.update(
                    decision="directed frame accepted" if kind == "sent" else "matched session ACK",
                    transport_tag=event["tag"],
                )
            elif kind == "kill":
                platform.governor.kill()
                report["decision"] = "edge kill switch active"
            else:
                report["decision"] = event.get("reason", "event outside selected feature")
            yield report
    finally:
        db.close()


# The station was busy. Nothing was debited or sent, so the same request can be offered again.
ADVERT_BUSY = {"delivery pending", "discovery quote unavailable", "pressure or unknown resources",
               "congestion or unknown load", "declined before transmit"}


def advert(control, socket, *, flood, wait):
    """Ask the service for one advert of the companion, waiting out a busy station."""
    import secrets
    import time

    # Every try carries the same id. A try that was debited answers "duplicate request", never a second advert.
    request = {"request_id": secrets.token_hex(16), "flood": flood}
    deadline = time.monotonic() + wait
    while True:
        result = control(socket, "manual_advert", request, timeout=20)
        if result.get("decision") not in ADVERT_BUSY or time.monotonic() >= deadline:
            return result
        time.sleep(2)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="meshmate", description="MeshMate | MeshCore inboxes, link tests and station diagnostics")
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("replay", help="offline shadow simulation in a fresh in-memory database")
    r.add_argument("capture", type=Path)
    r.add_argument("--skill", choices=("wywo", "meshdiag", "linkiq"))
    r.add_argument("--config", type=Path)
    lt = sub.add_parser("linktest-replay", help="preview link-test replies from synthetic JSONL without an RF or model connection")
    lt.add_argument("capture", type=Path)
    lt.add_argument("--config", type=Path, help="JSON containing the bot name, source link, site and other bot names")
    ls = sub.add_parser("linktest-shadow", help="observe new public #bot requests from the local read-only archive")
    ls.add_argument("--archive", type=Path, required=True)
    ls.add_argument("--duration", type=int, default=30, metavar="SECONDS")
    ls.add_argument("--interval", type=int, default=5, metavar="SECONDS")
    ls.add_argument("--config", type=Path)
    lsctl = sub.add_parser("linktest-status", help="show recent redacted shadow previews from the local service")
    lsctl.add_argument("--socket", type=Path, default=Path("/run/mesh-edge/admin.sock"))
    stage = sub.add_parser("linktest-stage", help="choose authorized DMs or the commissioned public #bot channel")
    stage.add_argument("stage", choices=("dm", "#bot"))
    stage.add_argument("--socket", type=Path, default=Path("/run/mesh-edge/admin.sock"))
    hist = sub.add_parser("linktest-history", help="record participant consent or delete exact-route ping history")
    hist.add_argument("operation", choices=("enable", "delete"))
    hist.add_argument("public_key", help="full verified key of the participant")
    hist.add_argument("--participant-consented", action="store_true", help="participant agreed to 30-day time, route, hops and SNR history")
    hist.add_argument("--socket", type=Path, default=Path("/run/mesh-edge/admin.sock"))
    s = sub.add_parser("serve", help="local passive sampling and administrative IPC")
    s.add_argument("--database", type=Path, required=True)
    s.add_argument("--socket", type=Path, required=True)
    s.add_argument("--config", type=Path)
    ctl = sub.add_parser("pilot", help="check pilot status, control replies or reset the daily reply count")
    ctl.add_argument("operation", choices=("status", "arm", "kill", "arm-at-boot", "reset-reply-budget"))
    ctl.add_argument("--socket", type=Path, default=Path("/run/mesh-edge/admin.sock"))
    adv = sub.add_parser("advert", help="announce the companion once: flood routed, or to direct neighbors only")
    adv.add_argument("--zero-hop", action="store_true", help="reach direct neighbors only: no repeater passes it on")
    adv.add_argument("--wait", type=int, default=30, metavar="SECONDS",
                     help="keep asking this long while the station is busy (default 30)")
    adv.add_argument("--socket", type=Path, default=Path("/run/mesh-edge/admin.sock"))
    vis = sub.add_parser("visitors", help="people the station has not approved: show the counts, pause or "
                                          "resume answering them, or change one of their limits")
    vis.add_argument("operation", choices=("status", "pause", "resume", "limit"))
    vis.add_argument("name", nargs="?", help="with limit: the limit's name, as the status lists them")
    vis.add_argument("value", nargs="?", type=int, help="with limit: its new value")
    vis.add_argument("--socket", type=Path, default=Path("/run/mesh-edge/admin.sock"))
    mode = sub.add_parser("mode", help="change the operating mode of this commissioned service")
    mode.add_argument("mode", type=str.upper, choices=("OFF", "PASSIVE", "SHADOW", "PILOT", "ENABLED"))
    mode.add_argument("--socket", type=Path, default=Path("/run/mesh-edge/admin.sock"))
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.command in {"pilot", "advert", "mode", "linktest-status", "linktest-history", "linktest-stage",
                        "visitors"}:
        from .pilot import control

        if args.command == "linktest-history":
            result = control(args.socket, "linktest_history",
                             {"operation": args.operation, "public_key": args.public_key,
                              "participant_consented": args.participant_consented})
        elif args.command == "linktest-stage":
            result = control(args.socket, "linktest_stage", {"stage": args.stage})
        elif args.command == "linktest-status":
            result = control(args.socket, "linktest_status")
        elif args.command == "visitors":
            if (args.operation == "limit") != (args.name is not None and args.value is not None) or (
                    args.operation != "limit" and (args.name is not None or args.value is not None)):
                parser.error("use: visitors status|pause|resume, or visitors limit NAME VALUE")
            request = {"operation": args.operation}
            if args.operation == "limit":
                request.update(name=args.name, value=args.value)
            result = control(args.socket, "visitors", request)
        elif args.command == "mode":
            result = control(args.socket, "set_mode", {"mode": args.mode})
        elif args.command == "advert":
            result = advert(control, args.socket, flood=not args.zero_hop, wait=args.wait)
        else:
            op = {"status": "pilot_status", "arm": "arm_help", "kill": "kill",
                  "arm-at-boot": "remember_boot_arm", "reset-reply-budget": "reset_reply_budget"}[args.operation]
            result = control(args.socket, op)
        print(json.dumps(result, indent=2))
        if args.command == "advert" and not str(result.get("decision")).startswith("submitted"):
            raise SystemExit(1)
    elif args.command == "linktest-shadow":
        import time
        from .linktest_replay import read_config
        from .linktest_shadow import ArchiveFeed, Shadow

        if not 1 <= args.duration <= 3600 or not 1 <= args.interval <= 60:
            parser.error("duration must be 1..3600 and interval must be 1..60 seconds")
        settings = read_config(args.config)
        feed = ArchiveFeed(args.archive, settings.get("bot_name", "<bot name>"))
        db = connect()
        try:
            observer = Shadow(db, settings)
            end = time.monotonic() + args.duration
            while True:
                sample = feed.poll()
                observer.archive(sample)
                remaining = end - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(args.interval, remaining))
            print(json.dumps({**observer.status(), "read_only_archive": True,
                              "archive_cursor": feed.cursor,
                              "observed_repeaters_24h": len(observer.store.catalog(observer.clock())["repeaters"])}))
        finally:
            db.close()
    elif args.command == "linktest-replay":
        from .linktest_replay import linktest_replay

        try:
            with args.capture.open(encoding="utf8") as stream:
                for row in linktest_replay(stream, args.config):
                    print(json.dumps(row, ensure_ascii=False, allow_nan=False))
        except (OSError, ValueError) as exc:
            parser.exit(1, f"{exc}\n")
    elif args.command == "replay":
        with args.capture.open(encoding="utf8") as stream:
            for decision in replay(
                stream, args.skill, Config.load(args.config) if args.config else None
            ):
                print(json.dumps(decision, ensure_ascii=False, allow_nan=False))
    else:
        # Hold a database-specific process lock before running crash recovery.
        import fcntl

        db = connect(args.database)
        try:
            with Path(str(args.database) + ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                from .linktest_replay import read_config
                path = os.environ.get("MESH_EDGE_LINKTEST_CONFIG")
                settings = read_config(path) if path else None
                serve(Platform(db, Config.load(args.config), linktest_settings=settings), args.socket)
        finally:
            db.close()


if __name__ == "__main__":
    main()
