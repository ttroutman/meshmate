"""Single-writer passive service. The only listening socket is local administrative IPC."""

import copy
import ctypes
import fcntl
import hashlib
import json
import os
import re
import socket
import sqlite3
import stat
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import telemetry
from .archive_export import read_snapshot
from .commands import Commands
from .diagnostics import Diagnostics, mesh_report
from .governor import Governor
from .inference import Headroom, Interpreter
from .pilot import create_session
from .station import StationServices
from .wywo import pack

EDITABLE = {
    "meshdiag",
    "wywo",
    "linkiq",
    "retention_hours",
    "link_hours",
    "channels",
    "busy_tx_pct",
    "airtime_budget_ms",
    "cooldown_seconds",
    "dm_cooldown_seconds",
    "user_per_10m",
    "global_per_10m",
    "global_per_day",
    "ai",
    # The limits for people the station has not approved, within the bounds in
    # mesh_edge/config.py. The stage itself is commissioning and is not editable here.
    "visitor_limits",
}


def peer_uid(conn):
    if hasattr(socket, "SO_PEERCRED"):
        data = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", data)[1]
    # Darwin exposes getpeereid through libc.
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    fn = getattr(ctypes.CDLL(None), "getpeereid", None)
    if fn and fn(conn.fileno(), ctypes.byref(uid), ctypes.byref(gid)) == 0:
        return uid.value
    return None


