"""Full-pilot command integration using a request-bound, memory-only transport."""

import unittest
from unittest.mock import Mock, patch

from mesh_edge.commands import Commands
from mesh_edge.config import Config
from mesh_edge.governor import Governor
from mesh_edge.linktest_live import REPATH_REPLY
from mesh_edge.live_help import ACK_WINDOW, LiveHelp, flood_fallback_id, flood_retry_id
from mesh_edge.pilot import PilotSession
from mesh_edge.storage import connect
from tests.test_live_help import LocalStub, CONSOLE, HANDSET, OTHER


class RequestTransport(LocalStub):
    def quote(self, key, text, timestamp, *, request_id):
        self.last_request = request_id
        return super().quote(key, text, timestamp)

    def send_directed(self, key, text, timestamp, quote, *, request_id):
        assert request_id == self.last_request
        return super().send_directed(key, text, timestamp, quote)


class FloodingTransport(RequestTransport):
    """A station that also floods a reply, when it is asked under one of the reply's flood ids.

    refusals: what it answers the next flood quotes instead, one each. flood: what a flood
    quote carries besides, as it carries timeout_ms. far: the person's radio is six or more
    relays away. As at the station, the quote for a flood that is a reply's first transmission
    then says that one more may follow it (flood_again), and no other quote says so. Every
    flood gets a receipt tag of its own, as at the station, where the transmission that
    follows another one counts as the next attempt of the same message. Nothing here limits
    how often a reply is flooded: that is the worker's to keep, and the tests count what it
    asks for.
    """

    def __init__(self, clock):
        super().__init__(clock)
        self.asked = []                          # (operation, request id, flooded) of every call, in order
        self.refusals, self.flood, self.tags, self.far = [], {}, 7000, False
        self.later = set()                       # flood ids that are a reply's second transmission

    def quote(self, key, text, timestamp, *, request_id, flood_fallback=False, linktest=False):
        self.asked.append(("quote", request_id, flood_fallback))
        if not flood_fallback:
            self.later.add(flood_retry_id(request_id))
            return super().quote(key, text, timestamp, request_id=request_id)
        if self.refusals:
            return {"learned_directed": False, "refusal": self.refusals.pop(0)}
        self.last_request = request_id
        self.tags += 1
        again = {"flood_again": True} if self.far and request_id not in self.later else {}
        return {"estimated_ms": 415, "local_tx_pct": 3.0, "learned_directed": False, "is_flood": True,
                "flood_fallback": True, "resources_ok": True, "queue_clear": True, "expected_ack": self.tags,
                "observed_at": self.clock(), **self.flood, **again}

    def send_directed(self, key, text, timestamp, quote, *, request_id, flood_fallback=False, linktest=False):
        self.asked.append(("send", request_id, flood_fallback))
        if not flood_fallback:
            # A flood that follows this directed reply is the reply's second transmission.
            self.later.add(flood_fallback_id(request_id))
            return super().send_directed(key, text, timestamp, quote, request_id=request_id)
        assert request_id == self.last_request
        self.handoffs.append((key, text, timestamp, quote))
        if self.on_send:
            self.on_send()
        return {"sent": True, "expected_ack": quote["expected_ack"], "is_flood": True, "flood_fallback": True,
                **self.result}

    def tag(self, index=-1):
        """The receipt tag of a reply that was handed over: the last one, unless another is named."""
        return self.handoffs[index][3]["expected_ack"]


