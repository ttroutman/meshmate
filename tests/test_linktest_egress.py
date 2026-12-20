"""Live link tests using authenticated fixture frames, memory-only SQLite and a fake HTTP boundary."""

import json
import tempfile
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import Mock, patch

from mesh_edge.commands import Commands
from mesh_edge.config import Config
from mesh_edge.governor import Governor
from mesh_edge.live_help import (
    ACK_WINDOW, FLOODS_ALL, LiveHelp, mark_reply_flood, flood_fallback_id, reply_flood_allowed, release_reply_flood,
)
from mesh_edge.live_openhop import BOT_REPLY, DIRECTED, OpenHopPilot
from mesh_edge.pilot import PilotSession
from mesh_edge.storage import connect


STATION, PEER = "c1" * 32, "ac" * 32


class LinkTestEgress(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())
        self.tick = 10.0
        self.sequence = 0
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = Config(mode="PILOT", live_help=True, live_commands=True, linktest_live="#bot", operator_approved=True,
                          pilot_companion_name="Console", pilot_companion_key=STATION, users={PEER: "Tester"})
        self.path = Path(self.temp.name) / "edge.sqlite"
        self.calls = []
        self.before_result = None
        self.boot()
        for target, values in (("mesh_edge.live_openhop.time.time", {"side_effect": lambda: self.now}),
                               ("mesh_edge.live_openhop.time.monotonic", {"side_effect": lambda: self.tick}),
                               ("mesh_edge.live_openhop._resources_ok", {"return_value": True})):
            mock = patch(target, **values)
            mock.start()
            self.addCleanup(mock.stop)

    def boot(self, scope="#bot"):
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        self.g = Governor(self.db, self.cfg, Commands(self.db, self.cfg, lambda: self.now), lambda: self.now)
        self.g.arm_help(STATION)
        self.transport = OpenHopPilot("/never/read", "Console", STATION, PEER,
                                      live_commands=True, linktest_live=scope)
        self.transport._post = self.post
        self.transport._event({"type":"connected", "public_key":PEER, "recipient_key":STATION,
                               "verified_channels":[], "linktest_live":scope})
        self.transport._last_event = self.tick

    def post(self, body, endpoint=DIRECTED):
        self.calls.append((endpoint, body.copy()))
        if endpoint == BOT_REPLY:
            response = dict(channel="#bot", sender_public_key=STATION, request_id=body["request_id"],
                            is_flood=True, wire_bytes=46)
        else:
            response = dict(sender_public_key=STATION, recipient_public_key=PEER, is_flood=False,
                            expected_ack=self.now)
        if self.before_result:
            self.before_result(body)
        return dict(**response, sent=body["operation"] == "send", queue_clear=True,
                    estimated_ms=315.5, local_tx_pct=0.1, observed_at=self.now, quote_token="2a"*16)

    def raw(self, via="channel", verb="LLM PING", sender="Sample", **extra):
        self.sequence += 1
        ident = f"{self.sequence:064x}"
        binding = dict(request_id=ident, packet_id=ident, reception_id="ab"*16)
        obs = dict(**binding, verified=True, source="sx1262_rx", route="relayed", hops=1,
                   path_hashes=["ab"], snr_db=-4)
        event = dict(**binding, recipient_key=STATION, type="linktest_live", via=via, text=verb,
                     received_at=self.now, observation=obs)
        if via == "channel":
            event.update(channel="#bot", public_channel=True, sender=sender)
        else:
            event.update(verified=True, public_key=PEER)
            obs["public_key"] = PEER
        return event | extra

    def send(self, event, text="@[Sample] Pong"):
        return self.g.send_linktest(event, STATION, self.transport, text)

    def advance(self, seconds):
        self.now += seconds
        self.tick += seconds
        self.transport._last_event = self.tick

    def ping(self, *, refusal=None, timeout_ms=5000, verb="LLM PING", pending=0):
        self.cfg.dm_cooldown_seconds = 0
        event = self.transport._event(self.raw("dm", verb))
        fallback = flood_fallback_id(event["request_id"])
        said, waits = [], [pending]

        def post(body, endpoint=DIRECTED):
            self.assertEqual(endpoint, DIRECTED)
            self.assertNotIn("flood_fallback", body)
            reply = self.post(body, endpoint)
            if body["request_id"] == fallback:
                # The flood carries the words of the directed reply, and after a handoff its timestamp.
                self.assertEqual(body["text"], said[-1][0])
                if not refusal:
                    self.assertEqual(body["timestamp"], said[-1][1])
                if waits[0]:
                    waits[0] -= 1
                    return {"sent": False, "reason": "receipt pending"}
                return reply | {"is_flood": True, "flood_fallback": True}
            self.assertEqual(body["request_id"], event["request_id"])
            said.append((body["text"], body["timestamp"]))
            if refusal:
                return {"sent": False, "reason": refusal}
            return reply | {"timeout_ms": timeout_ms}

        self.transport._post = post
        return event

    def test_private_reply_without_a_route_is_flooded_once_after_the_route_grace(self):
        for verb in ("LLM PING", "LLM PATH"):
            self.calls.clear()
            # The station refuses the first flood quote: the PATH exchange still has its time.
            event = self.ping(refusal="unknown route", verb=verb, pending=1)
            ids = [event["request_id"], flood_fallback_id(event["request_id"])]
            live = LiveHelp(self.g, self.transport, STATION)
            session = PilotSession(self.transport, live, linktest_live=lambda e: "Pong. SNR -4 dB.")
            session.connected, session.generation = True, 1
            session.events.put((1, self.tick, event))
            session.drain()
            self.advance(1)
            session.drain()
            self.assertEqual(session.status()["last_linktest_decision"], "DEFERRED")
            for _ in range(2):
                self.advance(1)
                session.drain()
            self.assertEqual(session.status()["last_linktest_decision"], "IN_FLIGHT")
            # The directed quote is tried first each time, and the flood says the same words.
            self.assertEqual([(b["operation"], ids.index(b["request_id"])) for _, b in self.calls], [
                ("quote", 0), ("quote", 1), ("quote", 0), ("quote", 1), ("send", 1)])
            self.assertEqual({b["text"] for _, b in self.calls}, {"Pong. SNR -4 dB."})
            self.assertIsNone(self.g.deferred)
            self.assertIsNone(self.g.standby)
            self.assertTrue(live.acknowledge(self.now))
            self.assertEqual(session.status()["last_linktest_decision"], "ACKNOWLEDGED")
            self.assertEqual(self.send(event), "duplicate request")
            self.advance(30)
            session.drain()
            self.assertEqual(len(self.calls), 5)
        self.assertEqual(self.g.reply_budget()["used"], 2)
        self.boot()
        # Both floods count for ten minutes, also after a restart.
        self.assertEqual(len(json.loads(self.db.execute(
            "SELECT value FROM settings WHERE key='reply_floods'").fetchone()[0])), 2)
        with self.db:
            for n in range(FLOODS_ALL - 2):
                mark_reply_flood(self.db, self.now, f"other{n}")
        self.assertFalse(reply_flood_allowed(self.db, self.now))
        self.assertTrue(reply_flood_allowed(self.db, self.now + 600))

    def test_private_reply_gets_its_whole_ack_timeout_before_the_same_words_are_flooded(self):
        event = self.ping(timeout_ms=31_000)
        admitted = Mock()
        live = LiveHelp(self.g, self.transport, STATION)
        session = PilotSession(self.transport, live, linktest_live=lambda e: "Pong. SNR -4 dB.",
                               linktest_admitted=admitted)
        session.connected, session.generation = True, 1
        self.before_result = lambda b: self.advance(2) if b["operation"] == "send" else None
        session.events.put((1, self.tick, event))
        session.drain()
        self.advance(1)
        session.drain()
        self.before_result = None
        self.advance(30)
        self.g.prune()
        session.drain()
        self.assertEqual(session.status()["last_linktest_decision"], "IN_FLIGHT")
        self.assertEqual(len(self.calls), 2)
        self.advance(1)
        session.drain()
        self.assertEqual([b["text"] for _, b in self.calls if b["operation"] == "send"],
                         ["Pong. SNR -4 dB."] * 2)
        self.assertEqual(len({b["timestamp"] for _, b in self.calls}), 1)
        admitted.assert_called_once_with(event, "Pong. SNR -4 dB.")
        self.assertTrue(live.acknowledge(self.now))
        self.assertEqual(session.status()["last_linktest_decision"], "ACKNOWLEDGED")
        self.advance(60)
        session.drain()
        self.assertEqual(len(self.calls), 4)
        rows = self.db.execute("SELECT state,estimated_ms FROM delivery_transactions ORDER BY created")
        self.assertEqual([tuple(row) for row in rows], [("UNKNOWN_DELIVERY", 315.5), ("ACKNOWLEDGED", 315.5)])

    def test_matching_ack_even_after_timeout_cancels_a_queued_reply_flood(self):
        for delay in (3, ACK_WINDOW + 1):
            event = self.ping()
            self.assertEqual(self.send(event, "Pong."), "IN_FLIGHT")
            tag = self.now
            self.advance(delay)
            self.g.prune()
            self.assertEqual(LiveHelp(self.g, self.transport, STATION).acknowledge(tag), delay == 3)
            self.advance(ACK_WINDOW)
            self.assertIsNone(self.g.resume())
        self.assertEqual(len(self.calls), 4)
        self.assertTrue(reply_flood_allowed(self.db, self.now))

    def test_flood_fallback_obeys_budget_disconnect_and_change_of_generation(self):
        self.cfg.global_per_day = 1
        self.assertEqual(self.send(self.ping(), "Pong."), "IN_FLIGHT")
        self.advance(ACK_WINDOW + 1)
        self.assertEqual(self.g.resume()[1], "response quota")
        self.assertEqual(len(self.calls), 2)
        self.cfg.global_per_day = 10
        self.assertEqual(self.send(self.ping(refusal="unknown route"), "Pong."), "DEFERRED")
        self.g.kill()
        self.g.arm_help(STATION)
        self.assertEqual(self.g.resume()[1], "kill switch")
        self.assertEqual(self.send(self.ping(refusal="unknown route"), "Pong."), "DEFERRED")
        self.transport._session = object()
        self.assertEqual(self.g.resume()[1], "disconnected before reply")
        self.assertEqual(len(self.calls), 4)
        self.assertTrue(reply_flood_allowed(self.db, self.now))

    def test_other_commands_are_flooded_once_but_never_after_an_uncertain_handoff(self):
        event = self.ping(verb="LLM PATH", refusal="unknown route")
        self.assertEqual(self.send(event, "Path report."), "DEFERRED")
        self.advance(1)
        self.assertEqual(self.g.resume()[1], "IN_FLIGHT")
        fallback = flood_fallback_id(event["request_id"])
        self.assertEqual([(body["request_id"], body["text"]) for _, body in self.calls],
                         [(event["request_id"], "Path report.")] + [(fallback, "Path report.")] * 2)
        self.assertTrue(LiveHelp(self.g, self.transport, STATION).acknowledge(self.now))
        self.advance(ACK_WINDOW + 1)
        self.assertIsNone(self.g.resume())
        self.assertEqual(self.send(self.ping(refusal="unknown contact")), "unknown contact")
        self.assertIsNone(self.g.deferred)
        self.transport.send_directed = Mock(side_effect=TimeoutError())
        self.assertEqual(self.send(self.ping(), "Pong."), "UNKNOWN_DELIVERY")
        self.assertIsNone(self.g.standby)
        self.advance(ACK_WINDOW + 1)
        self.assertIsNone(self.g.resume())
        self.assertEqual(len(self.calls), 5)

    def test_a_refund_takes_only_its_own_flood_out_of_the_rolling_limit(self):
        with self.db:
            for n in range(FLOODS_ALL):
                self.assertTrue(reply_flood_allowed(self.db, self.now + n))
                mark_reply_flood(self.db, self.now + n, f"flood{n}")
            self.assertFalse(reply_flood_allowed(self.db, self.now + 599))
            # The oldest leaves the window by itself, and a clock set back opens nothing.
            self.assertTrue(reply_flood_allowed(self.db, self.now + 600))
            self.assertFalse(reply_flood_allowed(self.db, self.now - 3600))
            self.assertFalse(release_reply_flood(self.db, "another"))
            self.assertFalse(reply_flood_allowed(self.db, self.now + FLOODS_ALL))
            self.assertTrue(release_reply_flood(self.db, "flood3"))
            self.assertFalse(release_reply_flood(self.db, "flood3"))
            self.assertTrue(reply_flood_allowed(self.db, self.now + FLOODS_ALL))
            self.db.execute("UPDATE settings SET value='damaged' WHERE key='reply_floods'")
            self.assertFalse(reply_flood_allowed(self.db, self.now + FLOODS_ALL))

    def test_an_unsent_flood_releases_its_debit_and_prefers_a_new_directed_route(self):
        event = self.ping(refusal="unknown route")
        self.assertEqual(self.send(event, "Pong. SNR -4 dB."), "DEFERRED")
        with patch.object(self.transport, "send_directed", return_value={
            "sent": False, "untransmitted": True, "reason": "quote changed",
        }) as rejected:
            self.assertEqual(self.g.resume()[1], "DEFERRED")
            self.assertTrue(rejected.call_args.kwargs["flood_fallback"])
        self.assertTrue(reply_flood_allowed(self.db, self.now))
        self.assertEqual(self.g.reply_budget()["used"], 0)
        self.transport._post = self.post
        self.advance(1)
        self.assertEqual(self.g.resume()[1], "IN_FLIGHT")
        self.assertEqual(self.calls[-1][1]["request_id"], event["request_id"])
        self.assertEqual(self.calls[-1][1]["text"], "Pong. SNR -4 dB.")
        self.assertTrue(LiveHelp(self.g, self.transport, STATION).acknowledge(self.now))
        self.assertEqual(self.g.reply_budget()["used"], 1)
        self.assertTrue(reply_flood_allowed(self.db, self.now))

    def test_uncertain_flood_stays_counted_even_after_restart_and_a_full_limit_floods_nothing(self):
        self.assertEqual(self.send(self.ping(refusal="unknown route"), "Pong."), "DEFERRED")
        self.transport.send_directed = Mock(return_value={"sent": False, "reason": "quote changed"})
        self.assertEqual(self.g.resume()[1], "UNKNOWN_DELIVERY")
        self.assertIsNone(self.g.deferred)
        token = self.db.execute("SELECT token FROM delivery_transactions").fetchone()[0]
        self.boot()
        self.assertEqual(self.g.reply_budget()["used"], 1)
        floods = json.loads(self.db.execute("SELECT value FROM settings WHERE key='reply_floods'").fetchone()[0])
        self.assertEqual(floods, [[self.now, token]])
        with self.db:
            for n in range(FLOODS_ALL - 1):
                mark_reply_flood(self.db, self.now, f"other{n}")
        self.assertFalse(reply_flood_allowed(self.db, self.now + 599))
        # With the limit full a reply waits for its route and has no flood behind it.
        self.advance(1)
        self.assertEqual(self.send(self.ping(refusal="unknown route"), "Pong."), "DEFERRED")
        self.assertNotIn("flood_fallback", self.g.deferred)
        self.assertEqual(self.send(self.ping(), "Pong."), "IN_FLIGHT")
        self.assertIsNone(self.g.standby)

    def test_recovery_flood_keeps_the_full_ack_window_after_its_own_handoff(self):
        self.assertEqual(self.send(self.ping(), "Pong."), "IN_FLIGHT")
        live = LiveHelp(self.g, self.transport, STATION)
        self.assertFalse(live.acknowledge(self.now, self.now - 1))
        self.advance(ACK_WINDOW)
        tag = self.now
        self.before_result = lambda b: self.advance(2) if b["operation"] == "send" else None
        self.assertEqual(self.g.resume()[1], "IN_FLIGHT")
        self.advance(ACK_WINDOW - 1)
        self.g.prune()
        self.assertTrue(live.acknowledge(tag))
        self.assertEqual(self.g.reply_budget()["used"], 2)

    def test_even_a_silent_new_dm_cancels_the_pending_flood(self):
        event = self.ping()
        live = LiveHelp(self.g, self.transport, STATION)
        session = PilotSession(self.transport, live, linktest_live=lambda e: "Pong." if e is event else None)
        session.connected, session.generation = True, 1
        session.events.put((1, self.tick, event))
        session.drain()
        self.advance(1)
        session.drain()
        self.assertIsNotNone(self.g.standby)
        self.advance(1)
        session.events.put((1, self.tick, self.transport._event(self.raw("dm", "LLM PATH"))))
        session.drain()
        self.advance(ACK_WINDOW)
        session.drain()
        self.assertIsNone(self.g.deferred)
        self.assertIsNone(self.g.standby)
        self.assertEqual(len(self.calls), 2)

    def test_verified_public_request_quotes_exact_address_no_keys_or_ack_history(self):
        event = self.transport._event(self.raw())
        self.assertNotIn("public_key", event)
        self.assertEqual(self.send(event, "@[Someone] Pong"), "ignored")
        self.assertEqual(self.send(event), "SUBMITTED")
        self.assertEqual(self.send(event), "duplicate request")
        self.assertEqual([(ep, b["operation"]) for ep, b in self.calls],
                         [(BOT_REPLY, "quote"), (BOT_REPLY, "send")])
        self.assertEqual(self.calls[0][1]["pub_key"], PEER)
        self.assertEqual(self.calls[0][1]["text"], "@[Sample] Pong")
        key, cost = self.db.execute("SELECT public_key,estimated_ms FROM delivery_transactions").fetchone()
        self.assertTrue(key.startswith("channel:"))
        self.assertNotIn("sample", key)
        self.assertEqual(cost, 315.5)
        self.assertEqual(self.db.execute("SELECT count(*) FROM live_help_receipts").fetchone()[0], 0)
        self.advance(601)
        self.g.prune()
        self.assertEqual(self.db.execute("SELECT public_key FROM delivery_transactions").fetchone()[0],
                         "channel:expired")

    def test_shared_day_quota_and_restart_persistence(self):
        self.cfg.global_per_day = 1
        public = self.transport._event(self.raw())
        self.assertEqual(self.send(public), "SUBMITTED")
        self.advance(601)
        self.boot()
        dm = self.transport._event(self.raw("dm"))
        self.assertEqual(self.send(dm, "Pong"), "response quota")
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.transport.accepts_linktest(public))

    def test_channel_spacing_and_quick_private_link_replies_are_independent(self):
        self.cfg.cooldown_seconds = 60
        self.cfg.dm_cooldown_seconds = 0
        self.assertEqual(self.send(self.transport._event(self.raw())), "SUBMITTED")
        responder = LiveHelp(self.g, self.transport, STATION)
        for verb in ("LLM PING", "LLM PATH"):
            self.advance(1)
            self.assertEqual(self.send(self.transport._event(self.raw("dm", verb)), "Measured"), "IN_FLIGHT")
            self.assertTrue(responder.acknowledge(self.now))
        self.assertEqual(self.send(self.transport._event(self.raw())), "user cooldown")
        self.advance(58)
        self.assertEqual(self.send(self.transport._event(self.raw())), "SUBMITTED")

    def test_daily_reset_preserves_dm_receipt_and_counts_same_second_channel_reply(self):
        self.cfg.global_per_day = 1
        dm = self.transport._event(self.raw("dm"))
        self.assertEqual(self.send(dm, "Pong"), "IN_FLIGHT")
        self.assertTrue(LiveHelp(self.g, self.transport, STATION).acknowledge(self.now))
        full = {"used": 1, "remaining": 0, "limit": 1}
        empty = {"used": 0, "remaining": 1, "limit": 1}
        self.assertEqual(self.g.reply_budget(), full)
        self.assertEqual(self.g.reset_reply_budget(), empty)
        state = self.db.execute(
            "SELECT state FROM delivery_transactions JOIN live_help_receipts USING(token)"
        ).fetchone()
        self.assertEqual(state[0], "ACKNOWLEDGED")

        # A distinct public request can arrive at exactly the reset timestamp.
        self.assertEqual(self.send(self.transport._event(self.raw())), "SUBMITTED")
        self.boot()
        self.assertEqual(self.g.reply_budget(), full)
        self.advance(601)
        self.assertEqual(self.send(self.transport._event(self.raw("dm")), "Pong"), "response quota")
        self.advance(86400)
        self.g.prune()
        self.assertEqual(self.g.reply_budget(), empty)
        self.assertEqual(self.send(self.transport._event(self.raw())), "SUBMITTED")
        self.assertEqual(self.g.reply_budget(), full)

    def test_daily_reset_preserves_short_limits_airtime_and_duplicate_protection(self):
        self.cfg.global_per_day = self.cfg.global_per_10m = 1
        self.cfg.airtime_budget_ms = 500
        public = self.transport._event(self.raw())
        self.assertEqual(self.send(public), "SUBMITTED")
        self.g.reset_reply_budget()
        self.assertEqual(self.send(public), "duplicate request")
        self.assertEqual(self.send(self.transport._event(self.raw())), "user cooldown")
        self.assertEqual(self.send(self.transport._event(self.raw("dm")), "Pong"), "response quota")
        self.advance(601)
        self.assertEqual(self.send(self.transport._event(self.raw("dm")), "Pong"), "airtime budget")
        self.assertEqual(self.g.reply_budget()["remaining"], 1)
        self.assertEqual(self.db.execute(
            "SELECT estimated_ms FROM delivery_transactions JOIN linktest_channel_receipts USING(token)"
        ).fetchone()[0], 315.5)

    def test_public_help_global_and_alias_windows_survive_restart(self):
        self.assertEqual(self.send(self.transport._event(self.raw(verb="LLM HELP"))), "SUBMITTED")
        self.boot()
        self.advance(5)
        self.assertEqual(self.send(self.transport._event(self.raw(verb="LLM ALIVE", sender="Jo")), "@[Jo] here"),
                         "command cooldown")
        self.advance(65)
        self.assertEqual(self.send(self.transport._event(self.raw(verb="LLM ABOUT"))), "command cooldown")

    def test_native_correlation_dm_only_and_unknown_multi(self):
        self.boot("dm")
        with self.assertRaises(ValueError):
            self.transport._event(self.raw())
        raw = self.raw("dm", "LLM MULTI", routes=[], multi_complete=False)
        bad = raw | {"observation": raw["observation"] | {"reception_id": "dc"*16}}
        self.assertEqual(self.transport._event(bad), {"type":"heartbeat"})
        result = self.transport._event(raw)
        self.assertEqual(result["routes"], [])
        self.assertEqual(self.send(result, "P"*150), "IN_FLIGHT")
        self.assertTrue(all(ep == DIRECTED and b["linktest"] for ep,b in self.calls))
        self.assertTrue(LiveHelp(self.g,self.transport,STATION).acknowledge(self.now))
        self.assertEqual(self.db.execute("SELECT state FROM delivery_transactions").fetchone()[0], "ACKNOWLEDGED")

    def test_modulation_label_survives_only_in_its_expected_form(self):
        self.boot("dm")
        raw = self.raw("dm")
        self.assertNotIn("profile", self.transport._event(raw)["observation"])
        for label, kept in (("sx1262:sf7:bw62500:cr5", True), ("sx1262:sf12:bw125000:cr8", True),
                            ("SX1262:sf7", False), ("sf7", False), ("sx1262: sf7", False), ("a:" * 7 + "b", False),
                            ("sx1262:sf7\nlink: direct", False), (7, False), (None, False), ("", False),
                            ({"sf": 7}, False)):
            raw = self.raw("dm")
            raw["observation"]["profile"] = label
            seen = self.transport._event(raw)["observation"]
            self.assertEqual(seen.get("profile"), label if kept else None, label)
            # A label that is not understood is dropped. The reading itself is still used.
            self.assertEqual((seen["snr_db"], seen["route"]), (-4, "relayed"))

    def test_native_channel_quote_refusals_are_bounded_and_never_send(self):
        for native, expected in (
            ("airtime budget", "openHop airtime budget"),
            ("queue busy or unsupported radio mode", "openHop queue busy or unsupported radio mode"),
            ("untrusted payload", "channel quote unavailable"),
            (["airtime budget"], "channel quote unavailable"),
        ):
            with self.subTest(native=native):
                self.transport._post = Mock(return_value={"sent": False, "reason": native})
                event = self.transport._event(self.raw())
                self.assertEqual(self.send(event), expected)
                self.assertEqual(self.send(event), "duplicate request")
                self.transport._post.assert_called_once()
                body, endpoint = self.transport._post.call_args.args
                self.assertEqual((body["operation"], endpoint), ("quote", BOT_REPLY))
                self.assertIsNone(self.transport._channel_quote)
        self.assertEqual(self.g.reply_budget()["used"], 0)
        self.assertEqual(dict(self.db.execute("SELECT reason,n FROM suppression_counts")), {
            "openHop airtime budget": 1,
            "openHop queue busy or unsupported radio mode": 1,
            "channel quote unavailable": 2,
        })

    def test_no_channel_data_or_scope_confusion(self):
        raw = self.raw()
        for fields in ({"sender":"Sample] inj"}, {"sender":"Console"}, {"public_key":PEER},
                       {"public_channel":False}, {"channel":"#test"}, {"text":"LLM TRACE"}):
            with self.assertRaises(ValueError):
                self.transport._event(raw | fields)
        self.assertEqual(self.send(self.transport._event(raw), "@[Sample] "+"x"*136), "ignored")
        self.assertEqual(self.calls, [])

    def test_operator_scope_cannot_be_widened_by_stream_and_kill_revokes_boot_approval(self):
        event = self.transport._event(self.raw())
        self.cfg.linktest_live = "dm"
        self.assertEqual(self.send(event), "ignored")
        self.cfg.linktest_live = None
        self.assertEqual(self.send(self.transport._event(self.raw("dm")), "Pong"), "ignored")
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('linktest_boot_approval','proof')")
        self.g.kill()
        self.assertFalse(self.db.execute("SELECT 1 FROM settings WHERE key='linktest_boot_approval'").fetchone())
        self.assertEqual(self.calls, [])

    def test_kill_during_quote_and_uncertain_submission_charge_only_once(self):
        event = self.transport._event(self.raw())
        self.before_result = lambda b: self.g.kill()
        self.assertEqual(self.send(event), "kill switch")
        self.assertEqual(len(self.calls), 1)
        self.g.arm_help(STATION)
        event = self.transport._event(self.raw())
        def reject_send(body):
            if body["operation"] == "send":
                raise OSError
        self.before_result = reject_send
        self.assertEqual(self.send(event), "UNKNOWN_DELIVERY")
        self.assertEqual(self.send(event), "duplicate request")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM linktest_channel_receipts").fetchone()[0], 1)

    def test_model_future_times_out_once_and_old_generation_is_never_sent(self):
        future, done = Future(), Mock(return_value="@[Sample] Pong")
        session = PilotSession(self.transport, LiveHelp(self.g, self.transport, STATION),
                               linktest_live=lambda e: (future, done))
        session.connected, session.generation, session.live_negotiated = True, 1, "#bot"
        event = self.transport._event(self.raw())
        session.events.put((1,self.tick,event))
        session.drain()
        self.assertEqual(self.calls, [])
        self.advance(7)
        session.drain()
        done.assert_called_once_with(None)
        self.assertEqual(session.status()["last_linktest_decision"], "SUBMITTED")
        self.assertTrue(future.cancelled())
        self.assertEqual(len(self.calls), 2)
        self.advance(601)
        future = Future()
        session.events.put((1,self.tick,self.transport._event(self.raw())))
        session.drain()
        self.g.kill()
        self.g.arm_help(STATION)
        session.drain()
        self.assertTrue(future.cancelled())
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(done.call_count, 1)

    def test_blocked_public_requests_preserve_help_and_first_reply_hint(self):
        from mesh_edge.linktest_live import LiveLinkTest
        from mesh_edge.linktest_shadow import Shadow

        feature = LiveLinkTest(Shadow(self.db, {}, clock=lambda: self.now), self.cfg, {}, None, lambda: None)
        session = PilotSession(self.transport, LiveHelp(self.g, self.transport, STATION),
                               linktest_live=feature.answer, linktest_admitted=feature.admitted)
        session.connected, session.generation = True, 1

        def request(verb):
            event = self.transport._event(self.raw(verb=verb))
            session.events.put((1, self.tick, event))
            session.drain()
            self.advance(2)
            session.drain()
            return session.last_linktest_decision

        def busy_quote(body, endpoint):
            return self.post(body, endpoint) | {"local_tx_pct": self.cfg.busy_tx_pct}

        with patch.object(self.transport, "_post", side_effect=busy_quote):
            for verb in ("LLM ALIVE", *("LLM PING",) * 6):
                request(verb)
        self.assertEqual([b["operation"] for _, b in self.calls], ["quote"] * 7)
        self.assertEqual(self.g.reply_budget()["used"], 0)

        self.assertEqual(request("LLM ALIVE"), "SUBMITTED")
        self.assertIn("DM help for more", self.calls[-1][1]["text"])
        self.advance(61)
        self.assertEqual(request("LLM ALIVE"), "silent")
        self.assertEqual(request("LLM PATH"), "SUBMITTED")
        self.assertNotIn("DM help for more", self.calls[-1][1]["text"])
        self.assertEqual(self.g.reply_budget()["used"], 2)

    def test_model_future_completed_on_main_thread_and_no_old_session_replay(self):
        future = Future()
        done = Mock(return_value="@[Sample] Pong")
        session = PilotSession(self.transport, LiveHelp(self.g,self.transport,STATION),
                               linktest_live=lambda e:(future,done))
        session.connected,session.generation=True,1
        event=self.transport._event(self.raw())
        session.events.put((1,self.tick,event))
        session.drain()
        future.set_result("Note")
        self.advance(1)
        session.drain()
        done.assert_called_once_with("Note")
        self.assertEqual(len(self.calls), 2)
        self.advance(601)
        future=Future()
        session.events.put((1,self.tick,self.transport._event(self.raw())))
        session.drain()
        session.generation += 1
        session.drain()
        self.assertTrue(future.cancelled())
        self.assertEqual(done.call_count,1)