class Platform:
    def __init__(self, db, config, clock=time.time, *, linktest_settings=None):
        self.db, self.clock = db, clock
        self.base = config
        commissioned = self.base.updated(self.saved_overrides())
        self.mode_options = ["OFF", "PASSIVE", "SHADOW"]
        if config.mode not in self.mode_options:
            self.mode_options.append(config.mode)
        selected = db.execute("SELECT value FROM settings WHERE key='operating_mode'").fetchone()
        mode = selected[0] if selected else config.mode
        self.config = self.operating_config(commissioned, mode if mode in self.mode_options else "OFF")
        self.serving = False
        self.commands = Commands(db, self.config, clock)
        from .community_wywo import purge_unlisted
        purge_unlisted(self.commands.wywo, self.base)
        self.diag = Diagnostics(
            db,
            persistence_windows=config.persistence_windows,
            marker_days=config.marker_days,
        )
        self.governor = Governor(db, self.config, self.commands, clock)
        self.chat = None
        self.commands.on_leave = self.forget_user
        self.model = Interpreter(self.config.ai and self.config.mode != "OFF", model_id=self.config.model_id)
        self.latest = {}
        self.station = StationServices()
        self.linktest = None
        self.live_linktest = None
        self.linktest_model = None
        self.demand_guard = None
        # A link-test formatter of the visitors' own (mesh_edge/visitors.py), so that what a
        # visitor is told and how often never touches the approved handset's rations.
        self.visitor_linktest = None
        if linktest_settings is not None and config.visitors in ("shadow", "named", "open"):
            from .linktest import LinkTest
            self.visitor_linktest = LinkTest(**(linktest_settings | {"bot_name": config.pilot_companion_name}))
        self.linktest_channel = bool(config.linktest_live == "#bot" and db.execute(
            "SELECT 1 FROM settings WHERE key='linktest_stage' AND value='#bot'").fetchone())
        if linktest_settings is not None:
            from .linktest_shadow import Shadow, station_facts
            self.linktest = Shadow(db, linktest_settings, users=config.users,
                                   station_key=config.pilot_companion_key, clock=clock, facts=station_facts)
            if config.linktest_live:
                from .chat import Chat, ChatModel
                from .linktest_live import LiveLinkTest
                from .linktest_model import DemandGuard, LocalLinkModel
                from .topic_shadow import TopicShadow
                self.demand_guard = DemandGuard()
                # The model is in memory only while someone chats (mesh_edge/chat.py). Asking it
                # for the topic of a question from a handset with chat off would have it loaded,
                # so it is not asked: such a question gets the pointer.
                self.linktest_model = LocalLinkModel(enabled=False, model_lock=self.model.busy)
                # Chat is offered while the operator has the model switched on. Each person
                # still turns it on for themselves with CHAT ON. Only the running service has
                # the model loaded and unloaded.
                from . import features
                self.chat = Chat(db, ChatModel(config.model_id, model_lock=self.model.busy,
                                               live=lambda: self.serving),
                                 available=lambda: bool(self.config.ai and self.config.linktest_live), stamp=clock)
                self.commands.chatting = self.chat.on
                self.live_linktest = LiveLinkTest(self.linktest, config, linktest_settings,
                                                  self.linktest_model, self.linktest_headroom,
                                                  answers=self.question_answers(),
                                                  reference=lambda: self.config.snr_reference,
                                                  chat=self.chat,
                                                  pair_command=self.pair_command,
                                                  usage=self.usage_reply,
                                                  topic_shadow=TopicShadow(self.chat.available),
                                                  welcome=lambda: (self.commands.tour_intro()
                                                                   if self.governor.welcome_owed() else None),
                                                  # The station's own answer to a question about what
                                                  # it offers. Only command replies are described, so
                                                  # only while the operator has them switched on.
                                                  describe=lambda question, previous, topic=None: (
                                                      features.describe(question, self.config, previous, topic=topic)
                                                      if self.config.live_commands else ((), "")))
        elif config.linktest_live:
            raise ValueError("live link tests need the commissioned link-test settings")
        self.pilot = self.make_pilot(self.config)
        self.error = None
        self.maintained = None
        self.analysis = None
        self.analyzed = {}
        self.finding_id = None
        self.finding_revision = None
        self.interpretation = None
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="edge-analysis")

    def forget_user(self, key):
        """Called inside the transaction that deletes a person's data."""
        self.governor.forget(key)
        if key in self.config.users and self.pilot and self.pilot.visitors is not None:
            # LEAVE cascades to saved pairs. Also cancel invitations and unconfirmed
            # offers so registering again cannot bring back the old permission.
            self.pilot.visitors.revoke_wywo(key)
        if self.chat is not None:
            self.chat.forget(key)
        if self.live_linktest is not None:
            self.live_linktest.forget(key)

    def operating_config(self, commissioned, mode):
        """Derive a runtime view from the already validated station policy."""
        if mode == commissioned.mode:
            return commissioned
        if mode not in {"OFF", "PASSIVE", "SHADOW"}:
            raise ValueError("mode requires separate station commissioning")
        view = copy.copy(commissioned)
        view.mode = mode
        view.live_help = view.live_commands = view.allow_manual_advert = False
        view.linktest_live = None
        view.trial_channel = None
        view.visitors, view.visitor_keys, view.visitor_review = "off", (), ""
        view.visitor_wywo = False
        return view

    def saved_overrides(self):
        row = self.db.execute("SELECT value FROM settings WHERE key='overrides'").fetchone()
        stored = json.loads(row[0]) if row else {}
        changes = {name: stored[name] for name in EDITABLE if name in stored}
        # A root commissioning change may have narrowed the scope since this
        # user-owned database was written. The station policy always wins.
        if self.base.live_commands and "channels" in changes:
            changes["channels"] = [channel for channel in changes["channels"] if channel in self.base.channels]
        return changes

    def make_pilot(self, config, *, channel=None):
        if self.base.visitors in ("off", "count", "shadow"):
            # Nothing about a visitor outlives the stages that answer (mesh_edge/visitors.py).
            # Read from the commissioned stage, not from the operating mode: a station that
            # is switched to a passive mode and back keeps its records, and with them the
            # limits they are counted from.
            from .visitors import purge
            purge(self.db, self.clock())
        if config.live_help:
            extra = {"linktest_shadow": self.linktest.native} if self.linktest else {}
            if config.linktest_live and self.live_linktest:
                extra = {"linktest_live": self.live_linktest.answer,
                         "linktest_admitted": self.live_linktest.admitted,
                         "linktest_channel": self.linktest_channel if channel is None else channel}
            if config.visitors != "off" and self.visitor_linktest is not None and self.linktest is not None:
                # Station facts only: no key is given, so nothing kept about a person is read.
                extra["visitors"] = {"linktest": self.visitor_linktest,
                                     "chat": self.chat if config.visitors in ("open", "named") else None,
                                     "context": lambda ts: self.linktest.context(ts),
                                     "reference": lambda: self.config.snr_reference}
            return create_session(config, self.governor, station_channels=self.base.channels,
                                  mesh_summary=lambda: mesh_report(self.diag.summary(now=self.clock())),
                                  **extra)
        return None

    def pair_command(self, event):
        """Use the current pilot after a mode change or a new connection."""
        from .linktest_live import PAIR_UNAVAILABLE

        pilot = self.pilot
        if (not self.config.live_commands or not self.config.visitor_wywo
                or pilot is None or pilot.visitors is None):
            return PAIR_UNAVAILABLE
        if not pilot.responder.armed() or not pilot.transport.accepts_linktest(event):
            return None
        if not pilot.visitors.wywo_ready():
            return PAIR_UNAVAILABLE
        return pilot._visitors(pilot.visitors.pair_command, event)

    def question_answers(self):
        """What the other services say when a plain-word DM question is about their subject.

        Each is the same text its command gives, read at the moment of asking. A
        feature that is switched off gives nothing, and the question is then not placed.
        """
        def on(feature):
            return bool(getattr(self.config, feature))

        return {
            "mesh": lambda key, obs: pack(mesh_report(self.diag.summary(now=self.clock()))) if on("meshdiag") else "",
            "history": lambda key, obs: pack(self.commands.link.history(key, self.clock())) if on("linkiq") else "",
            "advice": lambda key, obs: pack(self.commands.link.advice(key, obs)) if on("linkiq") else "",
            # Held replies are never read out from a question. It is told how many wait, and
            # the command that reads them. A question about the service is told what it is.
            "messages": lambda key, obs: self.commands.held_summary(key) if on("wywo") else "",
            "about_messages": lambda key, obs: self.about_wywo() if on("wywo") else "",
        }

    def usage_reply(self, question):
        """The approved handset's question about who used the station, answered from counts, or None.

        Runs on the session thread, which owns the database. The direct count is the archive's
        latest reading, and is not told once it is more than 15 minutes old.
        """
        from . import usage

        parts = usage.asks(question)
        if not parts:
            return None
        now = self.clock()
        direct = None
        latest = self.latest
        if (self.config.meshdiag and isinstance(latest.get("timestamp"), (int, float))
                and 0 <= now - latest["timestamp"] <= 900):
            value = latest.get("values", {}).get("direct_companions")
            direct = value if type(value) is int and value >= 0 else None
        dm = usage.dm_counts(self.db, now, self.config.visitors) if "dm" in parts else None
        return usage.reply(parts, name=self.config.pilot_companion_name, dm=dm, direct=direct)

    def about_wywo(self):
        """What the held-replies service is, for "what is WYWO?": its name in full, then its help line."""
        from . import features
        # 120 bytes: the room a command reply has, which this answer is held to.
        return ((features.fact("wywo", self.config, 120) if self.config.live_commands else "")
                or self.commands.wywo_help())

    def linktest_headroom(self):
        if self.config.ai and self.demand_guard is not None:
            return self.demand_guard.latest
        return Headroom()

    def set_linktest_stage(self, stage):
        if self.config.linktest_live != "#bot" or not self.pilot or stage not in ("dm", "#bot"):
            raise ValueError("channel operation requires station commissioning")
        channel = stage == "#bot"
        if channel != self.linktest_channel:
            if self.db.execute("SELECT 1 FROM delivery_transactions WHERE state='IN_FLIGHT'").fetchone():
                raise ValueError("wait for the outstanding service delivery")
            replacement = self.make_pilot(self.config, channel=channel)
            self.pilot.close()
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO settings VALUES('linktest_stage',?)", (stage,))
                self.db.execute("DELETE FROM settings WHERE key='linktest_boot_approval'")
            self.linktest_channel = channel
            self.pilot = replacement
            if self.serving:
                self.pilot.thread.start()
        return {"scope": stage}

    @property
    def linktest_stage(self):
        if self.config.linktest_live:
            return "#bot" if self.linktest_channel else "dm"
        return None

    def boot_arm(self, *, remember=False):
        from dataclasses import asdict
        if not self.pilot or not self.config.linktest_live:
            return {"armed": False}
        status = self.pilot.status()
        if (status.get("connected") is not True or status.get("stream_error")
                or status.get("linktest_live_negotiated") is not True
                or status.get("linktest_channel_negotiated") is not self.linktest_channel):
            raise ValueError("Selected link-test scope has not negotiated")
        # The grant is local to these exact station permissions and identity pair.
        commissioning = asdict(self.base)
        if not self.base.visitor_wywo:
            # Preserve earlier grants only when the commissioned audience is unchanged.
            del commissioning["visitor_wywo"]
        elif status.get("visitors", {}).get("wywo_negotiated") is not True:
            raise ValueError("Community WYWO has not negotiated")
        if not self.linktest_channel:
            # Older approvals were exclusively for #bot. Keep their fingerprint
            # and distinguish DM-only operation even on a #bot-capable station.
            commissioning["linktest_stage"] = "dm"
        if self.base.dm_cooldown_seconds is None:
            # Inheritance preserves the scope of grants made before this option existed.
            del commissioning["dm_cooldown_seconds"]
        if self.base.visitors == "off":
            # The same for answering other people: a station with no stage keeps the grant it
            # had before that option existed. Commissioning a stage ends the grant.
            for name in ("visitors", "visitor_keys", "visitor_review", "visitor_limits"):
                del commissioning[name]
        policy = json.dumps(commissioning, sort_keys=True, separators=(",", ":")).encode()
        proof = hashlib.sha256(policy).hexdigest()
        if remember:
            self.pilot.responder.arm()
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO settings VALUES('linktest_boot_approval',?)", (proof,))
        else:
            allowed = self.db.execute("""SELECT 1 FROM settings a JOIN settings k
                ON k.key='tx_kill' AND k.value='false'
                WHERE a.key='linktest_boot_approval' AND a.value=?""", (proof,)).fetchone()
            if allowed:
                self.pilot.responder.arm()
        return {"armed": self.pilot.responder.armed()}

    def forget_visitor(self, key):
        """The operator's deletion of a person reaches what is kept about them as a visitor."""
        desk = self.pilot.visitors if self.pilot else None
        if desk is not None:
            self.pilot._visitors(desk.forget, key)
        else:
            from .visitors import forget
            forget(self.db, key)

    def discard_linktest_for(self, key):
        # The governor's held reply goes inside the deleting transaction. This is the other
        # place a reply waits: a link-test answer built on arrival and not yet handed over.
        if self.pilot:
            self.pilot.discard_linktest_for(key)

    def apply_config(self, config):
        self.config = self.commands.config = self.commands.wywo.config = (
            self.commands.link.config
        ) = self.governor.config = config
        self.model.enabled = config.ai and config.mode != "OFF"
        if not self.model.enabled:
            if self.pilot and self.pilot.visitors:
                self.pilot.visitors.stop_chats()
            self.model.guard.paused = True
            self.finding_id = self.interpretation = None
            if self.analysis:
                self.analysis.cancel()
                self.analysis = None

    def set_mode(self, mode):
        if mode not in self.mode_options:
            raise ValueError("mode requires separate station commissioning")
        if mode == self.config.mode:
            return {"mode": mode, "changed": False}
        commissioned = self.base.updated(self.saved_overrides())
        config = self.operating_config(commissioned, mode)
        # Constructing a subscriber performs no network I/O. Fail before
        # committing a change if a commissioned live credential is unavailable.
        replacement = self.make_pilot(config)
        self.governor.kill()
        if self.pilot:
            self.pilot.close()
            self.pilot = None
        with self.db:
            self.db.execute("DELETE FROM pending_consent")
            if mode == self.base.mode:
                self.db.execute("DELETE FROM settings WHERE key='operating_mode'")
            else:
                self.db.execute("INSERT OR REPLACE INTO settings VALUES('operating_mode',?)", (mode,))
        self.apply_config(config)
        self.pilot = replacement
        if self.pilot and self.serving:
            self.pilot.thread.start()
        return {"mode": mode, "changed": True, "tx_killed": True}

    def analyze(self, sample):
        if not self.config.ai:
            return
        categories = {
            "noise_floor_dbm": "noise",
            "direct_snr_db": "signal",
            "queue_depth": "queue",
            "router_queue_depth": "router_queue",
            "rx_packets_per_min": "traffic",
            "duplicate_rx_per_min": "traffic",
            "archive_duplicate_rx_per_min": "traffic",
            "mem_available_mib": "memory",
            "memory_psi_some_pct": "memory",
            "cpu_temp_c": "temperature",
        }
        summary = self.diag.summary(now=self.clock())
        values = sample["values"]

        def fresh_metric(name):
            item = summary["metrics"].get(name, {})
            age = item.get("age_seconds")
            return item.get("value") if age is not None and 0 <= age <= 60 else None

        tx = fresh_metric("tx_airtime_pct")
        traffic = fresh_metric("rx_packets_per_min")
        burst = any(f["metric"] == "rx_packets_per_min" for f in summary["findings"])
        pressure = values.get("memory_psi_some_pct")
        headroom = Headroom(
            values.get("mem_available_mib"),
            tx is not None and tx < self.config.busy_tx_pct and traffic is not None and not burst,
            values.get("thermal_throttled") == 0 and values.get("cpu_cooling_state", 0) == 0,
            type(pressure) in (int, float) and 0 <= pressure < 1,
            values.get("power_ok") is True,
        )
        if self.demand_guard is not None:
            self.demand_guard.sample(values, tx_pct=tx, rx_rate=traffic, burst=burst,
                                     busy_pct=self.config.busy_tx_pct)
        if self.chat is not None and not self.chat.ready():
            # The model is in memory only while someone chats, and a finding is no reason to
            # have it loaded. It ranks the checks only at a moment when a chat question would
            # be put to it: loaded, and the board with room for an answer (mesh_edge/chat.py).
            # With no headroom the guard refuses, and code names the checks.
            headroom = Headroom()
        allowed = self.model.guard.allows(headroom)
        if self.analysis:
            if not self.analysis.done():
                return
            if self.finding_id is not None:
                self.interpretation = {
                    "finding_id": self.finding_id, "last_observed": self.finding_revision,
                    **self.analysis.result(),
                }
            self.analysis = None
        for finding in summary["findings"]:
            identifier = (finding["finding_id"], finding["last_observed"])
            category = categories.get(finding["metric"])
            if (
                category is None
                or self.analyzed.get(identifier[0]) == identifier[1]
                or finding["baseline"] is None
            ):
                continue
            self.finding_id, self.finding_revision = identifier
            self.analyzed = {k: v for k, v in self.analyzed.items() if v >= self.clock() - 600}
            self.analyzed[identifier[0]] = identifier[1]
            args = (
                category,
                finding["baseline"],
                finding["current_measurement"],
                finding["sample_count"],
                headroom,
            )
            if allowed:
                self.analysis = self.worker.submit(self.model.explain, *args)
            else:
                # No submission or model connection while guarded.
                self.interpretation = {
                    "finding_id": self.finding_id, "last_observed": self.finding_revision,
                    **self.model.explain(*args),
                }
            break

    def tick(self):
        if self.pilot:
            self.pilot.drain_receipts()
        # Expiry and deletion remain available even if feature processing is stopped.
        self.commands.prune()
        self.governor.prune()
        if self.chat is not None:
            # Fifteen minutes after the last chat request the model leaves memory (mesh_edge/chat.py).
            self.chat.idle()
        if self.pilot and self.pilot.visitors is not None:
            # Expiry of what is kept about visitors: 24 hours, and 30 days for the welcome.
            self.pilot._visitors(self.pilot.visitors.prune)
        elif self.base.visitors in ("named", "open"):
            # The same while the operating mode keeps the desk away.
            from .visitors import expire
            expire(self.db, self.clock())
        now = self.clock()
        if self.linktest:
            self.linktest.maintain()
            if self.config.mode in {"SHADOW", "PILOT", "ENABLED"}:
                from .archive_export import read_linktest
                try:
                    batch = read_linktest()
                    if self.live_linktest and self.config.linktest_live:
                        batch["events"] = []  # native stream owns live requests
                    self.linktest.archive(batch)
                    self.linktest.archive_error = None
                except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
                    self.linktest.archive_error = type(exc).__name__
        if (self.config.mode == "OFF" or not self.config.meshdiag) and (
            self.maintained is None or not 0 <= now - self.maintained < 300
        ):
            with self.db:
                self.diag.prune(now)
            self.maintained = now
        if self.config.mode != "OFF" and self.config.meshdiag:
            sample = telemetry.sample()
            self.station.sample(sample, model=self.config.ai)
            if sample.get("availability", {}).get("archive") != "available":
                try:
                    observed = read_snapshot()
                except (OSError, ValueError):
                    pass
                else:
                    for field in ("sources", "values", "observed_at"):
                        sample.setdefault(field, {}).update(observed.get(field, {}))
                    sample["timestamp"] = max(observed["timestamp"], sample["timestamp"])
                    sample.update(packets=observed["packets"], packet_source="openhop_archive")
                    if "topology" in observed:
                        sample["topology"] = observed["topology"]
                    sample["availability"]["archive"] = "metadata exporter"
            self.diag.ingest(sample)
            self.latest = {
                k: v for k, v in sample.items() if k in {"timestamp", "values", "availability"}
            }
            self.analyze(sample)
            self.error = None

    def status(self):
        cfg = self.config
        sums = self.commands.aggregates()
        now = self.clock()
        attempts = {
            row["live"]: row
            for row in self.db.execute(
                """SELECT (r.token IS NOT NULL OR a.token IS NOT NULL OR c.token IS NOT NULL) AS live, count(*) AS attempts,
                          count(a.token) AS adverts, sum(t.estimated_ms) AS estimated_ms
                   FROM delivery_transactions t LEFT JOIN live_help_receipts r USING(token)
                   LEFT JOIN manual_advert_receipts a USING(token) LEFT JOIN linktest_channel_receipts c USING(token)
                   WHERE t.created > ? AND t.created <= ? GROUP BY live""",
                (now - 86400, now),
            )
        }
        live = attempts.get(1, {"attempts": 0, "estimated_ms": 0, "adverts": 0})
        simulated = attempts.get(0, {"attempts": 0, "estimated_ms": 0})
        pilot = self.pilot.status() if self.pilot else {}
        return {
            "mode": cfg.mode,
            "mode_options": self.mode_options,
            "features": {k: getattr(cfg, k) for k in ("meshdiag", "wywo", "linkiq", "ai")},
            "transport": {
                "companion": self.config.pilot_companion_name
                if pilot.get("connected")
                else "disconnected",
                "station_services": self.station.latest,
                "live_tx": bool(pilot.get("connected") and pilot.get("armed")),
                "help_pilot": pilot,
                "last_error": self.error,
            },
            "rf": {
                "tx_killed": self.governor.killed(),
                "reply_budget": self.governor.reply_budget(),
                "live_responses_24h": live["attempts"] - live["adverts"],
                "manual_adverts_24h": live["adverts"],
                "day_estimated_live_ms": live["estimated_ms"],
                "simulated_attempts_24h": simulated["attempts"],
                "estimated_simulated_ms": simulated["estimated_ms"],
                "actual_edge_tx_ms": None if live["attempts"] else 0,
                "max_global_24h": cfg.global_per_day,
                "max_global_10min": cfg.global_per_10m,
                "max_user_10min": cfg.user_per_10m,
                "user_cooldown_seconds": cfg.cooldown_seconds,
                "dm_cooldown_seconds": cfg.effective_dm_cooldown,
                "editable_limits": {
                    name: getattr(cfg, name) for name in
                    ("cooldown_seconds", "dm_cooldown_seconds", "user_per_10m", "global_per_10m", "global_per_day")
                },
                "busy_tx_pct": cfg.busy_tx_pct,
                "airtime_budget_ms": cfg.airtime_budget_ms,
                "learned_route_required": True,
                "manual_advert": "operator only" if cfg.allow_manual_advert else "disabled by station policy",
                "manual_advert_available": bool(cfg.allow_manual_advert and pilot.get("connected") and pilot.get("armed")),
                "outcomes": dict(
                    self.db.execute(
                        "SELECT state,count(*) FROM delivery_transactions GROUP BY state"
                    )
                ),
                "suppressed": dict(self.db.execute("SELECT reason,n FROM suppression_counts")),
            },
            "wywo": {k: v for k, v in sums.items() if not k.startswith("link_")},
            "linkiq": {k: v for k, v in sums.items() if k.startswith("link_")}
            | {"snr_reference": cfg.snr_reference, "rx_profile": pilot.get("rx_profile")},
            "resources": {
                "model": cfg.model_id,
                "ai_enabled": cfg.ai,
                "ai_configurable": "ai" in EDITABLE,
                "model_unit": self.station.latest.get("g3-llm.service"),
                "model_available": self.station.model_available,
                "missing_inference_guards": [
                    name
                    for name in ("thermal_throttled", "memory_psi_some_pct", "power_ok")
                    if name not in self.latest.get("values", {})
                ]
                if cfg.ai
                else [],
                "resource_guard": "paused" if self.model.guard.paused else "ready",
                "queue_depth": 0,
                "inference_active": self.model.busy.locked(),
                "interpretation": self.interpretation,
                "latency_seconds": self.model.latency,
                "skipped": self.model.skipped,
                "deterministic_fallback": True,
                **{
                    k: v
                    for k, v in self.latest.get("values", {}).items()
                    if k in {"cpu_load", "cpu_temp_c", "mem_available_mib", "swap_used_mib"}
                },
            },
            "privacy": {
                "channels": cfg.channels,
                "trial_channel": cfg.trial_channel,
                "hold_policy": cfg.hold_policy,
                "retention_hours": cfg.retention_hours,
                "link_hours": cfg.link_hours,
            },
            "diagnostics": self.diag.summary(),
            "availability": self.latest.get("availability", {}),
        }

    def admin(self, op, args):
        if not isinstance(args, dict):
            raise ValueError("invalid arguments")
        if op == "status":
            return self.status()
        if op == "reset_reply_budget" and not args:
            return self.governor.reset_reply_budget()
        if op == "linktest_status":
            if self.live_linktest and self.pilot:
                p = self.pilot.status()
                return {"mode": "live" if p.get("armed") and p.get("linktest_live_negotiated") else "standby",
                        "scope": self.linktest_stage,
                        "archive_error": self.linktest.archive_error,
                        "local_model": self.linktest_model.status(),
                        "tfidf_shadow": self.live_linktest.topic_shadow.status(),
                        "chat": self.chat.status(),
                        "pilot": p}
            return self.linktest.status() if self.linktest else {"mode": "off"}
        if op == "linktest_stage" and set(args) == {"stage"}:
            return self.set_linktest_stage(args["stage"])
        if op in ("remember_boot_arm", "restore_boot_arm") and not args:
            return self.boot_arm(remember=op == "remember_boot_arm")
        if op == "linktest_history" and self.linktest:
            key = args.get("public_key")
            if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
                raise ValueError("full public key required")
            with self.db:
                if args.get("operation") == "delete":
                    # A reply still waiting for this person may quote the history deleted here.
                    self.governor.discard_reply_for(key)
                    self.linktest.store.revoke(key)
                elif (args.get("operation") == "enable" and args.get("participant_consented") is True
                      and key in self.config.users and self.config.mode in {"SHADOW", "PILOT", "ENABLED"}):
                    self.linktest.store.opt_in(key, self.clock())
                else:
                    raise ValueError("approved participant consent required")
            if args["operation"] == "delete":
                self.discard_linktest_for(key)
            return {"history": "enabled" if args["operation"] == "enable" else "deleted"}
        if op == "pilot_status":
            return {
                "mode": self.config.mode,
                "enabled": bool(self.pilot),
                "killed": self.governor.killed(),
                "linktest_stage": self.linktest_stage,
                **(self.pilot.status() if self.pilot else {}),
            }
        if op == "visitors":
            # The operator's view of people the station has not approved, and the switch
            # that stops answering them without an install. `kill` still stops everything.
            desk = self.pilot.visitors if self.pilot else None
            operation = args.get("operation")
            if operation == "status" and set(args) == {"operation"}:
                return desk.status() if desk is not None else {"stage": "off"}
            if desk is None:
                raise ValueError("visitors are not commissioned")
            if operation in ("pause", "resume") and set(args) == {"operation"}:
                return desk.pause(operation == "pause")
            if operation == "limit" and set(args) == {"operation", "name", "value"}:
                limits = dict(self.config.visitor_limits or {})
                limits[args["name"]] = args["value"]
                self.admin("configure", {"visitor_limits": limits})
                return {"limits": desk.status()["limits"]}
            raise ValueError("unknown visitor operation")
        if op == "set_mode" and set(args) == {"mode"}:
            return self.set_mode(args["mode"])
        if op == "arm_help" and self.pilot and self.pilot.connected:
            self.pilot.responder.arm()
            return {"armed": self.pilot.responder.armed()}
        if op == "kill":
            self.governor.kill()
            return {"tx_killed": True}
        if (op == "manual_advert" and self.pilot and self.pilot.connected
                and type(args.get("flood", False)) is bool):
            # Zero-hop reaches direct neighbors. A flood asks the mesh to repeat it.
            return {"decision": self.governor.manual_advert(
                self.config.pilot_companion_key, self.pilot.transport, args.get("request_id"),
                flood=args.get("flood", False),
            )}
        if op == "delete_user":
            self.commands.delete_user(args["public_key"])
            self.discard_linktest_for(args["public_key"])
            self.forget_visitor(args["public_key"])
            return {"deleted": True}
        if op == "revoke_feature":
            key, feature = args["public_key"], args["feature"]
            if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
                raise ValueError("full public key required")
            if feature not in ("wywo", "linkiq"):
                raise ValueError("unknown consent")
            with self.commands.atomic():
                # A reply still waiting to be said to this person may quote what is revoked here.
                self.governor.discard_reply_for(key)
                if feature == "wywo":
                    self.commands.wywo.leave(key)
                    if self.pilot and self.pilot.visitors is not None:
                        self.pilot.visitors.revoke_wywo(key)
                else:
                    self.commands.link.disable(key)
                self.db.execute(
                    "DELETE FROM pending_consent WHERE public_key=? AND feature=?", (key, feature)
                )
            self.discard_linktest_for(key)
            return {"deleted": True}
        if op == "configure" and args and set(args) <= EDITABLE:
            changes = self.saved_overrides() | args
            config = self.base.updated(changes)
            if self.base.live_commands and not set(config.channels).issubset(self.base.channels):
                raise ValueError("channel requires explicit station policy approval")
            with self.db:
                self.db.execute(
                    "INSERT OR REPLACE INTO settings VALUES('overrides',?)",
                    (json.dumps(changes),),
                )
            self.apply_config(self.operating_config(config, self.config.mode))
            self.commands.prune()
            return {"saved": True}
        if op == "purge_metrics":
            self.diag.purge()
            return {"purged": True}
        if op == "markers":
            return self.diag.markers()
        if op == "mark":
            return self.diag.mark(args["description"], args.get("fingerprint", ""))
        if op in {"compare", "series", "series_sources"}:
            hours = args.get("hours", 1)
            if type(hours) is not int or hours not in (1, 24, 168, 720):
                raise ValueError("unsupported time window")
            if op == "compare":
                return self.diag.compare(args["marker_id"], hours=hours)
            if op == "series_sources":
                return self.diag.series_sources(args["metric"], hours)
            source = args.get("source")
            if source is None:
                sources = self.diag.series_sources(args["metric"], hours)["sources"]
                if len(sources) > 1:
                    raise ValueError("select one series source")
                if not sources:
                    return []
                source = sources[0]
            return self.diag.series(args["metric"], hours, source=source)
        raise ValueError("unknown operation")