class LiveCommandTests(unittest.TestCase):
    def setUp(self):
        self.now, self.sequence = 1_800_000_000, 0
        self.clock = lambda: self.now
        self.db = connect()
        self.addCleanup(self.db.close)
        self.cfg = Config(
            mode="PILOT",
            live_help=True,
            live_commands=True,
            operator_approved=True,
            pilot_companion_key=CONSOLE,
            pilot_companion_name="Station",
            users={HANDSET: "Tester"},
            meshdiag=True,
            wywo=True,
            linkiq=True,
            channels=("Public", "#austin", "#sanantonio"),
        )
        self.cmd = Commands(self.db, self.cfg, self.clock)
        self.gov = Governor(self.db, self.cfg, self.cmd, self.clock)
        self.cmd.on_leave = self.gov.forget
        self.transport = RequestTransport(self.clock)
        self.live = LiveHelp(
            self.gov, self.transport, CONSOLE, mesh_summary=lambda: "Local RX 6/min."
        )
        self.live.arm()

    def dm(self, text, **changes):
        self.sequence += 1
        return (
            dict(
                type="dm",
                public_key=HANDSET,
                recipient_key=CONSOLE,
                verified=True,
                request_id=f"{self.sequence:064x}",
                text=text,
                received_at=self.now,
            )
            | changes
        )

    def send(self, text, *, acknowledge=True, **changes):
        ev = self.dm(text, **changes)
        self.assertEqual(self.live.handle(ev), "IN_FLIGHT")
        self.assertEqual(self.transport.last_request, ev["request_id"])
        if acknowledge:
            self.assertTrue(self.live.acknowledge(self.now))
        result = self.transport.handoffs[-1][1]
        self.assertLessEqual(len(result.encode()), 120)
        return result

    def wait(self):
        # Space the test's independent requests outside the short quota.
        self.now += 601

    def test_one_channel_trial_requires_one_matching_handoff_and_full_peer(self):
        self.cfg.trial_channel = "#testing"
        token = "18" * 8
        body = f"@[Tester] WYWO {token}"
        event = dict(type="channel", public_channel=True, channel="#testing", sender="Tester",
                     public_key=HANDSET, recipient_key=CONSOLE, trial_token=token, packet_id="4c"*32,
                     text=body, timestamp=self.now)
        self.assertEqual(self.cmd.collect(event), "no matching channel trial")
        self.assertIn(body, self.send("WYWO TEST #testing", trial_token=token))
        for bad in (dict(public_key=OTHER), dict(recipient_key=OTHER), dict(sender="Other"),
                    dict(trial_token="90"*8), dict(text=body+" extra"), dict(timestamp=self.now-1),
                    dict(packet_id="not a packet")):
            self.assertNotEqual(self.cmd.collect(event | bad), "held")
        self.assertEqual(self.cmd.collect(event), "held")
        self.assertEqual(self.cmd.collect(event), "no matching channel trial")
        self.now += 61
        self.assertIn(body, self.send("?"))
        self.assertEqual(self.cmd.aggregates()["held"], 0)

    def test_expired_revoked_and_suppressed_trial_grants(self):
        self.cfg.trial_channel = "#testing"
        token = "ab" * 8
        def pending():
            return self.db.execute("SELECT count(*) FROM channel_trial_grants").fetchone()[0]
        for action in ("CLEAR", "LEAVE", "PAUSE", "kill", "expire"):
            self.wait()
            self.send("WYWO TEST #testing", trial_token=token)
            self.assertEqual(pending(), 1)
            if action == "kill":
                self.gov.kill()
                self.live.arm()
            elif action == "expire":
                self.wait()
                self.cmd.prune()
            else:
                self.live.handle(self.dm(action))
            self.assertEqual(pending(), 0)
        self.send("LINK")
        decision = self.live.handle(self.dm("WYWO TEST #testing", trial_token=token))
        self.assertNotEqual(decision, "IN_FLIGHT")
        self.assertEqual(pending(), 0)

    def channel(self, name="Public", public=True):
        event = dict(
            type="channel",
            public_channel=public,
            channel=name,
            sender="Alex",
            text="@[Tester] !hold " + "Easy 🌻 " * 16,
            packet_id="one",
        )
        return self.cmd.collect(event)

    def reg(self):
        prompt = self.send("REG")
        for term in (
            "Public",
            "#austin",
            "#sanantonio",
            "24h",
            "!hold",
            "Names unverified",
            "LEAVE",
        ):
            self.assertIn(term, prompt)
        self.now += 61
        self.assertIn("You are signed up.", self.send("YES"))

    def test_local_privacy_during_grace_preserves_consent_order(self):
        self.reg()
        self.wait()
        session = PilotSession(self.transport, self.live)
        session.connected, session.generation = True, 1
        with patch("mesh_edge.pilot.time.monotonic", return_value=100):
            session.events.put_nowait((1, 100, self.dm("REG")))
            session.drain()
            quotes = len(self.transport.quoted)
            session.events.put_nowait((1, 100, self.dm("LEAVE")))
            session.drain()
            # REG ran locally first. LEAVE deleted it in this very drain and
            # was the only new command considered for a live quote.
            self.assertEqual(len(self.transport.quoted), quotes + 1)
            self.assertIn("delete", self.transport.quoted[-1][1].lower())
            for table in ("pending_consent", "registrations"):
                self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        with patch("mesh_edge.pilot.time.monotonic", return_value=102):
            session.drain()
            self.assertEqual(len(self.transport.quoted), quotes + 1)

    def test_private_registration_can_follow_help_without_waiting_a_minute(self):
        self.cfg.dm_cooldown_seconds = 0
        self.send("HELP")
        self.now += 1
        self.assertIn("YES", self.send("REG"))
        self.assertEqual(self.cmd.aggregates()["registrations"], 0)
        self.now += 1
        self.assertIn("You are signed up.", self.send("YES"))
        self.assertEqual(self.cmd.aggregates()["registrations"], 1)
        self.now += 1
        self.assertEqual(self.live.handle(self.dm("?")), "response quota")
        self.assertEqual(len(self.transport.handoffs), 3)

    def test_early_yes_cannot_gain_authority_from_ack_during_grace(self):
        self.send("REG", acknowledge=False)
        session = PilotSession(self.transport, self.live)
        session.connected, session.generation = True, 1
        def registered():
            return self.db.execute("SELECT count(*) FROM registrations").fetchone()[0]

        with patch("mesh_edge.pilot.time.monotonic", return_value=100):
            session.events.put_nowait((1, 100, self.dm("YES")))
            session.events.put_nowait((1, 100, {"type": "ack", "tag": self.now}))
            session.drain()
            # Judged on arrival, before the ACK behind it: nothing is confirmed. The
            # sender is told so once the prompt's own delivery has settled.
            self.assertEqual(session.last_decision, "DEFERRED")
            self.assertEqual(registered(), 0)
            self.assertEqual(self.db.execute("SELECT count(*) FROM pending_consent").fetchone()[0], 0)
        self.now += 2
        with patch("mesh_edge.pilot.time.monotonic", return_value=102):
            session.drain()
            self.assertEqual(registered(), 0)
            self.assertIn("it does not count. Send REG again", self.transport.handoffs[-1][1])
            self.assertEqual(len(self.transport.handoffs), 2)
        # That answer withdrew the question, so a later YES cannot confirm it either.
        self.assertTrue(self.live.acknowledge(self.now))
        self.wait()
        self.assertIn("No question is open for your YES", self.send("YES"))
        self.assertEqual(registered(), 0)

    def test_yes_to_an_unconfirmed_prompt_is_answered_once_and_confirms_nothing(self):
        from mesh_edge.live_help import ACK_WINDOW

        self.cfg.user_per_10m = 6
        self.send("LINK ON", acknowledge=False)
        # The handset showed the question, but its ACK was lost on the way back.
        self.now += ACK_WINDOW + 5
        reply = self.send("YES")
        self.assertEqual(reply, "Your YES came before I knew my question had reached you, so it does not count. "
                                "Send LINK ON again and answer that one.")
        self.assertIsNone(self.cmd.link.consent(HANDSET))
        self.assertEqual(self.db.execute("SELECT count(*) FROM pending_consent").fetchone()[0], 0)
        # One question, one answer: a repeat is an ordinary message, held to the spacing.
        self.now += 5
        self.assertEqual(self.live.handle(self.dm("YES")), "DEFERRED")
        self.now += 61
        self.send("LINK ON")
        self.now += 3
        self.assertIn("Link history is on", self.send("YES"))
        self.assertIsNotNone(self.cmd.link.consent(HANDSET))

    def test_a_bare_yes_from_someone_chatting_with_the_model_is_told_what_yes_is_for(self):
        from mesh_edge.commands import YES_IN_CHAT
        self.assertLessEqual(len(YES_IN_CHAT.encode()), 120)
        self.assertTrue(YES_IN_CHAT.isascii() and YES_IN_CHAT.isprintable())
        asked = []
        self.cmd.chatting = lambda key: asked.append(key) or True
        self.assertEqual(self.send("YES"), YES_IN_CHAT)
        self.assertEqual(asked, [HANDSET])
        self.assertIsNone(self.cmd.link.consent(HANDSET))
        # A question that is open is still answered by YES, chat or not.
        self.wait()
        self.send("LINK ON")
        self.now += 3
        self.assertIn("Link history is on", self.send("YES"))
        # Chat off: the directions, as before.
        self.wait()
        self.cmd.chatting = lambda key: False
        self.assertIn("No question is open for your YES", self.send("YES"))

    def test_yes_with_no_question_waiting_gets_directions_instead_of_silence(self):
        reply = self.send("YES")
        self.assertEqual(reply, "No question is open for your YES (they lapse after 10 min). Send "
                                "LINK ON (link history) or REG (held channel replies).")
        self.assertIsNone(self.cmd.link.consent(HANDSET))
        self.assertFalse(self.cmd.aggregates()["registrations"])
        self.wait()
        self.cfg.cooldown_seconds, self.cfg.wywo = 0, False
        self.assertEqual(self.send("YES"), "No question is open for your YES (they lapse after 10 min). "
                                           "Send LINK ON (link history).")
        self.wait()
        # With nothing that asks for consent, YES stays a non-command.
        self.cfg.linkiq = False
        self.assertEqual(self.live.handle(self.dm("YES")), "no acknowledged consent prompt")

    def test_refusal_reports_load_separately_from_route_and_redacts_unknown_text(self):
        from mesh_edge.live_help import quote_reason

        for raw, expected in (
            ("queue busy or unsupported radio mode", "queue busy or unsupported radio mode"),
            ("unknown route", "unknown route"),
            ("untrusted detail", "transport declined quote"),
        ):
            self.assertEqual(
                quote_reason({"learned_directed": False, "refusal": raw}, None, 1), expected
            )

    def test_help_topics_mesh_and_authorization(self):
        for command, snippet in (
            ("HELP", "LINK"),
            ("HELP LINK", "LINK ON"),
            ("HELP MESH", "MESH"),
            ("HELP WYWO", "REG"),
            ("MESH", "6/min"),
        ):
            self.assertIn(snippet, self.send(command))
            self.wait()
        for changes in (
            {"text": "LINK maybe"},
            {"recipient_key": OTHER},
            {"public_key": OTHER},
            {"verified": False},
            {"type": "channel"},
            {"text": "LINK\n"},
        ):
            self.assertEqual(self.live.handle(self.dm("LINK") | changes), "ignored")

    def test_consent_requires_delivered_policy_prompt(self):
        def registered():
            return self.cmd.aggregates()["registrations"]

        self.transport.overrides["learned_directed"] = False
        self.assertEqual(self.live.handle(self.dm("REG")), "unknown outbound route")
        # The prompt never left, so YES confirms nothing. Its answer cannot leave either.
        self.assertEqual(self.live.handle(self.dm("YES")), "unknown outbound route")
        self.assertFalse(registered())
        self.transport.overrides.clear()
        self.send("REG", acknowledge=False)
        # The prompt is out but unconfirmed. YES is refused, and says so once the prompt settles.
        self.assertEqual(self.live.handle(self.dm("YES")), "DEFERRED")
        self.assertFalse(registered())
        self.live.disconnected()
        self.wait()
        self.assertIn("No question is open for your YES", self.send("YES"))
        self.assertFalse(registered())
        self.wait()
        self.cfg.channels = ()
        self.assertIn("has not set up a channel", self.send("REG"))
        self.assertFalse(registered())

    def test_reviewed_mentions_require_scoped_pilot_and_new_registration(self):
        policy = {
            "hold_policy": "APPROVED_MENTIONS",
            "community_review": "Synthetic signed-off test",
        }
        reviewed = self.cfg.updated(policy)
        for missing in (
            {"operator_approved": False},
            {"community_review": " "},
            {"live_commands": False},
        ):
            with self.subTest(missing=missing), self.assertRaises(ValueError):
                self.cfg.updated(policy | missing)

        self.reg()
        previous_body = "@[Tester] !hold An earlier explicit reply."
        previous = dict(
            type="channel",
            public_channel=True,
            channel="#austin",
            sender="Alex",
            text=previous_body,
            packet_id="earlier",
        )
        self.assertEqual(self.cmd.collect(previous), "held")
        old_item = self.db.execute("SELECT id,expires FROM held_messages").fetchone()
        self.wait()
        self.send("REG")  # The acknowledged prompt describes the previous !hold terms.
        self.cfg = self.cmd.config = self.cmd.wywo.config = self.gov.config = reviewed
        self.now += 61
        self.assertEqual(self.live.handle(self.dm("YES")), "ignored")
        event = dict(
            type="channel",
            public_channel=True,
            channel="Public",
            sender="Alex",
            text="@[Tester] The east site is quieter.",
            packet_id="ordinary",
        )
        self.assertEqual(self.cmd.collect(event), "affirmative hold marker required")
        self.wait()
        self.assertIn("Auto-save @mentions", self.send("REG"))
        self.assertEqual(self.cmd.collect(event), "affirmative hold marker required")
        self.now += 61
        self.assertIn("You are signed up.", self.send("YES"))
        self.assertEqual(
            self.cmd.collect(event | {"timestamp": self.now - 1}), "invalid reception time"
        )
        self.assertEqual(
            self.cmd.collect(event | {"text": event["text"] + " !NOHOLD"}), "sender opted out"
        )
        self.assertEqual(
            self.cmd.collect(event | {"text": event["text"] + " do not !hold"}), "sender opted out"
        )
        self.assertEqual(
            self.cmd.collect(event | {"channel": "#public"}), "channel outside collection policy"
        )
        self.assertEqual(self.cmd.collect(event), "held")
        self.assertEqual(self.cmd.collect(event), "duplicate reception")
        retained = self.db.execute(
            "SELECT id,expires FROM held_messages WHERE body=?", (previous_body,)
        ).fetchone()
        self.assertEqual(tuple(retained), tuple(old_item))
        self.wait()
        self.assertIn(previous_body, self.send("?"))
        self.wait()
        self.assertIn(event["text"], self.send("M"))
        self.assertEqual(self.cmd.aggregates()["held"], 0)

    def test_practice_is_personal_bounded_and_independent_of_collection(self):
        self.cfg.hold_policy = "DISABLED"
        self.cfg.channels = ()
        for event in (
            self.dm("WYWO TEST extra"), self.dm("WYWO TEST", public_key=OTHER),
            self.dm("WYWO TEST", verified=False), self.dm("WYWO TEST", recipient_key=OTHER),
            self.dm("WYWO TEST", type="channel"),
        ):
            self.assertEqual(self.live.handle(event), "ignored")
        self.assertIn("HELP WYWO TRIAL", self.send("HELP WYWO"))
        self.wait()
        self.assertIn("Practice: I am holding a sample reply", self.send("WYWO TEST"))
        self.assertEqual(self.cmd.aggregates()["registrations"], 0)
        self.assertEqual(self.channel(), "channel outside collection policy")
        original = self.db.execute("SELECT id,created,expires FROM held_messages").fetchone()
        self.assertEqual(original["expires"] - original["created"], 900)
        self.now += 61
        self.assertIn("already waiting", self.send("WYWO TEST"))
        self.assertEqual(
            tuple(self.db.execute("SELECT id,created,expires FROM held_messages").fetchone()),
            tuple(original),
        )
        self.now = original["expires"]
        self.assertIn("You are not signed up", self.send("?"))
        self.assertEqual(self.cmd.aggregates()["held"], 0)

    def test_practice_refuses_real_holds_and_opt_out_clears_practice(self):
        self.reg()
        self.assertEqual(self.channel(), "held")
        self.wait()
        self.assertIn("Practice skipped", self.send("WYWO TEST"))
        self.assertEqual(self.cmd.aggregates()["held"], 1)
        self.assertEqual(self.channel("Local practice"), "channel outside collection policy")
        self.wait()
        self.assertIn("cleared", self.send("CLEAR"))
        self.wait()
        self.assertIn("Practice: I am holding a sample reply", self.send("WYWO TEST"))
        self.wait()
        self.assertIn("deleted", self.send("LEAVE"))
        self.assertEqual(self.cmd.aggregates()["held"], 0)

    def test_acked_paging_and_uncertain_handoff_preserve_content(self):
        self.reg()
        self.assertEqual(self.channel(), "held")
        for name in ("#public", "public", "#Austin", "#other"):
            self.assertNotEqual(self.channel(name), "held")
        self.assertNotEqual(self.channel("#austin", public=False), "held")
        self.wait()
        first = self.send("?", acknowledge=False)
        self.assertIn("Alex?", first)
        self.assertIn("…", first)
        self.live.disconnected()
        self.assertEqual(
            self.db.execute("SELECT state,quote_offset FROM held_messages").fetchone()[:],
            ("UNKNOWN_DELIVERY", 0),
        )
        self.wait()
        self.assertEqual(self.send("M"), first)
        self.assertGreater(
            self.db.execute("SELECT quote_offset FROM held_messages").fetchone()[0], 0
        )
        self.wait()
        self.assertIn("Alex?", self.send("M"))
        self.assertFalse(self.cmd.aggregates()["held"])

    def test_receipt_reduces_quota_and_opt_out_removes_inflight_data(self):
        self.reg()
        self.channel()
        self.wait()
        self.send("?", acknowledge=False)
        event = self.dm("LEAVE")
        self.assertEqual(self.live.handle(event), "DEFERRED")
        self.assertEqual(self.live.handle(event), "duplicate request")
        self.assertFalse(self.cmd.aggregates()["registrations"])
        self.assertFalse(self.cmd.aggregates()["held"])
        for table in ("live_help_seen", "delivery_transactions", "live_consent_prompts"):
            self.assertEqual(
                self.db.execute(
                    f"SELECT count(*) FROM {table} WHERE public_key=?", (HANDSET,)
                ).fetchone()[0],
                0,
            )
        self.assertTrue(self.live.acknowledge(self.now))

    def test_privacy_deletion_disarmed_and_on_cooldown(self):
        self.send("LINK ON")
        # A person answers a prompt in seconds. The confirmation is the one reply
        # that is not held to the spacing rule.
        self.now += 5
        self.assertIn("Link history is on", self.send("YES"))
        self.assertIsNotNone(self.cmd.link.consent(HANDSET))
        # One prompt allows one answer, and nothing else skips the spacing.
        self.now += 5
        self.assertEqual(self.live.handle(self.dm("YES")), "DEFERRED")
        self.assertEqual(self.live.handle(self.dm("LINK")), "DEFERRED")
        self.gov.kill()
        self.assertEqual(self.live.handle(self.dm("LINK OFF")), "kill switch")
        self.assertIsNone(self.gov.deferred)              # an opt-out ends anything still waiting
        self.assertIsNone(self.cmd.link.consent(HANDSET))
        self.assertEqual(len(self.transport.handoffs), 2)

    def test_uncorrelated_unknown_and_relayed_link_separate(self):
        self.send("LINK ON")
        self.now += 61
        self.send("YES")
        for route, hops, snippet in (
            ("unknown", None, "I can't tell if I heard you or a repeater (SNR -4.5 dB): a saved path was used."),
            ("relayed", 3, "came through 3 repeaters. I heard the last one at SNR -4.5 dB"),
            ("direct", 0, "I hear you directly, no repeater. SNR -4.5 dB, RSSI -105 dBm (higher = stronger)."),
        ):
            self.wait()
            ev = self.dm("LINK", reception_id="rx", packet_id=f"pkt-{route}")
            obs = {
                k: ev[k]
                for k in ("verified", "public_key", "request_id", "packet_id", "reception_id")
            }
            ev["observation"] = obs | dict(route=route, hops=hops, snr_db=-4.5, rssi_dbm=-105)
            self.assertEqual(self.live.handle(ev), "IN_FLIGHT")
            self.assertIn(snippet, self.transport.handoffs[-1][1])
            self.assertTrue(self.live.acknowledge(self.now))
        self.wait()
        self.assertIn("no signal reading came with it", self.send("LINK", observation={"verified": True}))
        hist = self.cmd.link.statistics(HANDSET)
        self.assertEqual((hist["direct"], hist["relayed"], hist["snr_n"]), (1, 1, 1))
        self.assertEqual(hist["ack_attempts"], hist["ack_success"])
        self.wait()
        self.transport.result = {"sent": False}
        self.assertEqual(self.live.handle(self.dm("LINK")), "UNKNOWN_DELIVERY")
        self.assertEqual(self.cmd.link.statistics(HANDSET)["ack_attempts"], hist["ack_attempts"])
        self.transport.result.clear()
        self.wait()
        self.send("LINK", acknowledge=False)
        self.now += 121
        self.gov.prune()
        self.assertEqual(
            self.cmd.link.statistics(HANDSET)["ack_attempts"], hist["ack_attempts"] + 1
        )

    def test_each_copy_of_a_reply_flooded_twice_is_one_sample_of_the_link_and_a_late_receipt_adds_none(self):
        self.send("LINK ON")
        self.now += 61
        self.send("YES")
        self.wait()
        # A station that holds no way back to this radio, six or more relays away, and floods
        # the reply in place of the directed packet.
        self.cfg.dm_cooldown_seconds = 0
        self.transport = FloodingTransport(self.clock)
        self.live = LiveHelp(self.gov, self.transport, CONSOLE, mesh_summary=lambda: "Local RX 6/min.")
        self.transport.overrides, self.transport.far = {"refusal": "unknown route"}, True

        def samples():
            hist = self.cmd.link.statistics(HANDSET)
            return hist["ack_attempts"], hist["ack_success"]

        attempts, received = samples()
        self.assertEqual(self.live.handle(self.dm("HELP")), "DEFERRED")
        self.assertEqual(self.live.resume()[1], "IN_FLIGHT")
        first = self.transport.tag()
        self.now += ACK_WINDOW
        self.assertEqual(self.live.resume()[1], "IN_FLIGHT")
        # The first flood is one transmission that got no receipt in its time.
        self.assertEqual(samples(), (attempts + 1, received))
        # Its receipt comes after all. What the record says of that transmission is not changed.
        self.assertFalse(self.live.acknowledge(first))
        self.assertEqual(samples(), (attempts + 1, received))
        # The second flood is one more transmission, and this one is acknowledged.
        self.assertTrue(self.live.acknowledge(self.transport.tag()))
        self.assertEqual(samples(), (attempts + 2, received + 1))
        self.now += 600
        self.gov.prune()
        self.assertIsNone(self.live.resume())
        self.assertEqual((samples(), len(self.transport.handoffs)), ((attempts + 2, received + 1), 2))

    def test_leave_confirmation_and_dedup_have_no_identifiable_debits(self):
        self.reg()
        self.wait()
        event = self.dm("LEAVE")
        self.assertEqual(self.live.handle(event), "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(self.now))
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM delivery_transactions WHERE public_key IS NOT NULL"
            ).fetchone()
        )
        self.assertEqual(self.live.handle(event), "duplicate request")
        self.assertEqual(self.live.handle(self.dm("HELP")), "DEFERRED")

    def test_a_leave_confirmation_that_is_flooded_twice_leaves_no_identifiable_debits_either(self):
        self.reg()
        self.wait()
        # A station that holds no way back to a radio six or more relays away, so the
        # confirmation is flooded, and flooded once more.
        self.cfg.dm_cooldown_seconds = 0
        self.transport = FloodingTransport(self.clock)
        self.live = LiveHelp(self.gov, self.transport, CONSOLE, mesh_summary=lambda: "Local RX 6/min.")
        self.transport.overrides, self.transport.far = {"refusal": "unknown route"}, True
        event = self.dm("LEAVE")
        self.assertEqual(self.live.handle(event), "DEFERRED")
        self.assertEqual(self.live.resume()[1], "IN_FLIGHT")
        self.now += ACK_WINDOW
        self.assertEqual(self.live.resume()[1], "IN_FLIGHT")
        keys, words = zip(*(handoff[:2] for handoff in self.transport.handoffs))
        self.assertEqual((keys, len(set(words))), ((HANDSET, HANDSET), 1))
        self.assertIn("signed out", words[0])
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM delivery_transactions WHERE public_key IS NOT NULL OR request IS NOT NULL"
            ).fetchone()
        )
        self.assertFalse(self.db.execute("SELECT 1 FROM live_help_seen WHERE public_key!=''").fetchone())
        # Its rows name no request, and it is still the reply's second transmission and its last.
        self.assertIsNone(self.gov.standby)
        self.now += ACK_WINDOW
        self.gov.prune()
        self.assertIsNone(self.live.resume())
        self.assertEqual(self.live.handle(event), "duplicate request")
        self.assertEqual(len(self.transport.handoffs), 2)


class RepathTests(unittest.TestCase):
    def setUp(self):
        self.now, self.sequence = 1_800_000_000, 0
        self.db = connect()
        self.addCleanup(self.db.close)
        self.cfg = Config(mode="PILOT", live_help=True, live_commands=True, linktest_live="#bot",
                          operator_approved=True, pilot_companion_name="Station", pilot_companion_key=CONSOLE,
                          users={HANDSET: "Tester"}, dm_cooldown_seconds=0)
        self.transport = Mock()
        self.transport.accepts_linktest.return_value = True
        self.boot()

    def boot(self):
        clock = lambda: self.now
        self.gov = Governor(self.db, self.cfg, Commands(self.db, self.cfg, clock), clock)
        self.live = LiveHelp(self.gov, self.transport, CONSOLE)
        self.live.arm()

    def send(self, reply=REPATH_REPLY, *, quote=None, result=None, **changes):
        self.sequence += 1
        event = dict(type="linktest_live", via="dm", text="LLM REPATH", verified=True,
                     public_key=HANDSET, recipient_key=CONSOLE, request_id=f"{self.sequence:064x}",
                     received_at=self.now) | changes
        flags = dict(is_flood=True, repath=True, expected_ack=self.now)
        self.transport.quote.return_value = dict(**flags, learned_directed=False, estimated_ms=350,
            local_tx_pct=0, resources_ok=True, queue_clear=True, observed_at=self.now) | (quote or {})
        self.transport.send_directed.return_value = dict(**flags, sent=True) | (result or {})
        return self.gov.send_linktest(event, CONSOLE, self.transport, reply)

    def test_only_the_approved_private_request_can_send_the_fixed_reply(self):
        for changes in (dict(verified=False), dict(public_key=OTHER), dict(visitor=True),
                        dict(shadow=True), dict(follow_ups=1), dict(question="more"), dict(channel="#bot"),
                        dict(via="channel", sender="Tester", channel="#bot", public_channel=True, public_key=None)):
            self.assertEqual(self.send(**changes), "ignored")
        self.assertEqual(self.send("Other text"), "ignored")
        self.transport.accepts_linktest.return_value = False
        self.assertEqual(self.send(), "ignored")
        self.transport.quote.assert_not_called()

    def test_one_debit_survives_restart_rearm_reset_and_leave(self):
        self.assertEqual(self.send(), "IN_FLIGHT")
        scope = dict(request_id=f"{1:064x}", linktest=True, repath=True)
        self.transport.quote.assert_called_once_with(HANDSET, REPATH_REPLY, self.now, **scope)
        self.transport.send_directed.assert_called_once_with(
            HANDSET, REPATH_REPLY, self.now, self.transport.quote.return_value, **scope)
        self.assertEqual(self.send(request_id=scope["request_id"]), "duplicate request")
        self.boot()
        self.assertEqual(self.live.status()["last_delivery_state"], "UNKNOWN_DELIVERY")
        self.assertEqual(self.gov.reply_budget()["used"], 1)
        self.gov.reset_reply_budget()
        with self.db:
            self.gov.forget(HANDSET)
        self.now += 599
        self.assertEqual(self.send(), "command cooldown")
        self.transport.send_directed.assert_called_once()
        self.now += 1
        self.assertEqual(self.send(), "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(self.now))
        self.assertEqual(self.send(), "command cooldown")

    def test_no_route_substitution_on_quote_or_handoff(self):
        for flags in (dict(is_flood=False), dict(repath=False), dict(learned_directed=True)):
            self.assertEqual(self.send(quote=flags), "unknown outbound route")
        for flags in (dict(is_flood=True, repath=False), dict(is_flood=False, repath=True)):
            self.assertEqual(self.send(text="LLM PING", quote=flags | dict(learned_directed=True)),
                             "unknown outbound route")
            self.assertNotIn("repath", self.transport.quote.call_args.kwargs)
        self.transport.send_directed.assert_not_called()
        for flags in (dict(is_flood=False), dict(repath=False), dict(expected_ack=42)):
            self.assertEqual(self.send(result=flags), "UNKNOWN_DELIVERY")
            self.assertIsNone(self.live.resume())
            self.assertEqual(self.send(), "command cooldown")
            self.now += 600

    def test_only_explicitly_untransmitted_handoff_can_retry(self):
        self.transport.send_directed.side_effect = [
            dict(sent=False, untransmitted=True, reason="declined before transmit"), TimeoutError]
        self.assertEqual(self.send(), "DEFERRED")
        self.assertEqual(self.gov.reply_budget()["used"], 0)
        self.now += 1
        self.assertEqual(self.live.resume()[1], "UNKNOWN_DELIVERY")
        self.assertEqual(self.gov.reply_budget()["used"], 1)
        self.assertIsNone(self.live.resume())
        self.assertEqual(self.send(), "command cooldown")
        self.assertEqual(self.transport.send_directed.call_count, 2)

    def test_a_route_check_reply_is_one_flood_with_nothing_behind_it(self):
        # It is a flood already, with a ration of its own: no second flood stands by to follow
        # it. Its receipt is waited for as long as the station's quote says, like any reply's.
        self.assertEqual(self.send(quote=dict(timeout_ms=30_000)), "IN_FLIGHT")
        tag = self.now
        self.assertIsNone(self.gov.standby)
        self.assertIsNone(self.gov.deferred)
        self.now += 25
        self.gov.prune()
        self.assertIsNone(self.live.resume())
        self.assertEqual(self.live.status()["last_delivery_state"], "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(tag))
        # Without a receipt it counts as lost when that time is up, and it is not sent again.
        self.now += 600
        self.assertEqual(self.send(quote=dict(timeout_ms=30_000)), "IN_FLIGHT")
        for second in range(1, 91):
            self.now += 1
            self.gov.prune()
            self.assertIsNone(self.live.resume())
            self.assertEqual(self.live.status()["last_delivery_state"],
                             "IN_FLIGHT" if second < 30 else "UNKNOWN_DELIVERY", second)
        self.assertEqual(self.transport.send_directed.call_count, 2)

    def test_route_check_respects_stop_switch_and_shared_limits(self):
        self.gov.kill()
        self.assertEqual(self.send(), "kill switch")
        self.live.arm()
        self.cfg.airtime_budget_ms = 349
        self.assertEqual(self.send(), "airtime budget")
        self.transport.send_directed.assert_not_called()
        self.cfg.airtime_budget_ms = 1000
        self.cfg.global_per_day = 1
        self.assertEqual(self.send(), "IN_FLIGHT")
        self.now += 600
        self.assertEqual(self.send(), "response quota")


if __name__ == "__main__":
    unittest.main()