def handle(conn, platform):
    conn.settimeout(1)
    if peer_uid(conn) != os.getuid():
        conn.sendall(b'{"ok":false,"error":"unauthorized"}\n')
        return
    with conn.makefile("rb") as stream:
        raw = stream.readline(8193)
    try:
        if len(raw) > 8192 or not raw.endswith(b"\n"):
            raise ValueError("invalid framing")
        request = json.loads(raw)
        result = platform.admin(request["op"], request.get("args", {}))
        response = {"ok": True, "result": result}
        data = json.dumps(response, allow_nan=False).encode()
    except (ValueError, TypeError, KeyError, OverflowError, sqlite3.Error):
        data = b'{"ok":false,"error":"request rejected"}'
    conn.sendall(data + b"\n")


def serve(platform, socket_path):
    path = Path(socket_path)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = path.parent.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("private IPC directory required")
    with (
        (path.parent / "service.lock").open("a") as lock,
        socket.socket(socket.AF_UNIX) as sock,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists():
            if not stat.S_ISSOCK(path.lstat().st_mode):
                raise ValueError("non-socket at IPC path")
            path.unlink()
        sock.bind(str(path))
        path.chmod(0o600)
        sock.listen(4)
        platform.serving = True
        if platform.pilot:
            platform.pilot.thread.start()
        due = time.monotonic()
        try:
            while True:
                if time.monotonic() >= due:
                    try:
                        platform.tick()
                    except (sqlite3.Error, ValueError, OSError) as exc:
                        platform.db.rollback()
                        platform.error = type(exc).__name__
                    due = time.monotonic() + platform.config.interval
                timeout = max(0.01, due - time.monotonic())
                if platform.pilot:
                    # One bad request must not stop the service: a restart comes
                    # back disarmed and silent until an operator re-arms it.
                    try:
                        platform.pilot.drain()
                    except (sqlite3.Error, ValueError, OSError) as exc:
                        platform.db.rollback()
                        platform.error = type(exc).__name__
                    timeout = min(timeout, 0.2)
                sock.settimeout(timeout)
                try:
                    conn, _ = sock.accept()
                    with conn:
                        handle(conn, platform)
                except (TimeoutError, BrokenPipeError, ConnectionResetError):
                    continue
        finally:
            platform.serving = False
            if platform.pilot:
                platform.pilot.close()
            if platform.linktest_model:
                platform.linktest_model.close()
            if platform.chat:
                platform.chat.close()
            platform.worker.shutdown(wait=False, cancel_futures=True)
            path.unlink(missing_ok=True)
