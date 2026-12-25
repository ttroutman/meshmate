"""People the station has not approved ("visitors"): the worker's side, in memory. See LIVE_HELP.md."""

import io
import json
import os
import tempfile
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import MagicMock, patch

import meshdiag_prompt as prompt
from deploy.live import pilot_requests
from deploy.live.check_command_policy import validate_config
from deploy.live.check_runtime import ready
from deploy.openhop import visitor_events
from mesh_edge import chat, features, visitors
from mesh_edge import live_openhop as client
from mesh_edge.commands import Commands
from mesh_edge.config import VISITOR_LIMITS, VISITOR_STAGES, Config
from mesh_edge.governor import DEFER_SECONDS, Governor
from mesh_edge.linktest import LinkTest
from mesh_edge.linktest_shadow import Shadow
from mesh_edge.live_help import ACK_WINDOW, BUSY, FLOODS_ALL, STRAINED, LiveHelp
from mesh_edge.pilot import REQUEST_GRACE_SECONDS, PilotSession
from mesh_edge.storage import connect
from mesh_edge.tour import GAP_SECONDS, follow_up_id
from mesh_edge.visitors import MAX_WAITING, WAIT, WAIT_SECONDS, VisitorDesk
from tests.test_live_commands import FloodingTransport, RequestTransport
from tests.test_live_help import CONSOLE, HANDSET, OTHER
from tests.test_tour import CAPITALS, REAL

VISITOR = "d4" * 32
SECOND = "e5" * 32
REVIEW = "Synthetic review record for the tests, 2026-12-10."
MESH = "Mesh here, last 10 min: 3.2 packets/min heard. Normal for this site."


def config(**changes):
    base = dict(mode="PILOT", live_help=True, live_commands=True, operator_approved=True,
                pilot_companion_key=CONSOLE, pilot_companion_name="Demo-Relay", users={HANDSET: "Tester"},
                meshdiag=True, wywo=True, linkiq=True, channels=("#austin",), linktest_live="dm",
                dm_cooldown_seconds=0, user_per_10m=30, global_per_10m=30, global_per_day=1000,
                visitors="open", visitor_review=REVIEW)
    return Config(**(base | changes))


class VisitorTransport(RequestTransport):
    """Quotes and hands over like the station: the approved handset as before, a visitor by its own key.

    far: the visitor's radio is six or more relays away. As at the station, the quote for a flood
    that is a reply's first transmission then says that one more may follow it (flood_again),
    and no other quote says so.
    """

    def __init__(self, clock):
        super().__init__(clock)
        self.visitors_negotiated = "open"
        self.visitor_keys = frozenset()
        self.refusals = []
        self.asked = []
        self.sent = []
        self.stamps = []
        self.tag = 5000
        self.far = False
        self.later = set()                       # flood ids that are a reply's second transmission

    def answers_visitor(self, key):
        return self.visitors_negotiated == "open" or (
            self.visitors_negotiated == "named" and key in self.visitor_keys)

    def quote(self, key, text, timestamp, *, request_id, visitor=False, flood_fallback=False):
        if not visitor:
            return super().quote(key, text, timestamp, request_id=request_id)
        self.asked.append((key, text, request_id))
        if not flood_fallback:
            self.later.add(pilot_requests.flood_retry_id(request_id))
        if self.refusals:
            return {"learned_directed": False, "refusal": self.refusals.pop(0)}
        self.tag += 1
        again = {"flood_again": True} if flood_fallback and self.far and request_id not in self.later else {}
        return {"estimated_ms": 460, "local_tx_pct": 3.0, "learned_directed": not flood_fallback, "resources_ok": True,
                "is_flood": flood_fallback, "flood_fallback": flood_fallback,
                "queue_clear": True, "expected_ack": self.tag, "observed_at": self.clock(), **self.overrides, **again}

    def send_directed(self, key, text, timestamp, quote, *, request_id, visitor=False, flood_fallback=False):
        if not visitor:
            return super().send_directed(key, text, timestamp, quote, request_id=request_id)
        if not flood_fallback:
            # A flood that follows this directed reply is the reply's second transmission.
            self.later.add(pilot_requests.flood_fallback_id(request_id))
        self.sent.append((key, text, request_id, quote["expected_ack"]))
        self.stamps.append(timestamp)
        return {"sent": True, "expected_ack": quote["expected_ack"], "is_flood": flood_fallback,
                "flood_fallback": flood_fallback, **self.result}


class Settings(unittest.TestCase):
    def test_off_by_default_and_each_stage_needs_what_it_uses(self):
        self.assertEqual(Config().visitors, "off")
        self.assertEqual(VISITOR_STAGES, ("off", "count", "shadow", "named", "open"))
        for stage in ("count", "shadow"):
            self.assertEqual(config(visitors=stage, visitor_review="").visitors, stage)
        self.assertEqual(config(visitors="named", visitor_review="", visitor_keys=[VISITOR]).visitor_keys, [VISITOR])
        self.assertEqual(config().visitors, "open")
        bad = [
            dict(visitors="everyone"), dict(visitors=True), dict(visitors=None),
            # Only on a commissioned command service, and replies only where link tests are live.
            dict(visitors="count", visitor_review="", live_commands=False, linktest_live=None, wywo=False,
                 linkiq=False, channels=()),
            dict(visitors="shadow", visitor_review="", linktest_live=None),
            dict(linktest_live=None),
            # The named stage lists one to four other people by full key, and no other stage lists any.
            dict(visitors="named", visitor_review=""),
            dict(visitors="named", visitor_review="", visitor_keys=[VISITOR[:12]]),
            dict(visitors="named", visitor_review="", visitor_keys=[HANDSET]),
            dict(visitors="named", visitor_review="", visitor_keys=[CONSOLE]),
            dict(visitors="named", visitor_review="", visitor_keys=[VISITOR, VISITOR]),
            dict(visitors="named", visitor_review="", visitor_keys=[f"{n:02x}" * 32 for n in range(1, 6)]),
            dict(visitor_keys=[VISITOR]),
            dict(visitors="shadow", visitor_review="", visitor_keys=[VISITOR]),
            # Open needs the operator's written review, and only open carries one.
            dict(visitor_review=""), dict(visitor_review="   "), dict(visitor_review=7),
            dict(visitors="shadow"), dict(visitors="named", visitor_keys=[VISITOR]),
        ]
        for changes in bad:
            with self.subTest(**changes), self.assertRaises(ValueError):
                config(**changes)
        with self.assertRaises(ValueError):
            Config(visitors="count")

    def test_limits_default_to_the_plan_and_stay_inside_their_bounds(self):
        cfg = config()
        self.assertEqual({name: cfg.visitor_limit(name) for name in VISITOR_LIMITS},
                         {"per_10m": 3, "per_day": 10, "all_per_10m": 6, "all_per_day": 60, "new_per_hour": 10,
                          "new_per_day": 30, "welcomes_per_hour": 2, "welcomes_per_day": 6})
        for name, (default, low, high) in VISITOR_LIMITS.items():
            self.assertLessEqual(low, default)
            ceilings = {"per_10m": 12, "per_day": 40, "all_per_10m": 20}
            self.assertEqual(high, ceilings.get(name, default * 2), name)
            self.assertEqual(config(visitor_limits={name: high}).visitor_limit(name), high)
            for value in (low - 1, high + 1, 1.0, True, "3", None):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    config(visitor_limits={name: value})
        with self.assertRaises(ValueError):
            config(visitor_limits={"per_minute": 1})
        with self.assertRaises(ValueError):
            config(visitor_limits=[3])
        # Welcomes can be switched off altogether.
        self.assertEqual(config(visitor_limits={"welcomes_per_hour": 0}).visitor_limit("welcomes_per_hour"), 0)

    def test_the_numbers_shared_with_the_station_plugin_are_equal(self):
        self.assertEqual(visitors.VISITOR_FOLLOW_UPS, pilot_requests.VISITOR_FOLLOW_UPS)
        self.assertEqual(features.VISITOR_PAGES, visitors.VISITOR_FOLLOW_UPS)
        self.assertLessEqual(visitors.VISITOR_FOLLOW_UPS, pilot_requests.FOLLOW_UPS)
        self.assertEqual(visitors.WELCOME_AFTER, visitor_events.WELCOME_AFTER)
        self.assertEqual(visitor_events.STAGES, VISITOR_STAGES[1:])
        self.assertGreaterEqual(visitors.MAX_INBOX_REQUESTS, visitor_events.ALL_KEYS)
        # The station passes more than the worker's widest setting answers, so its limit never decides.
        self.assertGreater(visitor_events.PER_KEY, VISITOR_LIMITS["per_10m"][2])
        self.assertGreater(visitor_events.ALL_KEYS, VISITOR_LIMITS["all_per_10m"][2])
        self.assertGreater(visitor_events.FOLLOW_UP_GRANTS, VISITOR_LIMITS["welcomes_per_hour"][2])
        # A reply waits less long than the station keeps its opportunity open, and a welcome
        # ends before its follow-ups do.
        self.assertLess(WAIT_SECONDS + 10, pilot_requests.GRANT_SECONDS)
        self.assertLess(visitors.TOUR_SECONDS, pilot_requests.FOLLOW_UP_SECONDS)
        self.assertEqual(visitors.GRACE_SECONDS, REQUEST_GRACE_SECONDS)
        self.assertEqual(features.VISITOR_UNSURE_LEAD, prompt.UNSURE_LEAD)
        # The station offers a reply's second flood only while the desk would still ask for it,
        # so it holds the desk's number (tests/test_tour.py compares the approved handset's).
        self.assertEqual(pilot_requests.WORKER_HOLD, WAIT_SECONDS)


class Commissioning(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.staged = self.root / "staged"
        self.staged.mkdir()
        self.cfg = {"mode": "PILOT", "users": {HANDSET: "Tester"}, "channels": ["#austin"], "live_help": True,
                    "live_commands": True, "operator_approved": True, "pilot_companion_name": "Demo-Relay",
                    "pilot_companion_key": CONSOLE, "linktest_live": "dm"}
        self.policy = {"mode": "commands-v1", "live_commands": True, "peer": HANDSET, "alias": "Tester",
                       "station": CONSOLE, "name": "Demo-Relay", "channels": ["#austin"], "token": "synthetic",
                       "linktest_live": "dm"}
        (self.root / "openhop-token").write_text("synthetic")
        self.review = self.root / "visitors-review.txt"
        self.review.write_text(REVIEW + "\n")
        self.write()

    def write(self):
        for name, data in (("commands.json", self.cfg), ("command-policy.json", self.policy)):
            (self.root / name).write_text(json.dumps(data))

    def staged_files(self):
        return tuple(json.loads((self.staged / name).read_text()) for name in ("commands.json", "command-policy.json"))

    def restage(self):
        for name in ("commands.json", "command-policy.json"):
            (self.staged / name).unlink(missing_ok=True)

    def test_each_stage_is_written_to_both_files_and_an_upgrade_keeps_it(self):
        # A station commissioned before the option existed reads as off and stays off.
        validate_config(self.root, self.staged)
        self.assertEqual(self.staged_files(), (self.cfg, self.policy))
        for stage, extra, fields in (
                ("count", [], {"visitors": "count"}),
                ("shadow", [], {"visitors": "shadow"}),
                ("named", [VISITOR, SECOND], {"visitors": "named", "visitor_keys": [VISITOR, SECOND]}),
                ("open", [str(self.review)], {"visitors": "open", "visitor_review": REVIEW})):
            self.restage()
            validate_config(self.root, self.staged, channels=extra, visitors=stage)
            cfg, policy = self.staged_files()
            self.assertEqual((cfg, policy), (self.cfg | fields, self.policy | fields), stage)
            self.assertEqual(Config(**cfg).visitors, stage)
            # The next upgrade and every boot find the two files in agreement.
            again = self.root / f"again-{stage}"
            again.mkdir()
            for name, data in (("commands.json", cfg), ("command-policy.json", policy)):
                (again / name).write_text(json.dumps(data))
            (again / "openhop-token").write_text("synthetic")
            validate_config(again)
            # Switching off removes every trace of it from both files.
            (again / "staged").mkdir()
            validate_config(again, again / "staged", visitors="off")
            self.assertEqual(json.loads((again / "staged" / "commands.json").read_text()), self.cfg)
            self.assertEqual(json.loads((again / "staged" / "command-policy.json").read_text()), self.policy)

    def test_a_stage_the_two_files_disagree_on_is_refused(self):
        for cfg, policy in (({"visitors": "count"}, {}), ({}, {"visitors": "count"}),
                            ({"visitors": "count"}, {"visitors": "shadow"}),
                            ({"visitors": "named", "visitor_keys": [VISITOR]},
                             {"visitors": "named", "visitor_keys": [SECOND]}),
                            ({"visitors": "open", "visitor_review": REVIEW},
                             {"visitors": "open", "visitor_review": REVIEW + " Changed."})):
            with self.subTest(cfg=cfg, policy=policy):
                saved = self.cfg, self.policy
                self.cfg, self.policy = self.cfg | cfg, self.policy | policy
                self.write()
                with self.assertRaises(ValueError):
                    validate_config(self.root)
                self.cfg, self.policy = saved
                self.write()

    def test_wrong_use_of_the_option_writes_nothing(self):
        blank = self.root / "blank.txt"
        blank.write_text("  \n")
        for kwargs in (dict(visitors="named"), dict(visitors="named", channels=[HANDSET]),
                       dict(visitors="named", channels=[VISITOR[:8]]), dict(visitors="open"),
                       dict(visitors="open", channels=[str(blank)]),
                       dict(visitors="open", channels=[str(self.review), str(self.review)]),
                       dict(visitors="count", channels=[VISITOR]), dict(visitors="shadow", channels=["#austin"]),
                       dict(visitors="count", linktest_live="dm"), dict(visitors="count", trial_channel="#testing"),
                       dict(visitors="count", manual_discovery="on")):
            with self.subTest(**kwargs), self.assertRaises((ValueError, OSError)):
                validate_config(self.root, self.staged, **kwargs)
            self.assertEqual(list(self.staged.iterdir()), [])
        # Replies to visitors need live link tests, at the station as in the worker.
        for data in (self.cfg, self.policy):
            del data["linktest_live"]
        self.write()
        with self.assertRaises(ValueError):
            validate_config(self.root, self.staged, visitors="shadow")
        validate_config(self.root, self.staged, visitors="count")

    def test_the_install_check_waits_for_the_stage_the_station_agreed_to(self):
        status = {"mode": "PILOT", "connected": True, "armed": False, "verified_trial_channel": None}
        policy = {"mode": "PILOT"}
        self.assertTrue(ready(status, disarmed=True, policy=policy))
        staged = policy | {"visitors": "shadow"}
        self.assertFalse(ready(status, disarmed=True, policy=staged))
        for visitors_status, expected in (({"negotiated": "shadow", "error": None}, True),
                                          ({"negotiated": None, "error": None}, False),
                                          ({"negotiated": "count", "error": None}, False),
                                          ({"negotiated": "shadow", "error": "KeyError"}, False), ("shadow", False)):
            self.assertIs(ready(status | {"visitors": visitors_status}, disarmed=True, policy=staged), expected)


class Wording(unittest.TestCase):
    def lines(self, cfg):
        return [line for line in (
            features.visitor_help(cfg), features.visitor_help(cfg, tour=False), *features.visitor_pages(cfg),
            *features.visitor_pages(cfg, welcome=True), features.visitor_intro(cfg), features.visitor_overview(cfg),
            features.visitor_approval(cfg), features.visitor_alive(cfg), features.visitor_pointer(cfg),
            features.visitor_greeting(welcome=True), features.visitor_greeting(welcome=False),
            features.VISITOR_HELP_PING, features.VISITOR_LEFT, features.VISITOR_LEAVE)]

    def test_every_line_fits_one_reply_and_names_only_what_a_visitor_can_use(self):
        usable = {"PING", "PATH", "MESH", "HELP", "TOUR", "LEAVE"}
        self.assertLessEqual(usable, REAL | {"PING", "PATH"})
        for name in ("Demo-Relay", "North Hill Water Tower Bot", "N" * 32):
            for mesh in (True, False):
                for limits in (None, {"per_10m": 1}, {"per_10m": 12}):
                    cfg = config(pilot_companion_name=name, meshdiag=mesh, visitor_limits=limits)
                    for line in self.lines(cfg):
                        with self.subTest(line=line):
                            self.assertTrue(line and line.isascii() and line.isprintable())
                            self.assertLessEqual(len(line.encode()), 120)
                            # A word in capitals is a command, and only one a visitor has.
                            self.assertEqual(set(CAPITALS.findall(line.replace(name, ""))) - usable, set())
                            if not mesh:
                                self.assertNotIn("MESH", line)
                    self.assertEqual(len(features.visitor_pages(cfg)), features.VISITOR_PAGES)
        cfg = config()
        self.assertEqual(features.visitor_pages(cfg), [
            "1/2: I'm Demo-Relay, a bot on this repeater. PING tells you how well I hear you. "
            "PATH shows the route your message took.",
            "2/2: MESH shows mesh traffic. HELP lists commands. Limit: 3 replies per 10 min. "
            "LEAVE deletes what I keep about you."])
        self.assertTrue(features.visitor_pages(cfg, welcome=True)[0].startswith("Welcome! 1/2: I'm Demo-Relay"))
        self.assertEqual(features.visitor_pages(cfg, welcome=True)[1], features.visitor_pages(cfg)[1])
        self.assertEqual(features.visitor_help(cfg),
                         "Send HELP and a topic: PING (link test), MESH (traffic). Or send TOUR. "
                         "Limit: 3 replies per 10 min.")
        self.assertNotIn("TOUR", features.visitor_help(cfg, tour=False))
        self.assertTrue(prompt.is_pointer(features.visitor_pointer(cfg)))
        # Nothing a visitor is told names what the approved handset alone can use.
        for line in self.lines(cfg):
            for word in ("LINK", "REG", "WYWO", "CHAT", "MULTI", "HEALTH"):
                self.assertNotIn(word, line)

    def test_a_question_about_the_station_gets_a_visitors_line(self):
        cfg = config()
        approval = features.visitor_approval(cfg)
        for question, kind, part in (
                ("how do i test my signal", "fact", "Send PING"),
                ("what does path do", "fact", "Send PATH"),
                ("how busy is the mesh", "fact", "Send MESH"),
                ("what can you do", "overview", "I can test your signal (PING), show your route (PATH)"),
                ("is there a list of commands", "overview", "Send HELP for more"),
                ("what do you keep about me", "fact", "Send LEAVE"),
                ("how do i sign up for held replies", "approval", approval),
                ("what is wywo", "approval", approval),
                ("what is the multi command", "approval", approval),
                ("how do i see my link history", "approval", approval)):
            found, text = features.visitor_describe(question, cfg)
            self.assertEqual(found, kind, question)
            self.assertIn(part, text, question)
        for question in ("what is the capital of texas", "tell me a joke", "hello"):
            self.assertEqual(features.visitor_describe(question, cfg), (None, ""))
        self.assertEqual(features.visitor_describe("what else", cfg, "help")[0], "overview")


class DeskCase(unittest.TestCase):
    def setUp(self):
        self.now, self.sequence = 1_800_000_000.0, 0
        self.clock = lambda: self.now
        self.db = connect()
        self.addCleanup(self.db.close)
        self.cfg = self.settings()
        self.cmd = Commands(self.db, self.cfg, self.clock)
        self.gov = Governor(self.db, self.cfg, self.cmd, self.clock)
        self.transport = VisitorTransport(self.clock)
        self.live = LiveHelp(self.gov, self.transport, CONSOLE, mesh_summary=lambda: MESH)
        self.live.arm()
        shadow = Shadow(self.db, {}, clock=self.clock)
        self.linktest = LinkTest(bot_name="Demo-Relay", site="G3", clock=self.clock)
        self.desk = self.new_desk(context=shadow.context, mesh_summary=lambda: MESH, reference=lambda: None)

    def new_desk(self, **kwargs):
        desk = VisitorDesk(self.gov, self.transport, CONSOLE, linktest=self.linktest, **kwargs)
        self.addCleanup(desk.shadow.db.close)
        return desk

    def settings(self, **changes):
        return config(**changes)

    def set_limits(self, **limits):
        self.cfg = self.gov.config = self.cfg.updated({"visitor_limits": limits})

    def message(self, text, key=VISITOR, *, question=None, follow_ups=None, shadow=False, observed=True):
        self.sequence += 1
        request = f"{self.sequence:064x}"
        event = dict(type="visitor", verified=True, public_key=key, recipient_key=CONSOLE, request_id=request,
                     text="LLM ASK" if question else text, received_at=self.now)
        if question:
            event["question"] = question
        if follow_ups:
            event["follow_ups"] = follow_ups
        if shadow:
            event["shadow"] = True
        if observed:
            reception = f"{self.sequence:032x}"
            event.update(packet_id=request, reception_id=reception, observation=dict(
                verified=True, source="sx1262_rx", request_id=request, packet_id=request, reception_id=reception,
                public_key=key, route="direct", hops=0, snr_db=-3.5, rssi_dbm=-92))
        return event

    def say(self, text=None, key=VISITOR, **fields):
        """One message through the desk: (decision, the reply that went to the radio or None)."""
        before = len(self.transport.sent)
        decision = self.desk.offer(self.message(text, key, **fields))
        if decision != "QUEUED":
            return decision, None
        self.now += 1.1
        decision = self.desk.step()
        sent = self.transport.sent[before:]
        return decision, (sent[-1][1] if sent else None)

    def ack(self, index=-1):
        return self.desk.acknowledge(self.transport.sent[index][3])

    def answered(self, text=None, key=VISITOR, **fields):
        """A message that is answered and whose reply is acknowledged. Returns the reply."""
        decision, reply = self.say(text, key, **fields)
        self.assertEqual(decision, "IN_FLIGHT", text or fields.get("question"))
        self.assertTrue(self.ack())
        return reply

    def flooded(self, text="LLM PING", key=VISITOR, far=True, **fields):
        """A message whose reply goes out as a flood in place of the directed packet, with no
        receipt yet. The station refuses the directed quote and offers the flood, as it does
        with no way back to the person or with one of six relays or more (FAR_RELAYS in
        deploy/live/pilot_requests.py). far: the person is that far away, so the station says
        that this flood may be followed by one more. Returns the message's request id and the reply."""
        asked = len(self.transport.asked)
        self.transport.refusals, self.transport.far = [visitors.NO_ROUTE], far
        decision, reply = self.say(text, key, **fields)
        self.assertEqual(decision, "IN_FLIGHT", text or fields.get("question"))
        original = self.transport.asked[asked][2]
        self.assertEqual(self.transport.sent[-1][:3], (key, reply, pilot_requests.flood_fallback_id(original)))
        return original, reply

    def transmissions(self, key=VISITOR):
        """What the ledger holds of one person, oldest first: the kind and the state of each transmission."""
        return [tuple(row) for row in self.db.execute(
            "SELECT kind, state FROM visitor_replies WHERE ref=? ORDER BY created", (self.desk._ref(key),))]

    def counts(self):
        return self.desk.status()["today"]

    def floods(self, more=0):
        """How many flooded replies the shared limit holds, after adding some of other people's."""
        with self.db:
            for n in range(more):
                visitors.mark_reply_flood(self.db, self.now, f"other{n}")
        row = self.db.execute("SELECT value FROM settings WHERE key='reply_floods'").fetchone()
        return len(json.loads(row[0])) if row else 0

    def stored(self):
        """Everything in the database, as text."""
        tables = [row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return json.dumps({table: [tuple(row) for row in self.db.execute(f"SELECT * FROM {table}")]
                           for table in tables}, default=str)


class GuestChatDesk(DeskCase):
    def settings(self, **changes):
        return config(ai=True, visitor_limits={"per_10m": 12, "all_per_10m": 20, "per_day": 20}, **changes)

    def setUp(self):
        super().setUp()
        self.model = MagicMock()
        self.enabled = True
        self.approved = chat.Chat(self.db, self.model, available=lambda: self.enabled, room=lambda: None,
                                  clock=self.clock, stamp=self.clock)
        self.desk = self.new_desk(chat=self.approved)

    def test_opt_in_is_local_to_one_guest_without_registration_or_welcome(self):
        self.assertIn("off", self.answered("HELP CHAT"))
        self.assertIn("CHAT ON", self.answered(question="CHAT"))
        self.assertEqual(self.answered(question="CHAT ON", follow_ups=2), chat.GUEST_ON)
        self.assertFalse(self.desk.runs)
        self.assertEqual(self.answered(question="chat status"), chat.STATUS_ON)
        self.assertIn("CHAT ON", self.answered(key=SECOND, question="CHAT"))
        self.assertIn("approval", self.answered("LINK ON"))
        self.assertIn("approval", self.answered("LLM HEALTH"))
        self.assertEqual(self.answered(question="tell me a story", key=SECOND), features.visitor_pointer(self.cfg))
        self.assertFalse(self.approved.on(VISITOR))
        self.model.submit.assert_not_called()
        self.assertEqual(self.db.execute("SELECT count(*) FROM registrations").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM chat_optin").fetchone()[0], 0)

    def test_waiting_does_not_block_others_and_radio_retry_reuses_the_model_answer(self):
        self.answered(question="chat on")
        future = self.model.submit.return_value = Future()
        self.assertEqual(self.say(question="Imagine a purple horse", follow_ups=2), (None, None))
        self.assertIn("PING", self.answered("HELP", key=SECOND))
        self.assertEqual(self.desk.status()["waiting"], 1)
        future.set_result("It dances on the moon.")
        self.transport.refusals = [BUSY]
        self.assertEqual(self.desk.step(), WAIT)
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][:2], (VISITOR, "AI: It dances on the moon."))
        self.assertTrue(self.ack())
        self.assertFalse(self.desk.runs)
        self.model.submit.assert_called_once()
        for secret in (VISITOR, "purple horse", "dances on the moon"):
            self.assertNotIn(secret, self.stored())
            self.assertNotIn(secret, json.dumps(self.desk.status()))

    def test_a_model_answer_flooded_first_is_flooded_again_without_asking_the_model_again(self):
        self.answered(question="chat on")
        future = self.model.submit.return_value = Future()
        self.assertEqual(self.say(question="Imagine a purple horse"), (None, None))
        future.set_result("It dances on the moon.")
        self.transport.refusals, self.transport.far = [visitors.NO_ROUTE], True
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        original = self.transport.asked[-2][2]
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        # The second flood carries the words the model gave for the first.
        self.assertEqual([sent[1:3] for sent in self.transport.sent[-2:]],
                         [("AI: It dances on the moon.", pilot_requests.flood_fallback_id(original)),
                          ("AI: It dances on the moon.", pilot_requests.flood_retry_id(original))])
        self.assertEqual(self.model.submit.call_count, 1)

    def test_privacy_and_station_commands_bypass_the_model(self):
        self.answered(question="chat on")
        for question in ("any messages for me?", "WYWO PAIR 123456abcdef", "abcdef345678", "WYWO UNPAIR",
                         "what can you do?", "can you hear me?"):
            self.assertFalse(self.answered(question=question).startswith("AI:"), question)
        self.model.submit.assert_not_called()
        self.assertEqual(self.answered(question="AI OFF"), chat.OFF)
        self.assertIn("off", self.answered(question="chat"))

    def test_stop_while_answering_prevents_delivery_and_history_even_at_a_limit(self):
        self.answered(question="chat on")
        pending = self.model.submit.return_value = Future()
        pending.set_running_or_notify_cancel()
        self.assertEqual(self.say(question="Tell me a tiny space story"), (None, None))
        self.set_limits(per_10m=1)
        self.assertEqual(self.say(question="chat off"), ("visitor limit", None))
        pending.set_result("too late")
        self.now += 3
        self.assertIsNone(self.desk.step())
        self.assertEqual(len(self.transport.sent), 1)
        self.assertFalse(self.desk.chat.turns)

    def test_disable_pause_disconnect_and_leave_end_guest_chat(self):
        for action in ("off", "pause", "disconnect", "leave", "forget", "expire"):
            with self.subTest(action=action):
                self.answered(question="CHAT ON")
                pending = self.model.submit.return_value = Future()
                self.assertEqual(self.say(question="what about Mars?"), (None, None))
                if action == "off":
                    self.enabled = False
                    self.desk.step()
                    self.enabled = True
                elif action == "pause":
                    self.desk.pause(True)
                    self.desk.pause(False)
                elif action == "disconnect":
                    self.desk.disconnected()
                elif action == "leave":
                    self.answered("LEAVE")
                elif action == "forget":
                    self.desk.forget(VISITOR)
                else:
                    self.now += 601
                    self.desk.step()
                self.assertTrue(pending.cancelled())
                self.assertFalse(self.desk.chat.turns)
                self.assertFalse(self.desk.busy())
                self.now += 700

    def test_queued_and_disallowed_guests_never_start_inference(self):
        shadow = self.message(None, question="CHAT ON", shadow=True)
        self.assertEqual(self.desk.offer(shadow), "SHADOW")
        self.assertFalse(self.desk.chat.turns)
        self.answered(question="CHAT ON")
        self.set_limits(per_10m=1)
        self.assertEqual(self.say(question="tell me a story"), ("visitor limit", None))
        self.set_limits(per_10m=6)
        self.assertEqual(self.desk.offer(self.message(None, question="tell me a story")), "QUEUED")
        self.transport.visitors_negotiated = "shadow"
        self.now += 3
        self.assertEqual(self.desk.step(), "disconnected before reply")
        self.model.submit.assert_not_called()

    def test_no_model_prompt_on_chat_replay_or_expired_opt_in(self):
        begin = self.message(None, question="chat on")
        self.assertEqual(self.desk.offer(begin), "QUEUED")
        self.desk.stale(self.message(None, question="chat off"))
        self.assertFalse(self.desk.chat.turns)
        self.assertFalse(self.desk.jobs)
        self.assertEqual(self.desk.offer(begin), "duplicate request")
        self.answered(question="chat on")
        self.now += 601
        self.assertEqual(self.answered(question="tell me a joke"), features.visitor_pointer(self.cfg))
        self.model.submit.assert_not_called()

    def test_inference_timeout_and_last_permitted_reply(self):
        self.set_limits(per_10m=2)
        self.answered(question="CHAT ON")
        future = self.model.submit.return_value = Future()
        self.assertEqual(self.say(question="knock knock"), (None, None))
        self.now += 13
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertTrue(future.cancelled())
        self.assertIn(chat.NO_ANSWER, self.transport.sent[-1][1])
        self.assertIn("limit reached", self.transport.sent[-1][1])


class Desk(DeskCase):
    def test_g3_last_reply_gives_the_rolling_wait_without_an_extra_packet(self):
        self.set_limits(per_10m=12, all_per_10m=20, per_day=20, all_per_day=120)
        for _ in range(11):
            self.assertNotIn("Wait", self.answered("MESH"))
        self.now += 180
        self.assertEqual(self.answered("MESH"), MESH + " Reply limit reached. Wait 7m.")
        for _ in range(3):
            self.assertEqual(self.say("HELP"), ("visitor limit", None))
        self.assertEqual((len(self.transport.sent), self.desk.status()["replies_10m"]), (12, 12))
        # Another radio can use the shared pool. It also gets the projected wait,
        # without changing when the original radio's first slot opens.
        for _ in range(7):
            self.assertNotIn("Wait", self.answered("MESH", SECOND))
        self.assertEqual(self.answered("MESH", SECOND), MESH + " Shared reply limit reached. Wait 7m.")
        self.assertEqual(self.say("MESH", OTHER), ("all visitors limit", None))
        self.assertEqual(len(self.transport.sent), 20)
        self.now = 1_800_000_000.0 + 601.1
        self.answered("MESH")

    def test_raising_the_daily_limit_keeps_existing_replies_and_reopens_one_slot_at_a_time(self):
        start = self.now
        for cap, wait in ((20, "23h41m"), (40, "23h21m")):
            self.set_limits(per_10m=12, all_per_10m=20, per_day=cap, all_per_day=120)
            # One request per minute keeps the ten-minute windows below their caps.
            for minute in range(cap - 20, cap):
                self.now = start + minute * 60
                reply = self.answered("MESH")
                notice = f" Daily reply limit reached. Wait {wait}." if minute == cap - 1 else ""
                self.assertEqual(reply, MESH + notice)
            self.assertEqual(self.say("MESH"), ("visitor limit", None))
            self.assertEqual(len(self.transport.sent), cap)

        self.assertEqual(self.answered("MESH", SECOND), MESH)
        first = self.db.execute("SELECT min(created) FROM visitor_replies").fetchone()[0]
        self.now = first + 86400 - 1
        self.assertEqual(self.say("MESH"), ("visitor limit", None))
        self.now += 1
        self.assertEqual(self.answered("MESH"), MESH + " Daily reply limit reached. Wait 59s.")
        self.assertEqual(self.say("MESH"), ("visitor limit", None))

    def test_daily_wait_wins_and_retries_do_not_move_the_deadline(self):
        self.set_limits(per_10m=2, per_day=3, all_per_10m=2)
        self.answered("MESH")
        self.now += 3720
        self.answered("MESH")
        event = self.message("MESH") | {"request_retry_after": 39}
        self.assertEqual(self.desk.offer(event), "QUEUED")
        self.now += 2
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][1], MESH + " Daily reply limit reached. Wait 22h58m.")
        self.assertTrue(self.ack())
        self.desk = self.new_desk()
        self.now += 601
        self.assertEqual(self.say("HELP"), ("visitor limit", None))
        self.now = 1_800_000_000.0 + 86401.1
        self.answered("HELP")

    def test_request_warning_is_timed_at_handoff_and_can_expire_while_queued(self):
        self.transport.refusals.append(BUSY)
        event = self.message("MESH") | {"request_retry_after": 69}
        self.assertEqual(self.desk.offer(event), "QUEUED")
        self.now += 2
        self.assertEqual(self.desk.step(), WAIT)
        self.assertIn("Wait 2m.", self.transport.asked[-1][1])
        self.now += 15.25
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][1], MESH + " Request limit reached. Wait 52s.")
        self.assertTrue(self.ack())
        self.now += 600
        self.assertEqual(self.desk.offer(self.message("MESH") | {"request_retry_after": 1}), "QUEUED")
        self.now += 2
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][1], MESH)

    def test_last_request_can_warn_even_if_the_question_would_be_silent(self):
        event = self.message(None, question="thanks") | {"request_retry_after": 94}
        self.assertEqual(self.desk.offer(event), "QUEUED")
        self.now += 2
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][1], "Request limit reached. Wait 2m.")
        self.assertTrue(self.ack())
        self.assertEqual(self.desk.status()["replies_10m"], 1)
        self.assertEqual(self.desk.offer(event), "duplicate request")

    def test_shared_day_and_carried_replies_use_actual_slot_times(self):
        self.set_limits(per_10m=2, all_per_day=4)
        self.answered("MESH")
        self.now += 120
        self.answered("LEAVE")
        self.assertEqual(self.answered("MESH"), MESH + " Reply limit reached. Wait 8m.")
        self.now += 601
        self.assertEqual(self.answered("MESH", SECOND), MESH + " Shared daily limit reached. Wait 23h48m.")
        self.assertEqual(self.say("MESH"), ("all visitors limit", None))

    def test_flood_fallback_repeats_the_reply_and_counts_as_one_answer_and_two_transmissions(self):
        for command, key in (("LLM PING", VISITOR), ("MESH", SECOND)):
            start = len(self.transport.sent)
            self.assertEqual(self.say(command, key, follow_ups=2)[0], "IN_FLIGHT")
            text, original = self.transport.sent[-1][1:3]
            self.now += ACK_WINDOW - 1
            self.assertIsNone(self.desk.step())
            self.now += 1
            self.assertEqual(self.desk.step(), "IN_FLIGHT")
            # The same words and the same timestamp, under the flood's own request id.
            self.assertEqual(self.transport.sent[-1][:3], (key, text, pilot_requests.flood_fallback_id(original)))
            self.assertEqual(self.transport.stamps[-1], self.transport.stamps[-2])
            self.assertFalse(self.desk.runs)
            # Two transmissions, for the person's ten minutes, the limits for all visitors and
            # the airtime. One message answered, for the person's day.
            self.assertEqual(self.desk.ledger.own(self.desk._ref(key), self.now), (2, 1))
            self.assertEqual(self.desk.ledger.sent(self.desk._ref(key), self.now), (2, 2))
            self.assertEqual(self.desk.ledger.pool(self.now)[:3], (start + 2, start + 2, 460 * (start + 2)))
            self.assertEqual([row[0] for row in self.db.execute(
                "SELECT kind FROM visitor_replies WHERE ref=? ORDER BY created", (self.desk._ref(key),))],
                ["reply", "resend"])
            # A flood is sent once.
            self.now += 25
            self.assertIsNone(self.desk.step())
            self.assertFalse(self.desk.busy())
        # With the shared limit full nobody's reply is flooded, with or without a route.
        self.assertEqual(self.floods(FLOODS_ALL - 2), FLOODS_ALL)
        self.transport.refusals = [visitors.NO_ROUTE]
        self.assertEqual(self.say("LLM PING", OTHER), (WAIT, None))
        self.assertEqual(self.say("HELP", "d7" * 32)[0], "IN_FLIGHT")
        self.assertFalse(self.desk.fallbacks)
        self.assertEqual(len(self.transport.sent), 5)
        self.assertEqual(self.counts()["reply_floods"], 2)
        self.assertNotIn(VISITOR, self.stored())

    def test_missing_route_reply_is_flooded_with_the_same_words_and_its_welcome_follows(self):
        self.transport.refusals = [visitors.NO_ROUTE]
        decision, text = self.say("LLM PING", follow_ups=2)
        self.assertEqual(decision, "IN_FLIGHT")
        original = self.transport.asked[0][2]
        fallback = pilot_requests.flood_fallback_id(original)
        self.assertEqual(self.transport.asked, [(VISITOR, text, original), (VISITOR, text, fallback)])
        self.assertEqual(self.transport.sent[0][:3], (VISITOR, text, fallback))
        # A flooded reply has no second flood behind it.
        self.assertFalse(self.desk.fallbacks)
        # It is the first reply to the message, and the welcome follows its receipt directed.
        decision, sent = self.follow()
        self.assertEqual((decision, sent[0][2]), ("IN_FLIGHT", follow_up_id(original, 1)))
        self.assertTrue(self.ack())
        self.assertEqual(self.counts()["reply_floods"], 1)
        self.assertEqual(self.desk.ledger.pool(self.now)[:3], (2, 2, 920))

    def test_missing_route_flood_of_any_command_waits_out_the_stations_route_grace(self):
        self.transport.refusals = [visitors.NO_ROUTE, "receipt pending", visitors.NO_ROUTE]
        self.assertEqual(self.say("MESH"), (WAIT, None))
        self.assertEqual(self.floods(), 0)
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        original = self.transport.asked[0][2]
        fallback = pilot_requests.flood_fallback_id(original)
        self.assertEqual([call[2] for call in self.transport.asked], [original, fallback, original, fallback])
        self.assertEqual(self.transport.sent, [(VISITOR, MESH, fallback, self.transport.sent[0][3])])
        self.assertTrue(self.ack())
        self.now += 30
        self.assertIsNone(self.desk.step())
        self.assertFalse(self.desk.busy())
        self.assertEqual((self.floods(), self.counts()["reply_floods"]), (1, 1))
        self.assertEqual(self.desk.ledger.pool(self.now)[:3], (1, 1, 460))

    def test_route_learned_during_missing_route_quote_still_goes_direct(self):
        self.transport.refusals = [visitors.NO_ROUTE, "direct route available"]
        self.assertEqual(self.say("LLM PING"), (WAIT, None))
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertTrue(self.ack())
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(self.transport.sent[0][2], self.transport.asked[0][2])
        self.assertNotIn("reply_floods", self.counts())

    def test_unsent_recovery_releases_its_cooldown_and_tries_the_original_route_again(self):
        self.transport.refusals = [visitors.NO_ROUTE]
        self.transport.result = {"sent": False, "untransmitted": True, "reason": "quote changed"}
        self.assertEqual(self.say("LLM PING")[0], WAIT)
        self.assertTrue(visitors.reply_flood_allowed(self.db, self.now))
        self.assertEqual(self.desk.ledger.pool(self.now)[:3], (0, 0, 0))
        original = self.transport.asked[0][2]
        self.assertEqual(self.transport.sent[0][2], pilot_requests.flood_fallback_id(original))
        self.transport.result = {}
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][2], original)
        self.assertTrue(self.ack())
        self.assertNotIn("reply_floods", self.counts())
        self.assertEqual(self.desk.ledger.pool(self.now)[:3], (1, 1, 460))

    def test_uncertain_flood_stays_in_the_shared_limit_and_never_retries(self):
        self.transport.refusals = [visitors.NO_ROUTE]
        self.transport.result = {"sent": False, "reason": "quote changed"}
        self.assertEqual(self.say("LLM PING")[0], "UNKNOWN_DELIVERY")
        self.assertFalse(self.ack())
        self.now += visitors.RETRY_SECONDS
        self.assertIsNone(self.desk.step())
        self.assertEqual(len(self.transport.sent), 1)
        self.desk = self.new_desk()
        self.assertEqual(self.floods(FLOODS_ALL - 1), FLOODS_ALL)
        self.assertFalse(visitors.reply_flood_allowed(self.db, self.now))
        self.assertEqual(self.desk.ledger.pool(self.now)[:3], (1, 1, 460))

    def test_cancelled_recovery_after_ack_timeout_never_repeats_the_directed_send(self):
        self.assertEqual(self.say("LLM PING")[0], "IN_FLIGHT")
        original = self.transport.sent[-1][2]
        self.transport.result = {"sent": False, "untransmitted": True, "reason": "local airtime changed"}
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), WAIT)
        self.assertTrue(visitors.reply_flood_allowed(self.db, self.now))
        self.assertEqual(self.desk.ledger.pool(self.now)[:3], (1, 1, 460))
        self.transport.result = {}
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertTrue(self.ack())
        fallback = pilot_requests.flood_fallback_id(original)
        self.assertEqual([call[2] for call in self.transport.asked], [original, fallback, fallback])
        self.assertEqual(len({call[1] for call in self.transport.asked}), 1)
        self.assertEqual(len(set(self.transport.stamps)), 1)
        self.assertEqual(self.desk.ledger.pool(self.now)[:3], (2, 2, 920))
        self.assertEqual(self.floods(), 1)

    def test_unrelated_receipt_cannot_erase_a_recovery_or_its_original_debit(self):
        self.assertEqual(self.say("LLM PING")[0], "IN_FLIGHT")
        tag = self.transport.sent[-1][3]
        for arrival in (self.now - 0.1, self.now + 0.1, True, "now", float("nan"), float("inf")):
            self.assertFalse(self.desk.acknowledge(tag, arrival))
        self.assertTrue(self.desk.ledger.in_flight(self.desk._ref(VISITOR)))
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertTrue(self.ack())
        self.assertEqual(self.counts()["reply_floods"], 1)

    def test_slow_ping_quote_cannot_extend_the_deadline(self):
        received = self.now
        self.assertEqual(self.say("LLM PING")[0], "IN_FLIGHT")
        self.now = received + WAIT_SECONDS - 0.25
        original = self.transport.quote

        def slow_quote(*args, **kwargs):
            self.now += 0.5
            return original(*args, **kwargs)

        with patch.object(self.transport, "quote", side_effect=slow_quote):
            self.assertEqual(self.desk.step(), "expired before reply")
        self.assertEqual(len(self.transport.sent), 1)
        self.assertTrue(visitors.reply_flood_allowed(self.db, self.now))

    def test_flood_fallback_cancelled_even_by_late_ack_after_busy_quote(self):
        self.assertEqual(self.say("LLM PING")[0], "IN_FLIGHT")
        self.now += ACK_WINDOW + 2
        self.transport.refusals = [BUSY]
        self.assertEqual(self.desk.step(), WAIT)
        self.assertFalse(self.ack())
        self.now += visitors.RETRY_SECONDS
        self.assertIsNone(self.desk.step())
        self.assertEqual(len(self.transport.sent), 1)

    def test_unconfirmed_handoff_and_newer_dm_do_not_trigger_floods(self):
        self.transport.result = {"sent": False}
        self.assertEqual(self.say("LLM PING")[0], "UNKNOWN_DELIVERY")
        self.now += 30
        self.assertIsNone(self.desk.step())
        self.transport.result = {}
        self.assertEqual(self.say("LLM PING")[0], "IN_FLIGHT")
        self.assertEqual(self.say("HELP")[0], WAIT)
        self.now += ACK_WINDOW + 3
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertTrue(self.ack())
        self.assertFalse(self.desk.busy())
        self.assertNotIn("reply_floods", self.counts())

    def test_flood_fallback_counts_for_the_persons_ten_minutes_and_not_their_day(self):
        ref = self.desk._ref(VISITOR)
        self.answered("LLM PING")
        self.assertEqual(self.say("LLM PING")[0], "IN_FLIGHT")
        self.assertEqual(self.desk.ledger.own(ref, self.now), (2, 2))
        # Its receipt never comes. The same answer sent again is one more transmission for
        # this person's ten minutes, as before, and no second answer for their day.
        self.now += ACK_WINDOW + 1
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.desk.ledger.own(ref, self.now), (3, 2))
        self.assertEqual(self.desk.ledger.pool(self.now)[:2], (3, 3))
        self.assertEqual(self.counts()["reply_floods"], 1)
        # Three transmissions in ten minutes: a new message from them is refused.
        self.now += ACK_WINDOW + 1
        self.assertIsNone(self.desk.step())
        self.assertEqual(self.say("LLM PING"), ("visitor limit", None))
        # The last answer a radio may have in ten minutes is not sent again past that limit.
        self.answered("LLM PING", SECOND)
        self.answered("LLM PING", SECOND)
        self.assertEqual(self.say("LLM PING", SECOND)[0], "IN_FLIGHT")
        self.now += ACK_WINDOW + 1
        self.assertEqual(self.desk.step(), "visitor limit")
        # With the limit for all visitors full, nobody else is answered either.
        self.assertEqual(self.desk.ledger.pool(self.now)[:2], (6, 6))
        self.assertEqual(self.say("LLM PING", OTHER)[0], "all visitors limit")
        self.assertEqual(self.counts()["reply_floods"], 1)

    def test_a_guests_answers_are_sent_again_at_most_half_as_often_as_a_day_allows(self):
        """A radio whose receipts never come back takes no more of what all visitors share in
        ten minutes than before, and does not lose half its day's answers either."""
        self.set_limits(per_10m=4, per_day=6, all_per_10m=20)
        ref = self.desk._ref(VISITOR)

        def unconfirmed():
            """One message whose answer gets no receipt: what became of the answer, and of the
            flood that follows it when its time is up."""
            answer = self.say("LLM PING")[0]
            if answer != "IN_FLIGHT":
                return answer, None
            self.now += ACK_WINDOW + 1
            flood = self.desk.step()
            # No receipt comes for the flood either, and the next answer waits for neither.
            self.now += ACK_WINDOW + 1
            self.desk.step()
            return answer, flood

        # Ten minutes hold four transmissions: two answers, each sent twice.
        self.assertEqual([unconfirmed() for _ in range(3)],
                         [("IN_FLIGHT", "IN_FLIGHT"), ("IN_FLIGHT", "IN_FLIGHT"), ("visitor limit", None)])
        self.assertEqual((self.desk.ledger.own(ref, self.now), self.desk.ledger.resent(ref, self.now)), ((4, 2), (2, 2)))
        self.assertEqual(self.desk.ledger.pool(self.now)[:2], (4, 4))
        # A day's six answers get three floods, however they are spread.
        self.now += 700
        self.assertEqual(unconfirmed(), ("IN_FLIGHT", "IN_FLIGHT"))
        self.now += 700
        self.assertEqual(unconfirmed(), ("IN_FLIGHT", "visitor limit"))
        self.assertEqual((self.desk.ledger.own(ref, self.now), self.desk.ledger.resent(ref, self.now)), ((1, 4), (0, 3)))
        # Someone else's are their own.
        self.assertEqual(self.say("LLM PING", SECOND)[0], "IN_FLIGHT")
        self.now += ACK_WINDOW + 1
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.counts()["reply_floods"], 4)
        self.assertEqual(self.counts()["refused:visitor limit"], 2)

    def test_a_leave_keeps_the_ten_minutes_of_answers_sent_again(self):
        """LEAVE erases the day, and the person's ten minutes hold across it, floods included."""
        self.set_limits(per_10m=4, per_day=10, all_per_10m=20)
        self.assertEqual(self.say("LLM PING")[0], "IN_FLIGHT")
        self.now += ACK_WINDOW + 1
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.now += ACK_WINDOW + 1
        self.assertIsNone(self.desk.step())
        self.assertEqual(self.say("LEAVE")[0], "IN_FLIGHT")
        self.assertTrue(self.ack())
        self.answered("LLM PING")
        # Four in ten minutes: an answer, its flood, and an answer after the LEAVE, with the
        # LEAVE's own line counted for everyone and not for the person.
        self.assertEqual(self.say("LLM PING"), ("IN_FLIGHT", self.transport.sent[-1][1]))
        self.assertEqual(self.say("LLM PING"), ("visitor limit", None))

    def test_flood_fallback_is_not_sent_after_a_disconnect(self):
        self.assertEqual(self.say("LLM PING", SECOND)[0], "IN_FLIGHT")
        self.desk.disconnected()
        self.now += ACK_WINDOW + 1
        self.assertIsNone(self.desk.step())
        self.assertNotIn("reply_floods", self.counts())

    def test_a_directed_reply_and_its_one_flood_are_followed_by_nothing(self):
        """A reply goes out twice at most. For a directed reply the second time is its one flood,
        and nothing follows that. It was so before a flooded reply could be flooded again."""
        self.assertEqual(self.say("LLM PING")[0], "IN_FLIGHT")
        text, original = self.transport.sent[-1][1:3]
        flood = pilot_requests.flood_fallback_id(original)
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][:3], (VISITOR, text, flood))
        self.assertEqual(self.transmissions(), [("reply", "UNKNOWN_DELIVERY"), ("resend", "IN_FLIGHT")])
        # Nothing stands behind a flood that followed another transmission.
        self.assertFalse(self.desk.busy())
        # Its receipt never comes either. Nothing more is sent, or even asked for, in the time
        # the message has or after it.
        for _ in range(WAIT_SECONDS + ACK_WINDOW):
            self.now += 1
            self.assertIsNone(self.desk.step())
        self.assertEqual(self.transmissions(), [("reply", "UNKNOWN_DELIVERY"), ("resend", "UNKNOWN_DELIVERY")])
        self.assertEqual([call[2] for call in self.transport.asked], [original, flood])
        self.assertEqual((len(self.transport.sent), self.floods(), self.counts()["reply_floods"]), (2, 1, 1))

    def test_a_reply_flooded_first_is_flooded_once_more_with_the_same_words_and_then_left(self):
        """A flood that went out in place of the directed packet is the reply's first
        transmission. With no receipt it gets the second one, as a flood too, and that is all."""
        original, text = self.flooded()
        first, again = pilot_requests.flood_fallback_id(original), pilot_requests.flood_retry_id(original)
        # The first flood is the answer itself, as the directed reply would have been.
        self.assertEqual(self.transmissions(), [("reply", "IN_FLIGHT")])
        # While its receipt may still come, nothing more goes out.
        self.now += ACK_WINDOW - 1
        self.assertIsNone(self.desk.step())
        self.now += 1
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        # The same words and the same timestamp, under the second flood's own request id.
        self.assertEqual(self.transport.sent[-1][:3], (VISITOR, text, again))
        self.assertEqual(self.transport.stamps, [self.transport.stamps[0]] * 2)
        self.assertEqual(self.transport.asked,
                         [(VISITOR, text, original), (VISITOR, text, first), (VISITOR, text, again)])
        # It is the answer sent again, no second answer, and the first flood stays unconfirmed.
        self.assertEqual(self.transmissions(), [("reply", "UNKNOWN_DELIVERY"), ("resend", "IN_FLIGHT")])
        # Nothing ever follows a second transmission. Nothing stands behind this flood, and
        # with no receipt for it either nothing more is sent or asked for.
        self.assertFalse(self.desk.busy())
        for _ in range(WAIT_SECONDS + ACK_WINDOW):
            self.now += 1
            self.assertIsNone(self.desk.step())
        self.assertEqual(self.transmissions(), [("reply", "UNKNOWN_DELIVERY"), ("resend", "UNKNOWN_DELIVERY")])
        self.assertEqual((len(self.transport.sent), len(self.transport.asked)), (2, 3))
        self.assertEqual((self.floods(), self.counts()["reply_floods"]), (2, 2))


    def test_a_reply_flooded_first_is_flooded_once_more_only_when_the_stations_quote_says_so(self):
        """The station keeps a second flood only for a radio six or more relays away, and says so
        in its quote for the first flood (flood_again). Without exactly that the desk keeps none:
        the reply is one transmission against the person's limits, as it was before."""
        for key, said, kept in ((VISITOR, True, True), (SECOND, None, False), (OTHER, False, False),
                                ("f6" * 32, 1, False), ("07" * 32, "true", False)):
            with self.subTest(flood_again=said):
                self.transport.overrides = {} if said is None else {"flood_again": said}
                original, text = self.flooded(key=key, far=False)
                self.assertEqual(self.desk.busy(), kept)
                self.now += ACK_WINDOW
                self.assertEqual(self.desk.step(), "IN_FLIGHT" if kept else None)
                kinds = [("reply", "UNKNOWN_DELIVERY")] + [("resend", "IN_FLIGHT")] * kept
                self.assertEqual(self.transmissions(key), kinds)
                self.assertEqual([sent[2] for sent in self.transport.sent if sent[0] == key],
                                 [pilot_requests.flood_fallback_id(original)]
                                 + [pilot_requests.flood_retry_id(original)] * kept)
                # Nothing stands behind a second transmission, whatever its quote said.
                self.assertFalse(self.desk.busy())
                self.now += WAIT_SECONDS
                self.assertIsNone(self.desk.step())

    def test_a_visitors_second_flood_is_not_held_to_the_spacing_between_replies_to_the_approved_handset(self):
        """The spacing between replies is the approved handset's rule. A visitor's reply was
        never held to it, and the flood that follows a visitor's flooded reply is not either:
        with the shipped minute it goes out at its time, as it does with no spacing."""
        self.cfg.dm_cooldown_seconds = None
        self.assertEqual(self.cfg.effective_dm_cooldown, 60)
        original, text = self.flooded()
        self.now += ACK_WINDOW - 1
        self.assertIsNone(self.desk.step())
        self.now += 1
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][:3], (VISITOR, text, pilot_requests.flood_retry_id(original)))
        self.assertEqual(self.transmissions(), [("reply", "UNKNOWN_DELIVERY"), ("resend", "IN_FLIGHT")])
        self.assertEqual((len(self.transport.sent), self.floods(), self.counts()["reply_floods"]), (2, 2, 2))

    def test_the_welcome_behind_a_flooded_reply_ends_when_its_second_flood_goes_out(self):
        original, text = self.flooded(follow_ups=2)
        # It is the first reply to the message, and the welcome waits for its receipt.
        self.assertEqual(self.desk.status()["welcomes_under_way"], 1)
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][:3], (VISITOR, text, pilot_requests.flood_retry_id(original)))
        # That receipt did not come. Nothing more than the reply itself is sent to a handset
        # that may not be hearing.
        self.assertEqual(self.desk.status()["welcomes_under_way"], 0)
        # The second flood is the same reply again: its receipt confirms it and starts nothing.
        self.assertTrue(self.ack())
        for _ in range(WAIT_SECONDS):
            self.now += 1
            self.assertIsNone(self.desk.step())
        self.assertEqual(len(self.transport.sent), 2)
        self.assertEqual(self.transmissions(), [("reply", "UNKNOWN_DELIVERY"), ("resend", "ACKNOWLEDGED")])
        # The welcome was not given, so it is still owed to that person.
        self.assertIsNone(self.desk.ledger.welcomed(self.desk._ref(VISITOR)))
        counts = self.counts()
        self.assertEqual((counts["welcomes"], counts["welcomes_stopped"]), (1, 1))
        self.assertNotIn("welcome_messages", counts)

    def test_a_receipt_in_time_for_the_first_flood_leaves_nothing_to_flood_again(self):
        original, _ = self.flooded()
        self.now += ACK_WINDOW - 1
        self.assertTrue(self.ack())
        # The reply arrived. Nothing stands by for it any longer, and nothing more is asked for or sent.
        self.assertFalse(self.desk.busy())
        for _ in range(WAIT_SECONDS):
            self.now += 1
            self.assertIsNone(self.desk.step())
        self.assertEqual(self.transmissions(), [("reply", "ACKNOWLEDGED")])
        self.assertEqual([call[2] for call in self.transport.asked],
                         [original, pilot_requests.flood_fallback_id(original)])
        self.assertEqual((self.floods(), self.counts()["reply_floods"]), (1, 1))

    def test_a_late_receipt_for_the_first_flood_withdraws_the_second_and_confirms_nothing(self):
        self.flooded()
        tag = self.transport.sent[-1][3]
        # The radio is busy when the second flood comes due, so it stands by a little longer.
        self.now += ACK_WINDOW + 2
        self.transport.refusals = [BUSY]
        self.assertEqual(self.desk.step(), WAIT)
        self.assertTrue(self.desk.busy())
        # Now the first flood's receipt comes, after its time. The reply did arrive, so it is
        # not flooded again. What was recorded stays as it was: unconfirmed.
        self.assertFalse(self.desk.acknowledge(tag))
        self.assertFalse(self.desk.busy())
        for _ in range(WAIT_SECONDS):
            self.now += 1
            self.assertIsNone(self.desk.step())
        self.assertEqual(self.transmissions(), [("reply", "UNKNOWN_DELIVERY")])
        self.assertEqual(len(self.transport.sent), 1)
        self.assertNotIn("acknowledged", self.counts())
        # A receipt that comes when the second flood has gone out changes nothing either. The
        # second flood's own receipt confirms the second flood, and only that.
        self.now += 700
        self.flooded("MESH", SECOND)
        tag = self.transport.sent[-1][3]
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertFalse(self.desk.acknowledge(tag))
        self.assertEqual(self.transmissions(SECOND), [("reply", "UNKNOWN_DELIVERY"), ("resend", "IN_FLIGHT")])
        self.assertTrue(self.ack())
        self.assertEqual(self.transmissions(SECOND), [("reply", "UNKNOWN_DELIVERY"), ("resend", "ACKNOWLEDGED")])
        self.assertEqual(self.counts()["acknowledged"], 1)

    def test_a_receipt_from_before_the_first_flood_went_out_withdraws_nothing(self):
        original, _ = self.flooded()
        tag = self.transport.sent[-1][3]
        # The same tag heard before this flood was reserved is an older packet's receipt. One
        # with an arrival time later than now, or with none that can be read, is nobody's.
        for arrival in (self.now - 0.1, self.now + 0.1, True, "now", float("nan"), float("inf")):
            self.assertFalse(self.desk.acknowledge(tag, arrival))
        self.assertEqual(self.transmissions(), [("reply", "IN_FLIGHT")])
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][2], pilot_requests.flood_retry_id(original))
        self.assertEqual(self.counts()["reply_floods"], 2)

    def test_a_newer_message_or_a_leave_ends_that_persons_second_flood_and_nobody_elses(self):
        """Anything new from a person takes the place of what waited for them. A second flood is
        one of those things. It is over when the message arrives, not when its answer goes out."""
        answers = (("HELP", features.visitor_help(self.cfg)), ("LEAVE", features.VISITOR_LEFT))
        for number, (text, answer) in enumerate(answers):
            writer, other = (f"{n:02x}" * 32 for n in (0xc4 + 2 * number, 0xc5 + 2 * number))
            mine, _ = self.flooded("LLM PING", writer)
            theirs, words = self.flooded("MESH", other)
            # The person writes again while their flooded reply waits for its receipt. The radio
            # is busy, so the new answer is still waiting when the second flood would be due.
            self.transport.refusals = [BUSY]
            self.assertEqual(self.say(text, writer), (WAIT, None))
            self.assertEqual(list(self.desk.fallbacks), [other])
            self.now += ACK_WINDOW
            self.transport.refusals = [BUSY]
            self.assertEqual(self.desk.step(), WAIT)
            # The other person's second flood is not touched, and goes out as it would have.
            self.assertEqual(self.desk.step(), "IN_FLIGHT")
            self.assertEqual(self.transport.sent[-1][:3], (other, words, pilot_requests.flood_retry_id(theirs)))
            self.assertIsNone(self.desk.step())
            # The new message gets its answer when the radio is free. Nothing else goes to its sender.
            self.now += visitors.RETRY_SECONDS
            self.assertEqual(self.desk.step(), "IN_FLIGHT")
            self.assertEqual(self.transport.sent[-1][:2], (writer, answer))
            self.assertTrue(self.ack())
            self.assertIsNone(self.desk.step())
            self.assertNotIn(pilot_requests.flood_retry_id(mine), [call[2] for call in self.transport.asked])
            self.now += 700

    def test_a_leave_that_came_too_late_to_answer_and_the_operators_deletion_end_a_second_flood_too(self):
        """What is kept about a person goes at once, and with it what waits for them. A second
        flood sent afterwards would be written down under that person again."""
        endings = (lambda key: self.desk.stale(self.message("LEAVE", key)), self.desk.forget)
        for number, forget in enumerate(endings):
            key = f"{0xe0 + number:02x}" * 32
            self.flooded("MESH", key)
            sent = len(self.transport.sent)
            forget(key)
            self.assertFalse(self.desk.busy())
            for _ in range(WAIT_SECONDS):
                self.now += 1
                self.assertIsNone(self.desk.step())
            self.assertEqual(len(self.transport.sent), sent)
            # The one flood that went out is kept as a time and its airtime, with nobody to it.
            self.assertEqual(self.transmissions(key), [])
            self.assertNotIn(self.desk._ref(key), self.stored())
            self.now += 700
        self.assertEqual((self.counts()["forgotten"], self.counts()["reply_floods"]), (2, 2))

    def test_a_leave_confirmation_flooded_first_is_flooded_once_more_and_stays_without_the_person(self):
        """The line that confirms a LEAVE is a reply like any other, and goes out twice at most.
        Each time it is recorded without the person, as it always was."""
        self.answered("HELP")
        ref = self.desk._ref(VISITOR)
        self.transport.refusals, self.transport.far = [visitors.NO_ROUTE], True
        self.assertEqual(self.say("LEAVE"), ("IN_FLIGHT", features.VISITOR_LEFT))
        original = self.transport.asked[-2][2]
        self.assertEqual(self.transport.sent[-1][2], pilot_requests.flood_fallback_id(original))
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][:3],
                         (VISITOR, features.VISITOR_LEFT, pilot_requests.flood_retry_id(original)))
        # Twice at most, like any reply.
        for _ in range(WAIT_SECONDS):
            self.now += 1
            self.assertIsNone(self.desk.step())
        self.assertEqual(len(self.transport.sent), 3)
        # A time and its airtime, twice. Nothing on disk says whose they were.
        self.assertEqual([tuple(row) for row in self.db.execute(
            "SELECT ref, kind, state FROM visitor_replies WHERE kind='leave' ORDER BY created")],
            [(None, "leave", "UNKNOWN_DELIVERY")] * 2)
        self.assertNotIn(ref, self.stored())
        # With the answer before the LEAVE that is three transmissions for all visitors. Two were floods.
        self.assertEqual((self.desk.ledger.pool(self.now)[:3], self.floods()), ((3, 3, 1380), 2))

    def test_a_disconnect_the_stop_switch_and_the_pause_end_every_second_flood(self):
        def rearm():
            # Stopped and armed again while they stood by: arming does not revive them.
            self.gov.kill()
            self.live.arm()

        def pause():
            self.desk.pause(True)
            self.desk.pause(False)

        for number, ending in enumerate((self.desk.disconnected, rearm, pause)):
            first, second = (f"{n:02x}" * 32 for n in (0xd0 + 2 * number, 0xd1 + 2 * number))
            self.flooded("LLM PING", first)
            self.flooded("MESH", second)
            self.assertTrue(self.desk.busy())
            ending()
            # The station would still quote and hand over a second flood that was left standing.
            sent, asked = len(self.transport.sent), len(self.transport.asked)
            for _ in range(WAIT_SECONDS):
                self.now += 1
                self.assertIsNone(self.desk.step())
            self.assertEqual((len(self.transport.sent), len(self.transport.asked)), (sent, asked))
            self.assertFalse(self.desk.busy())
            self.now += 700
        self.assertEqual(self.counts()["reply_floods"], 6)

    def test_both_floods_of_one_reply_are_two_transmissions_and_one_answer(self):
        ref = self.desk._ref(VISITOR)
        self.flooded("MESH")
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        # Two transmissions, for the person's ten minutes, the limits for all visitors and
        # the airtime. One message answered, for the person's day, and one answer sent again.
        self.assertEqual(self.desk.ledger.own(ref, self.now), (2, 1))
        self.assertEqual(self.desk.ledger.sent(ref, self.now), (2, 2))
        self.assertEqual(self.desk.ledger.resent(ref, self.now), (1, 1))
        self.assertEqual(self.desk.ledger.pool(self.now)[:3], (2, 2, 920))
        # Both are floods, in the count the worker keeps of everybody's flooded replies.
        self.assertEqual((self.floods(), self.counts()["reply_floods"]), (2, 2))
        # Each of these limits is held to. With room for two transmissions to all visitors in
        # ten minutes, or in a day, or with airtime for two, the next person gets nothing.
        self.set_limits(all_per_10m=2)
        self.assertEqual(self.say("HELP", SECOND), ("all visitors limit", None))
        self.now += 601
        self.set_limits(all_per_day=2)
        self.assertEqual(self.say("HELP", SECOND), ("all visitors limit", None))
        self.set_limits()
        self.cfg = self.gov.config = self.cfg.updated({"airtime_budget_ms": 1000})
        self.assertEqual(self.say("HELP", SECOND), ("airtime budget", None))
        self.assertEqual(len(self.transport.sent), 2)

    def test_a_second_flood_is_an_answer_sent_again_for_a_guests_day(self):
        """A guest gets half as many answers sent again in a day as answers (Ledger.refusal).
        A reply's second flood is one of those. Its first flood is the answer."""
        self.set_limits(per_10m=4, per_day=4, all_per_10m=20)
        ref = self.desk._ref(VISITOR)

        def unconfirmed():
            """One message whose reply is flooded first and never confirmed: what became of
            the second flood when its time came."""
            self.flooded()
            self.now += ACK_WINDOW
            again = self.desk.step()
            self.now += ACK_WINDOW
            self.assertIsNone(self.desk.step())
            # The next message comes when the ten minutes have passed, so only the day counts.
            self.now += 700
            return again

        # A day's four answers get two second floods.
        self.assertEqual([unconfirmed() for _ in range(4)],
                         ["IN_FLIGHT", "IN_FLIGHT", "visitor limit", "visitor limit"])
        self.assertEqual((self.desk.ledger.own(ref, self.now)[1], self.desk.ledger.resent(ref, self.now)[1]), (4, 2))
        # The second floods took none of the day's answers, and the fifth message is one too many.
        self.assertEqual(self.say("LLM PING"), ("visitor limit", None))
        counts = self.counts()
        self.assertEqual((counts["reply_floods"], counts["refused:visitor limit"]), (6, 3))

    def test_a_second_flood_is_not_sent_past_the_persons_ten_minutes_or_a_full_count_of_floods(self):
        # The third transmission to one radio in ten minutes is the last, flooded or not, and says so.
        self.answered("LLM PING")
        self.answered("LLM PING")
        _, text = self.flooded()
        self.assertTrue(text.endswith(" Reply limit reached. Wait 10m."), text)
        asked = len(self.transport.asked)
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "visitor limit")
        self.assertFalse(self.desk.busy())
        # The worker counts everybody's flooded replies together (FLOODS_ALL). Other people's
        # fill that count while this reply's first flood waits for its receipt.
        self.flooded("MESH", SECOND)
        self.assertEqual(self.floods(FLOODS_ALL - 2), FLOODS_ALL)
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "flood limit")
        self.assertFalse(self.desk.busy())
        # Neither second flood was asked of the station: the two questions since are the
        # second person's reply and its first flood.
        self.assertEqual(len(self.transport.asked), asked + 2)
        # A first flood that is itself the last one the count allows has nothing standing behind it.
        self.now += 700
        self.assertEqual(self.floods(FLOODS_ALL - 1), FLOODS_ALL - 1)
        self.flooded("HELP", OTHER)
        self.assertFalse(self.desk.busy())
        self.now += ACK_WINDOW
        self.assertIsNone(self.desk.step())
        counts = self.counts()
        self.assertEqual((counts["reply_floods"], counts["refused:visitor limit"], counts["refused:flood limit"]),
                         (3, 1, 1))

    def test_a_second_flood_needs_room_with_all_visitors_and_in_the_airtime_like_any_transmission(self):
        # Three transmissions to all visitors in ten minutes: a flooded reply, and two other
        # people's answers while its receipt is awaited.
        self.set_limits(all_per_10m=3)
        self.flooded()
        self.answered("HELP", SECOND)
        self.answered("HELP", OTHER)
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "all visitors limit")
        self.assertFalse(self.desk.busy())
        # A day's airtime for five transmissions, of which those three are spent. The fourth is
        # a flooded reply and the fifth somebody else's answer, so none is left for the second flood.
        self.now += 700
        self.set_limits()
        self.cfg = self.gov.config = self.cfg.updated({"airtime_budget_ms": 5 * 460})
        self.flooded("MESH", "d9" * 32)
        self.answered("HELP", "da" * 32)
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "airtime budget")
        self.assertFalse(self.desk.busy())
        # Neither reply was flooded again, and nothing waits to be: five transmissions, two of them floods.
        for _ in range(WAIT_SECONDS):
            self.now += 1
            self.assertIsNone(self.desk.step())
        self.assertEqual((len(self.transport.sent), self.counts()["reply_floods"]), (5, 2))

    def test_with_the_default_limits_a_reply_flooded_twice_leaves_room_for_one_more(self):
        """Three transmissions to one radio in ten minutes. A reply and its second flood are two
        of them, as a directed reply and its flood are, so the next message is still answered."""
        ref = self.desk._ref(VISITOR)
        self.assertEqual(self.cfg.visitor_limit("per_10m"), 3)
        self.flooded()
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.now += ACK_WINDOW
        self.assertIsNone(self.desk.step())
        self.assertEqual(self.desk.ledger.own(ref, self.now), (2, 1))
        # The answer to the next message is the last transmission of these ten minutes, and the
        # one that can say so. (After an unconfirmed reply the warning is added only where it
        # fits 43 bytes or the reply is a signup question or a page of mentions, as before:
        # tests/test_visitor_inboxes.py reads it off the air.)
        self.assertEqual(self.desk.ledger.limit_wait(ref, "reply", self.now, self.cfg, (), 0), ("Reply", 600))
        self.assertEqual(self.say("HELP")[0], "IN_FLIGHT")
        self.assertTrue(self.ack())
        # A third message would be a fourth transmission. It costs no airtime.
        self.assertEqual(self.say("HELP"), ("visitor limit", None))
        self.assertEqual(len(self.transport.sent), 3)

    def test_no_second_flood_stands_by_that_would_come_due_after_the_75_seconds(self):
        """The desk asks for nothing later than 75 s after the message (WAIT_SECONDS), and the
        station offers no second flood that could only be asked for later (WORKER_HOLD)."""
        # The longest wait the station quotes a flood for its distance.
        wait = pilot_requests.FLOOD_WAIT_MAX_MS // 1000
        self.transport.overrides["timeout_ms"] = pilot_requests.FLOOD_WAIT_MAX_MS

        def flooded_after(seconds, key):
            """A reply the radio could not take until so long after its message, and then flooded."""
            received = self.now
            self.transport.refusals = [BUSY]
            self.assertEqual(self.say("MESH", key), (WAIT, None))
            self.now = received + seconds
            self.transport.refusals, self.transport.far = [visitors.NO_ROUTE], True
            self.assertEqual(self.desk.step(), "IN_FLIGHT")
            return received

        last = WAIT_SECONDS - wait
        for key, seconds, due in ((VISITOR, 5, 5 + wait), (SECOND, last, WAIT_SECONDS), (OTHER, last + 1, None)):
            received = flooded_after(seconds, key)
            # A second flood stands by only if its time comes while it may still be asked for.
            self.assertEqual(self.desk.busy(), due is not None, seconds)
            sent, went = len(self.transport.sent), []
            for second in range(seconds + 1, WAIT_SECONDS + wait):
                self.now = received + second
                if self.desk.step() is not None:
                    went.append(second)
            self.assertEqual(went, [due] if due else [], seconds)
            self.assertEqual(len(self.transport.sent) - sent, len(went), seconds)
            self.now += 700

    def test_a_second_flood_the_station_is_not_ready_for_waits_and_then_goes(self):
        original, text = self.flooded()
        again = pilot_requests.flood_retry_id(original)
        self.now += ACK_WINDOW
        # By the station's clock the first flood's receipt may still come, or the handset's own
        # later attempt of the message is still being repeated.
        self.transport.refusals = ["receipt pending", "receipt pending"]
        self.assertEqual(self.desk.step(), WAIT)
        self.assertIsNone(self.desk.step())            # not due yet
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), WAIT)
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        # Asked for three times, each time as the second flood, and sent once.
        self.assertEqual([call[1:] for call in self.transport.asked[2:]], [(text, again)] * 3)
        self.assertEqual(self.transport.sent[1:], [(VISITOR, text, again, self.transport.sent[-1][3])])
        self.assertEqual(len(set(self.transport.stamps)), 1)
        self.assertEqual(self.transmissions(), [("reply", "UNKNOWN_DELIVERY"), ("resend", "IN_FLIGHT")])
        self.assertEqual({name for name in self.counts() if name.startswith("refused")}, set())

    def test_a_second_flood_the_station_keeps_putting_off_is_given_up_when_the_75_seconds_are_over(self):
        start = self.now
        original, _ = self.flooded()
        self.transport.refusals = ["receipt pending"] * WAIT_SECONDS
        asked = {}
        for second in range(2, WAIT_SECONDS + 2 * ACK_WINDOW):
            self.now = start + second
            self.desk.step()
            asked[second] = len(self.transport.asked)
        # While the message had time it was asked for again and again, always as the second flood.
        self.assertGreater(asked[WAIT_SECONDS], asked[2 * ACK_WINDOW])
        self.assertEqual({call[2] for call in self.transport.asked[2:]}, {pilot_requests.flood_retry_id(original)})
        # After that the station is not asked once more, and the reply stays at its one flood.
        self.assertEqual(asked[WAIT_SECONDS + 2 * ACK_WINDOW - 1], asked[WAIT_SECONDS])
        self.assertEqual(len(self.transport.sent), 1)
        self.assertFalse(self.desk.busy())

    def test_a_second_flood_the_station_will_not_give_is_asked_for_once(self):
        for number, refusal in enumerate(("flood fallback unavailable", "authenticated command consumed or expired")):
            key = f"{0xd8 + number:02x}" * 32
            original, _ = self.flooded("MESH", key)
            self.now += ACK_WINDOW
            self.transport.refusals = [refusal]
            asked = len(self.transport.asked)
            self.assertEqual(self.desk.step(), refusal)
            # It follows a reply that went out, so there is nothing to go back to and wait for.
            self.assertFalse(self.desk.busy())
            for _ in range(WAIT_SECONDS):
                self.now += 1
                self.assertIsNone(self.desk.step())
            self.assertEqual([call[2] for call in self.transport.asked[asked:]],
                             [pilot_requests.flood_retry_id(original)])
            self.assertEqual(self.transmissions(key), [("reply", "UNKNOWN_DELIVERY")])
            self.assertEqual(self.counts()["refused:" + refusal], 1)
            self.now += 700
        # A first flood the station cannot give is another matter. The reply has not gone out
        # yet, and the directed packet is tried after all.
        asked = len(self.transport.asked)
        self.transport.refusals = [visitors.NO_ROUTE, "flood fallback unavailable"]
        self.assertEqual(self.say("MESH"), (WAIT, None))
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        original = self.transport.asked[asked][2]
        self.assertEqual([call[2] for call in self.transport.asked[asked:]],
                         [original, pilot_requests.flood_fallback_id(original), original])
        self.assertEqual(self.transport.sent[-1][2], original)
        self.assertEqual(self.transmissions(), [("reply", "IN_FLIGHT")])
        self.assertEqual(self.counts()["reply_floods"], 2)

    def test_a_second_flood_the_station_took_back_is_asked_for_again_and_an_uncertain_one_is_not(self):
        original, text = self.flooded()
        first, again = pilot_requests.flood_fallback_id(original), pilot_requests.flood_retry_id(original)
        self.now += ACK_WINDOW
        self.transport.result = {"sent": False, "untransmitted": True, "reason": "local airtime changed"}
        self.assertEqual(self.desk.step(), WAIT)
        # Nothing was transmitted: its debit and its place in the count of floods are given back.
        self.assertEqual((self.transmissions(), self.floods()), ([("reply", "UNKNOWN_DELIVERY")], 1))
        self.transport.result = {}
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        # It is the second flood that is asked for again. The reply itself is never started over.
        self.assertEqual([call[1:] for call in self.transport.asked],
                         [(text, original), (text, first), (text, again), (text, again)])
        self.assertEqual(len(set(self.transport.stamps)), 1)
        self.assertEqual((self.transmissions(), self.floods()),
                         ([("reply", "UNKNOWN_DELIVERY"), ("resend", "IN_FLIGHT")], 2))
        self.now += ACK_WINDOW
        self.assertIsNone(self.desk.step())
        self.assertFalse(self.desk.busy())
        # An uncertain handoff may have been transmitted. It stays charged and is not repeated.
        self.now += 700
        self.flooded("MESH", SECOND)
        self.now += ACK_WINDOW
        self.transport.result = {"sent": False, "reason": "handoff unconfirmed"}
        self.assertEqual(self.desk.step(), "UNKNOWN_DELIVERY")
        self.transport.result = {}
        sent = len(self.transport.sent)
        for _ in range(WAIT_SECONDS):
            self.now += 1
            self.assertIsNone(self.desk.step())
        self.assertEqual(len(self.transport.sent), sent)
        self.assertEqual(self.transmissions(SECOND), [("reply", "UNKNOWN_DELIVERY"), ("resend", "UNKNOWN_DELIVERY")])
        # And nothing stands behind a first flood whose own handoff was uncertain.
        self.now += 700
        self.transport.refusals = [visitors.NO_ROUTE]
        self.transport.result = {"sent": False, "reason": "handoff unconfirmed"}
        self.assertEqual(self.say("MESH", OTHER)[0], "UNKNOWN_DELIVERY")
        self.transport.result = {}
        self.assertFalse(self.desk.busy())
        for _ in range(WAIT_SECONDS):
            self.now += 1
            self.assertIsNone(self.desk.step())
        self.assertEqual(len(self.transport.sent), sent + 1)
        self.assertEqual(self.transmissions(OTHER), [("reply", "UNKNOWN_DELIVERY")])

    def test_a_flooded_reply_and_its_second_flood_wait_as_long_as_the_stations_quote_says(self):
        """The station quotes a flood the time its receipt needs over the relays between the two
        radios (flood_wait_ms in deploy/live/pilot_requests.py). The desk waits that long."""
        self.set_limits(all_per_10m=12)
        self.transport.overrides["timeout_ms"] = 30000
        original, _ = self.flooded()
        handed = self.now
        # Ten seconds, the wait without a quote, mean nothing here: the reply is still awaited.
        for seconds in (ACK_WINDOW, 2 * ACK_WINDOW, 29):
            self.now = handed + seconds
            self.assertIsNone(self.desk.step())
            self.assertEqual(self.transmissions(), [("reply", "IN_FLIGHT")])
        self.now = handed + 30
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][2], pilot_requests.flood_retry_id(original))
        # The second flood has the same time. A receipt 25 s after it went out is in time.
        self.now += 25
        self.assertIsNone(self.desk.step())
        self.assertTrue(self.ack())
        self.assertEqual(self.transmissions(), [("reply", "UNKNOWN_DELIVERY"), ("resend", "ACKNOWLEDGED")])
        # The flood that follows a directed reply waits by its own quote as well.
        self.transport.overrides.clear()
        self.assertEqual(self.say("LLM PING", OTHER)[0], "IN_FLIGHT")
        self.transport.overrides["timeout_ms"] = 30000
        self.now += ACK_WINDOW
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.now += 25
        self.assertIsNone(self.desk.step())
        self.assertTrue(self.ack())
        self.assertEqual(self.transmissions(OTHER), [("reply", "UNKNOWN_DELIVERY"), ("resend", "ACKNOWLEDGED")])
        # And a receipt 25 s after a first flood confirms the reply. Nothing is flooded again,
        # and the welcome follows as it follows any receipt in time.
        original, _ = self.flooded("LLM PING", SECOND, follow_ups=2)
        self.now += 25
        self.assertIsNone(self.desk.step())
        decision, sent = self.follow()
        self.assertEqual((decision, sent[0][2]), ("IN_FLIGHT", follow_up_id(original, 1)))
        self.assertEqual(self.transmissions(SECOND), [("reply", "ACKNOWLEDGED"), ("welcome", "IN_FLIGHT")])

    def test_a_relayed_reading_is_as_long_as_delivery_to_that_radio_allows(self):
        """LINKTEST.md: short until a reply is confirmed, shortest for ten minutes after one is not."""
        def ping(key=VISITOR):
            event = self.message("LLM PING", key)
            event["observation"].update(route="relayed", hops=2, path_hashes=["a57e", "06be"], snr_db=11.75)
            before = len(self.transport.sent)
            self.assertEqual(self.desk.offer(event), "QUEUED")
            self.now += 1.1
            self.assertEqual(self.desk.step(), "IN_FLIGHT")
            return self.transport.sent[before][1].removesuffix(prompt.DM_HINT)

        self.set_limits(per_10m=12, all_per_10m=20)
        middle = "Pong via 2 repeaters (a57e>06be). SNR +11.75 dB is 06be's, not yours."
        full = "Pong via 2 repeaters (a57e>06be). SNR +11.75 dB is 06be's signal, not yours."
        short = "Pong via a57e>06be. Last hop SNR +11.75 dB."
        # Nothing is known about delivery to this radio: five cipher blocks.
        self.assertEqual(ping(), middle)
        self.assertTrue(self.ack())
        # That reply was confirmed and none went unconfirmed: the full reading.
        self.now += 20
        self.assertEqual(ping(), full)
        # Its receipt never comes. The same words go out once more by flood, and that is confirmed.
        self.now += ACK_WINDOW + 1
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertTrue(self.ack())
        self.assertEqual([row[0] for row in self.db.execute("SELECT state FROM visitor_replies ORDER BY created")],
                         ["ACKNOWLEDGED", "UNKNOWN_DELIVERY", "ACKNOWLEDGED"])
        self.assertEqual(ping(), short)
        self.assertLessEqual(len(short.encode()), 43)
        self.assertTrue(self.ack())
        # A confirmed short reply does not bring the long one back while the miss is recent.
        self.now += 60
        self.assertEqual(ping(), short)
        self.assertTrue(self.ack())
        # Another radio's replies are its own.
        self.assertEqual(ping(SECOND), middle)
        self.assertTrue(self.ack())
        # Ten minutes after the miss, only the reply confirmed a minute after it is in view.
        self.now += 560
        self.assertEqual(ping(), full)
        self.assertTrue(self.ack())
        # With nothing in the last ten minutes, nothing is known again.
        self.now += 601
        self.assertEqual(ping(), middle)

    def test_the_limit_warning_never_makes_a_reply_kept_short_after_a_miss_long_again(self):
        """LIVE_HELP.md: after an unconfirmed reply the warning goes only within 43 bytes."""
        def ping():
            event = self.message("LLM PING")
            event["observation"].update(route="relayed", hops=2, path_hashes=["a57e", "06be"], snr_db=11.75)
            before = len(self.transport.sent)
            self.assertEqual(self.desk.offer(event), "QUEUED")
            self.now += 1.1
            self.assertEqual(self.desk.step(), "IN_FLIGHT")
            return self.transport.sent[before][1].removesuffix(prompt.DM_HINT)

        self.set_limits(per_10m=4, all_per_10m=20)
        short = "Pong via a57e>06be. Last hop SNR +11.75 dB."
        ping()
        self.assertTrue(self.ack())
        # The next reply's receipt never comes; the flood after it is confirmed.
        self.now += 20
        ping()
        self.now += ACK_WINDOW + 1
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertTrue(self.ack())
        # The fourth transmission in ten minutes reaches the limit. Its reading stays short,
        # and the warning that would make it long is left off.
        self.now += 20
        self.assertEqual(ping(), short)
        self.assertTrue(self.ack())
        self.assertEqual(self.say("LLM PING"), ("visitor limit", None))
        # With no miss in view, the last reply carries the warning again.
        self.now += 601
        for _ in range(3):
            self.assertNotIn("Wait", ping())
            self.assertTrue(self.ack())
        self.assertIn("Reply limit reached. Wait", ping())

    def test_a_visitors_ping_is_answered_from_that_message_and_nothing_names_them_on_disk(self):
        decision, reply = self.say("LLM PING")
        self.assertEqual(decision, "IN_FLIGHT")
        self.assertIn("SNR -3.5 dB", reply)
        self.assertLessEqual(len(reply.encode()), 150)
        key, text, request, tag = self.transport.sent[0]
        self.assertEqual((key, request), (VISITOR, f"{1:064x}"))
        self.assertTrue(self.ack())
        row = self.db.execute("SELECT * FROM visitor_replies").fetchone()
        self.assertEqual((row["state"], row["kind"], row["estimated_ms"]), ("ACKNOWLEDGED", "reply", 460))
        self.assertEqual(len(row["ref"]), 64)
        # The key, the message and the reply are nowhere in the database. The person is a
        # keyed hash that means nothing off this station.
        stored = self.stored()
        self.assertNotIn(VISITOR, stored)
        self.assertNotIn(reply[:20], stored)
        self.assertNotIn("PING", stored)
        elsewhere = connect()
        self.addCleanup(elsewhere.close)
        other = VisitorDesk(Governor(elsewhere, self.cfg, Commands(elsewhere, self.cfg, self.clock), self.clock),
                            self.transport, CONSOLE)
        self.addCleanup(other.shadow.db.close)
        self.assertNotEqual(other._ref(VISITOR), self.desk._ref(VISITOR))
        self.assertEqual(self.desk._ref(VISITOR), row["ref"])
        # None of it is in the approved handset's ledger or counted against its limits.
        self.assertEqual(self.db.execute("SELECT count(*) FROM delivery_transactions").fetchone()[0], 0)
        self.assertEqual(self.gov.reply_budget()["used"], 0)
        self.assertEqual(self.counts(), {"answered": 1, "acknowledged": 1})
        status = json.dumps(self.desk.status())
        self.assertNotIn(VISITOR, status)
        self.assertNotIn(row["ref"], status)

    def test_what_a_visitor_can_use_and_what_needs_approval(self):
        self.set_limits(per_10m=6, per_day=20, all_per_10m=12, all_per_day=120, new_per_day=60)
        approval = features.visitor_approval(self.cfg)
        cases = (
            ("HELP", features.visitor_help(self.cfg)), ("LLM HELP", features.visitor_help(self.cfg)),
            ("HELP PING", features.VISITOR_HELP_PING), ("HELP MESH", features.HELP_MESH), ("MESH", MESH),
            ("LLM ALIVE", "Online. Try PING, PATH, MESH or HELP."),
            *((command, approval) for command in (
                "REG", "?", "M", "YES", "PAUSE", "RESUME", "CLEAR", "LINK", "LINK ON", "LINK OFF", "LINK HIST",
                "LINK PATH", "LINK ADVICE", "WYWO TEST", "WYWO ALL", "WYWO ADD #austin", "WYWO CHANNELS",
                "HELP LINK", "HELP WYWO", "LLM MULTI", "LLM HEALTH", "LLM TRACE")),
            ("HELP CHAT", chat.UNAVAILABLE),
        )
        before = self.stored_tables()
        for number, (command, expected) in enumerate(cases):
            decision, reply = self.say(command, f"{number + 16:02x}" * 32)
            self.assertEqual((decision, reply), ("IN_FLIGHT", expected), command)
            self.assertLessEqual(len(reply.encode()), 120)
            self.now += 700
        # None of them signed anybody up, asked for consent, or stored a reading.
        self.assertEqual(self.stored_tables(), before)

    def stored_tables(self):
        return {table: self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("registrations", "pending_consent", "held_messages", "subscriptions", "link_consent",
                              "delivery_transactions", "live_help_seen")}

    def test_plain_questions_get_the_fixed_lines_and_the_model_is_never_asked(self):
        self.set_limits(per_10m=6, per_day=20, all_per_10m=12, all_per_day=120)
        approval = features.visitor_approval(self.cfg)
        for number, (question, part) in enumerate((
                ("can you hear me?", "SNR -3.5 dB"),
                ("what is snr", "SNR"),
                ("how busy is the mesh", "3.2 packets/min"),
                ("what can you do", "I can test your signal (PING)"),
                ("what does ping do", features.VISITOR_HELP_PING),
                ("how do i sign up for held replies", approval),
                ("any messages for me?", approval),
                ("how can i improve my signal", approval),
                ("tell me a joke", features.visitor_pointer(self.cfg)))):
            decision, reply = self.say(question=question, key=f"{number + 16:02x}" * 32)
            self.assertEqual(decision, "IN_FLIGHT", question)
            self.assertIn(part, reply, question)
            self.assertLessEqual(len(reply.encode()), 150)
            self.now += 700
        # A sign-off gets no transmission, and the pointer is given once in ten minutes.
        self.assertEqual(self.say(question="thanks"), ("no_reply", None))
        self.assertEqual(self.say(question="tell me a joke")[0], "IN_FLIGHT")
        self.assertEqual(self.say(question="tell me another"), ("no_reply", None))
        self.now += 601
        self.assertEqual(self.say(question="and another")[1], features.visitor_pointer(self.cfg))
        self.assertIsNone(self.desk.chat)

    def test_a_first_reply_points_to_help_once(self):
        self.assertTrue(self.answered("LLM PING").endswith(prompt.DM_HINT))
        self.now += 5
        self.assertFalse(self.answered("LLM PING").endswith(prompt.DM_HINT))
        # The formatter knows the person by the keyed hash, as the tables do: the worker holds
        # a visitor's key only while a reply to it waits.
        self.assertEqual(self.linktest.router._known, {"dm:" + self.desk._ref(VISITOR)})
        self.assertNotIn(VISITOR, repr(vars(self.linktest.router)))
        self.assertEqual((self.desk.jobs, self.desk.runs), ({}, {}))

    def test_limits_per_visitor_for_all_visitors_and_for_new_people(self):
        # The third reply gives the wait. The fourth message spends no airtime.
        for _ in range(3):
            self.assertEqual(self.say("LLM PING")[0], "IN_FLIGHT")
            self.assertTrue(self.ack())
        self.assertEqual(self.say("LLM PING"), ("visitor limit", None))
        # Another visitor is not affected by that, until the limit for all visitors: six.
        for _ in range(3):
            self.assertEqual(self.say("HELP", SECOND)[0], "IN_FLIGHT")
            self.assertTrue(self.ack())
        self.assertEqual(self.say("HELP", OTHER), ("all visitors limit", None))
        self.assertEqual(len(self.transport.sent), 6)
        self.assertEqual(self.counts()["refused:visitor limit"], 1)
        self.assertEqual(self.counts()["refused:all visitors limit"], 1)
        # The approved handset still has every reply of its own.
        self.assertEqual(self.gov.reply_budget()["used"], 0)
        event = dict(type="dm", public_key=HANDSET, recipient_key=CONSOLE, verified=True, request_id="77" * 32,
                     text="HELP", received_at=self.now)
        self.assertEqual(self.live.handle(event), "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(int(self.now)))
        # Ten minutes later the window has moved on. A day's limit per visitor is ten.
        self.now += 601
        for _ in range(3):
            self.answered("LLM PING")
        self.now += 601
        for _ in range(3):
            self.answered("LLM PING")
        self.now += 601
        self.answered("LLM PING")
        self.assertEqual(self.say("LLM PING"), ("visitor limit", None))
        self.now += 86400
        self.answered("LLM PING")

    def test_all_visitors_together_have_a_days_limit_and_a_cap_on_new_people(self):
        self.set_limits(all_per_day=7, new_per_hour=3, new_per_day=5)
        people = [f"{n:02x}" * 32 for n in range(32, 48)]
        for key in people[:3]:
            self.answered("HELP", key)
        # A fourth new person within the hour gets nothing, and nothing is kept about them.
        self.assertEqual(self.say("HELP", people[3]), ("new people limit", None))
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_known").fetchone()[0], 3)
        # Someone already known is still answered.
        self.answered("MESH", people[0])
        self.now += 3601
        self.answered("HELP", people[3])
        self.answered("HELP", people[4])
        # Five new people in the day. The sixth waits for tomorrow, whatever the hour says.
        self.assertEqual(self.say("HELP", people[5]), ("new people limit", None))
        self.now += 3601
        self.assertEqual(self.say("HELP", people[5]), ("new people limit", None))
        self.answered("MESH", people[1])
        # Seven replies to all visitors in the day, then nobody.
        self.assertEqual(self.say("MESH", people[2]), ("all visitors limit", None))
        self.now += 86400
        self.answered("HELP", people[5])

    def test_the_airtime_budget_counts_the_approved_handsets_replies_first(self):
        self.gov.config = self.cfg.updated({"airtime_budget_ms": 1000})
        self.assertEqual(self.say("LLM PING")[0], "IN_FLIGHT")
        self.assertTrue(self.ack())
        self.assertEqual(self.say("HELP", SECOND)[0], "IN_FLIGHT")      # 920 ms of 1,000
        self.assertEqual(self.say("HELP", OTHER), ("airtime budget", None))
        # The approved handset's own check never counts what visitors were sent.
        event = dict(type="dm", public_key=HANDSET, recipient_key=CONSOLE, verified=True, request_id="78" * 32,
                     text="HELP", received_at=self.now)
        self.assertEqual(self.live.handle(event), "IN_FLIGHT")

    def welcome(self, text="LLM PING", key=VISITOR, **fields):
        decision, first = self.say(text, key, follow_ups=2, **fields)
        self.assertEqual(decision, "IN_FLIGHT")
        return first

    def follow(self):
        """Acknowledge what is in flight, pass the gap, and return what was sent next."""
        before = len(self.transport.sent)
        self.assertTrue(self.ack())
        self.assertIsNone(self.desk.step())
        self.now += GAP_SECONDS - 1
        self.assertIsNone(self.desk.step())
        self.now += 1
        decision = self.desk.step()
        return decision, self.transport.sent[before:]

    def test_a_first_message_is_answered_and_then_welcomed_with_two_messages(self):
        first = self.welcome()
        self.assertIn("SNR -3.5 dB", first)
        # The welcome says where the help is, so the answer carries no pointer to it.
        self.assertFalse(first.endswith(prompt.DM_HINT))
        origin = self.transport.sent[0][2]
        pages = features.visitor_pages(self.cfg, welcome=True)
        # Nothing follows until the answer was acknowledged, and then only after a gap.
        self.now += 5
        self.assertIsNone(self.desk.step())
        self.assertEqual(self.desk.status()["welcomes_under_way"], 1)
        decision, sent = self.follow()
        self.assertEqual((decision, sent), ("IN_FLIGHT", [(VISITOR, pages[0], follow_up_id(origin, 1), sent[0][3])]))
        decision, sent = self.follow()
        self.assertEqual((decision, sent[0][:3]), ("IN_FLIGHT", (VISITOR, pages[1], follow_up_id(origin, 2))))
        self.assertTrue(self.ack())
        self.assertIsNone(self.desk.step())
        self.assertEqual(self.desk.status()["welcomes_under_way"], 0)
        self.assertEqual(len(self.transport.sent), 3)
        self.assertEqual(self.counts(), {"answered": 1, "acknowledged": 3, "welcomes": 1, "welcome_messages": 2,
                                         "welcomes_completed": 1})
        # The welcome's two messages are counted for all visitors, not against this visitor's own three.
        self.assertEqual(self.desk.ledger.own(self.desk._ref(VISITOR), self.now), (1, 1))
        self.assertEqual(self.desk.ledger.pool(self.now)[:2], (3, 3))
        # One welcome per person: the next message is answered and nothing follows.
        self.now += 5
        self.assertEqual(self.say("HELP", follow_ups=2)[0], "IN_FLIGHT")
        self.assertTrue(self.ack())
        self.now += 60
        self.assertIsNone(self.desk.step())
        self.assertEqual(len(self.transport.sent), 4)
        # After thirty days the mark is deleted, and the person may be welcomed again.
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_welcomes").fetchone()[0], 1)
        self.now += 30 * 86400 + 61
        self.desk.prune()
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_welcomes").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_known").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_replies").fetchone()[0], 0)

    def test_hi_gets_a_short_greeting_and_keeps_both_welcome_pages(self):
        self.assertEqual(self.welcome(question="Hi"), "Hi! 2 tips follow. Any message stops them.")
        for page in features.visitor_pages(self.cfg, welcome=True):
            decision, sent = self.follow()
            self.assertEqual((decision, sent[0][1]), ("IN_FLIGHT", page))
        self.assertTrue(self.ack())
        self.assertIsNone(self.desk.step())
        self.assertEqual(self.answered(question="Hi", follow_ups=2), "Hi! I got your message. Send HELP for commands.")
        self.assertFalse(self.desk.runs)

    def test_hi_uses_normal_reply_limits_even_after_the_unknown_question_hint(self):
        self.assertEqual(self.answered(question="high five"), features.visitor_pointer(self.cfg))
        greeting = "Hi! I got your message. Send HELP for commands."
        self.assertEqual(self.answered(question="HI!"), greeting)
        self.assertEqual(self.answered(question="High?"), greeting + " Reply limit reached. Wait 10m.")
        self.assertEqual(self.say(question="tell me a joke"), ("no_reply", None))
        self.assertEqual(self.say(question="hi"), ("visitor limit", None))

    def test_a_sign_off_or_an_unplaced_first_message_gets_the_introduction(self):
        for number, question in enumerate(("thanks", "tell me a joke")):
            key = f"{number + 64:02x}" * 32
            self.assertEqual(self.welcome(question=question, key=key), features.visitor_intro(self.cfg))
            decision, sent = self.follow()
            # After the introduction the two messages follow without the greeting.
            self.assertEqual(sent[0][1], features.visitor_pages(self.cfg)[0])
            self.now += 700

    def test_without_the_stations_follow_ups_there_is_no_welcome(self):
        decision, first = self.say("LLM PING")
        self.assertEqual(decision, "IN_FLIGHT")
        self.assertTrue(first.endswith(prompt.DM_HINT))
        self.assertTrue(self.ack())
        self.now += 60
        self.assertIsNone(self.desk.step())
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_welcomes").fetchone()[0], 0)
        # It is still owed, and comes with the next message the station grants it to.
        self.welcome("HELP")
        self.assertEqual(self.follow()[0], "IN_FLIGHT")
        # A command that needs approval, and LEAVE, never start one.
        for command in ("REG", "LINK ON", "LEAVE"):
            self.now += 700
            self.assertEqual(self.say(command, SECOND, follow_ups=2)[0], "IN_FLIGHT")
            self.assertNotIn(SECOND, self.desk.runs)
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_welcomes").fetchone()[0], 1)

    def test_what_stops_a_welcome(self):
        self.set_limits(welcomes_per_hour=4, welcomes_per_day=12)
        # A new message from the person.
        self.welcome()
        self.assertTrue(self.ack())
        self.now += 2
        self.assertEqual(self.say("HELP")[0], "IN_FLIGHT")
        self.assertEqual(self.desk.status()["welcomes_under_way"], 0)
        self.assertTrue(self.ack())
        self.now += 60
        self.assertIsNone(self.desk.step())
        self.assertEqual(len(self.transport.sent), 2)
        # An unacknowledged HELP is flooded once, and never brings the rest of a welcome.
        self.welcome("HELP", key=SECOND)
        self.now += ACK_WINDOW + 1
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][:2], self.transport.sent[-2][:2])
        self.assertEqual(self.desk.status()["welcomes_under_way"], 0)
        self.assertTrue(self.ack())
        self.now += 60
        self.assertIsNone(self.desk.step())
        self.assertEqual(len(self.transport.sent), 4)
        self.assertEqual([row[0] for row in self.db.execute(
            "SELECT state FROM visitor_replies ORDER BY created DESC LIMIT 2")], ["ACKNOWLEDGED", "UNKNOWN_DELIVERY"])
        # It was not given, so it is still owed to that person.
        self.assertIsNone(self.desk.ledger.welcomed(self.desk._ref(SECOND)))
        # The stop switch, and arming again does not revive it.
        self.now += 700
        self.welcome(key=OTHER)
        self.assertTrue(self.ack())
        self.assertIn(OTHER, self.desk.runs)
        self.gov.kill()
        self.live.arm()
        self.now += GAP_SECONDS + 1
        self.assertIsNone(self.desk.step())
        self.assertEqual(self.desk.status()["welcomes_under_way"], 0)
        self.assertEqual(self.counts()["welcomes_stopped"], 3)

    def test_welcomes_are_capped_for_the_station(self):
        people = [f"{n:02x}" * 32 for n in range(80, 96)]
        self.set_limits(all_per_10m=12, all_per_day=120, welcomes_per_day=3)
        for key in people[:2]:
            self.welcome(key=key)
            self.assertEqual(self.follow()[0], "IN_FLIGHT")
            self.assertEqual(self.follow()[0], "IN_FLIGHT")
            self.assertTrue(self.ack())
            self.assertIsNone(self.desk.step())
        self.assertEqual(self.counts()["welcomes_completed"], 2)
        # Two welcomes were started this hour. A third newcomer is answered and not welcomed.
        decision, first = self.say("LLM PING", people[2], follow_ups=2)
        self.assertEqual(decision, "IN_FLIGHT")
        self.assertTrue(first.endswith(prompt.DM_HINT))
        self.assertNotIn(people[2], self.desk.runs)
        self.assertTrue(self.ack())
        # It is still owed to them, and given in the next hour.
        self.now += 3601
        self.welcome("HELP", key=people[2])
        self.assertIn(people[2], self.desk.runs)
        self.assertEqual(self.follow()[0], "IN_FLIGHT")
        self.assertTrue(self.ack())
        self.now += 3601
        # Three in the day.
        self.assertEqual(self.say("HELP", people[3], follow_ups=2)[0], "IN_FLIGHT")
        self.assertNotIn(people[3], self.desk.runs)
        self.assertEqual(self.counts()["welcomes"], 3)

    def test_people_who_write_in_the_same_second_cannot_start_more_welcomes_than_the_caps_allow(self):
        self.set_limits(all_per_10m=12)
        people = [f"{n:02x}" * 32 for n in range(176, 180)]
        for key in people:
            self.assertEqual(self.desk.offer(self.message("HELP", key, follow_ups=2)), "QUEUED")
        # Two welcomes an hour. The third and fourth person are answered and not welcomed.
        self.assertEqual([bool(job["pages"]) for job in self.desk.jobs.values()], [True, True, False, False])
        self.now += 1.1
        for _ in people:
            self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual((len(self.desk.runs), self.counts()["welcomes"]), (2, 2))

    def test_a_welcome_that_has_not_sent_its_first_message_counts_as_about_to(self):
        # One welcome an hour. It counts against that from its first message, and until then
        # as about to: behind its answer, and after its answer went out.
        self.set_limits(all_per_10m=12, welcomes_per_hour=1)
        first, second, third = (f"{n:02x}" * 32 for n in range(184, 187))
        self.assertEqual(self.desk.offer(self.message("HELP", first, follow_ups=2)), "QUEUED")
        self.assertEqual(self.desk.offer(self.message("HELP", second, follow_ups=2)), "QUEUED")
        self.assertEqual([bool(job["pages"]) for job in self.desk.jobs.values()], [True, False])
        self.now += 1.1
        self.assertEqual((self.desk.step(), self.desk.step()), ("IN_FLIGHT", "IN_FLIGHT"))
        self.assertEqual(self.desk.ledger.marks("welcome", self.now, 3600), 0)
        self.assertEqual(self.desk.offer(self.message("HELP", third, follow_ups=2)), "QUEUED")
        self.assertFalse(self.desk.jobs[third]["pages"])
        self.assertEqual(self.counts()["welcomes"], 1)

    def test_a_welcome_is_not_started_without_room_for_all_of_it(self):
        for key in (SECOND, SECOND, OTHER, OTHER):
            self.answered("HELP", key)
        # Four of six replies are used. The answer fits. The answer and two more do not.
        decision, first = self.say("LLM PING", follow_ups=2)
        self.assertEqual(decision, "IN_FLIGHT")
        self.assertNotIn(VISITOR, self.desk.runs)
        self.assertIsNone(self.desk.ledger.welcomed(self.desk._ref(VISITOR)))

    def test_switching_welcomes_off_leaves_tour_as_one_line(self):
        self.set_limits(welcomes_per_hour=0)
        decision, reply = self.say("TOUR", follow_ups=2)
        self.assertEqual((decision, reply), ("IN_FLIGHT", features.visitor_overview(self.cfg)))
        self.assertEqual(self.desk.status()["welcomes_under_way"], 0)
        self.assertTrue(self.ack())
        self.now += 5
        self.assertNotIn("TOUR", self.answered("HELP"))

    def test_tour_is_the_same_two_messages_once_a_day(self):
        decision, reply = self.say("TOUR", follow_ups=2)
        self.assertEqual((decision, reply), ("IN_FLIGHT", features.visitor_intro(self.cfg)))
        decision, sent = self.follow()
        self.assertEqual(sent[0][1], features.visitor_pages(self.cfg)[0])
        decision, sent = self.follow()
        self.assertEqual(sent[0][1], features.visitor_pages(self.cfg)[1])
        self.assertTrue(self.ack())
        # Asked again the same day: one line, and nothing follows.
        self.now += 700
        decision, reply = self.say("TOUR", follow_ups=2)
        self.assertEqual((decision, reply), ("IN_FLIGHT", features.visitor_overview(self.cfg)))
        self.assertEqual(self.desk.status()["welcomes_under_way"], 0)
        self.assertEqual(self.counts()["welcomes_completed"], 1)
        # The next day it can be had again.
        self.now += 86400
        self.assertEqual(self.say("TOUR", follow_ups=2)[1], features.visitor_intro(self.cfg))
        self.assertEqual(self.desk.status()["welcomes_under_way"], 1)

    def kept(self, key=VISITOR):
        """Rows on disk that name this person."""
        ref = self.desk._ref(key)
        return sum(self.db.execute(f"SELECT count(*) FROM {table} WHERE ref=?", (ref,)).fetchone()[0]
                   for table in ("visitor_replies", "visitor_known", "visitor_welcomes"))

    def test_leave_deletes_while_paused_in_shadow_or_late_and_so_does_the_operator(self):
        self.set_limits(all_per_10m=12)
        people = [f"{n:02x}" * 32 for n in range(112, 118)]
        for key in people:
            self.answered("HELP", key)
            self.assertEqual(self.kept(key), 2, key)
        paused, lowered, late, later, operator, welcomed = people
        # Paused by the operator: no confirmation, and the records go.
        self.desk.pause(True)
        self.assertEqual(self.say("LEAVE", paused), ("paused", None))
        self.desk.pause(False)
        # The stage was lowered, or this key taken off the list, since the person was answered.
        self.assertEqual(self.say("LEAVE", lowered, shadow=True), ("answer", None))
        # Older than a reply may be.
        event = self.message("LEAVE", late)
        event["received_at"] = self.now - 60
        self.assertEqual(self.desk.offer(event), "stale request")
        # Reached too late by the main loop to be handled at all.
        self.desk.stale(self.message("LEAVE", later))
        # The operator's deletion by key.
        self.assertTrue(self.desk.forget(operator))
        self.assertFalse(self.desk.forget("not a key"))
        self.assertFalse(self.desk.forget(None))
        for key in people[:5]:
            self.assertEqual(self.kept(key), 0, key)
        self.assertEqual(self.kept(welcomed), 2)
        self.assertEqual(self.transport.sent[len(people):], [])
        self.assertEqual(self.counts()["forgotten"], 5)
        # A reply that waited for one of them is dropped with the records.
        self.assertEqual(self.desk.offer(self.message("HELP", welcomed)), "QUEUED")
        self.assertTrue(self.desk.forget(welcomed))
        self.assertEqual((self.desk.status()["waiting"], self.kept(welcomed)), (0, 0))

    def test_leave_does_not_reset_a_persons_ten_minute_limit(self):
        self.set_limits(all_per_10m=12)
        for _ in range(3):
            self.answered("HELP")
        self.assertEqual(self.say("HELP")[0], "visitor limit")
        self.assertEqual(self.say("LEAVE"), ("IN_FLIGHT", features.VISITOR_LEFT))
        self.assertTrue(self.ack())
        # Nothing on disk names them, and they are still at the limit they had reached.
        self.assertEqual(self.kept(), 0)
        self.assertNotIn(self.desk._ref(VISITOR), self.stored())
        self.assertEqual(self.say("HELP")[0], "visitor limit")
        self.assertEqual(self.say("LEAVE"), ("no_reply", None))
        self.assertEqual(self.say("HELP")[0], "visitor limit")
        # Ten minutes after those replies they are answered like anyone, and nothing is carried.
        self.now += 601
        self.answered("HELP")
        self.assertEqual(self.desk._carried(self.desk._ref(VISITOR), self.now), 0)
        # One key that leaves after every answer gets its three replies in ten minutes and no more.
        answers = 0
        for _ in range(5):
            decision, _ = self.say("HELP", SECOND)
            if decision == "IN_FLIGHT":
                answers += 1
                self.assertTrue(self.ack())
            if self.say("LEAVE", SECOND)[0] == "IN_FLIGHT":
                self.assertTrue(self.ack())
        self.assertEqual(answers, 3)
        self.assertEqual(self.kept(SECOND), 0)

    def pump(self, seconds=80):
        """Let everything that waits go out, acknowledging each transmission as it is sent."""
        acked = len(self.transport.sent)
        for _ in range(seconds // 2):
            self.now += 2
            self.desk.step()
            while acked < len(self.transport.sent):
                self.assertTrue(self.desk.acknowledge(self.transport.sent[acked][3]))
                acked += 1

    def test_room_promised_to_a_welcome_is_not_given_away_before_it_is_used(self):
        first, second, third, fourth = (f"{n:02x}" * 32 for n in range(120, 124))
        self.answered("HELP", "77" * 32)
        # One of six used. Two newcomers write in the same second: there is room for one
        # welcome of three transmissions and for the other's answer, and not for two welcomes.
        self.assertEqual(self.desk.offer(self.message("LLM PING", first, follow_ups=2)), "QUEUED")
        self.assertEqual(self.desk.offer(self.message("LLM PING", second, follow_ups=2)), "QUEUED")
        self.assertEqual([len(self.desk.jobs[key]["pages"]) for key in (first, second)], [2, 0])
        # Five of six are spoken for. One more answer fits, and the next does not.
        self.assertEqual(self.desk.offer(self.message("HELP", third)), "QUEUED")
        self.assertEqual(self.desk.offer(self.message("HELP", fourth)), "all visitors limit")
        self.pump()
        self.assertEqual([sum(1 for sent in self.transport.sent if sent[0] == key) for key in (first, second, third)],
                         [3, 1, 1])
        counts = self.counts()
        self.assertEqual((counts["welcomes"], counts["welcomes_completed"]), (1, 1))
        self.assertNotIn("welcomes_stopped", counts)
        self.assertEqual(self.desk.ledger.pool(self.now)[0], 6)

    def test_a_welcome_its_own_person_stops_before_its_first_message_costs_the_station_none(self):
        self.set_limits(all_per_10m=12)
        ref = self.desk._ref(VISITOR)
        for _ in range(2):
            self.welcome()
            self.assertIn(VISITOR, self.desk.runs)
            self.assertTrue(self.ack())
            # They write again before the first message of the welcome is due.
            self.answered("HELP")
            self.assertNotIn(VISITOR, self.desk.runs)
            self.now += 700
        self.assertEqual(self.counts()["welcomes_stopped"], 2)
        self.assertEqual(self.desk.ledger.marks("welcome", self.now, 3600), 0)
        self.assertIsNone(self.desk.ledger.welcomed(ref))
        # So a newcomer in the same hour, with two welcomes allowed in it, still gets theirs.
        self.welcome(key=SECOND)
        decision, sent = self.follow()
        self.assertEqual(decision, "IN_FLIGHT")
        self.assertTrue(sent[0][1].startswith("Welcome! 1/2"))
        self.assertEqual(self.desk.ledger.marks("welcome", self.now, 3600), 1)
        self.assertIsNotNone(self.desk.ledger.welcomed(self.desk._ref(SECOND)))

    def test_the_same_line_due_to_two_people_in_one_second_waits_for_the_next(self):
        # Two replies with the same text and second expect the same acknowledgement. The
        # station refuses the second before it spends the request, and it goes a moment later.
        self.transport.refusals = [visitors.AMBIGUOUS]
        self.assertEqual(self.say("HELP"), (WAIT, None))
        self.assertEqual(self.desk.status()["waiting"], 1)
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.sent[-1][:2], (VISITOR, features.visitor_help(self.cfg)))
        self.assertTrue(self.ack())
        # A message of a welcome waits in the same way and the welcome goes on.
        self.welcome(key=SECOND)
        self.assertTrue(self.ack())
        self.assertIsNone(self.desk.step())
        self.now += GAP_SECONDS
        self.transport.refusals = [visitors.AMBIGUOUS]
        self.assertEqual(self.desk.step(), WAIT)
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertIn(SECOND, self.desk.runs)
        self.assertNotIn("refused:" + visitors.AMBIGUOUS, self.counts())

    def test_leave_deletes_what_is_kept_and_is_confirmed_once(self):
        self.welcome()
        self.assertEqual(self.follow()[0], "IN_FLIGHT")
        self.assertTrue(self.ack())
        ref = self.desk._ref(VISITOR)
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_replies WHERE ref=?", (ref,)).fetchone()[0], 2)
        self.now += 5
        decision, reply = self.say("LEAVE")
        self.assertEqual((decision, reply), ("IN_FLIGHT", features.VISITOR_LEFT))
        self.assertTrue(self.ack())
        # The welcome that was under way has ended, and no table names the person any more.
        self.assertEqual(self.desk.status()["welcomes_under_way"], 0)
        self.assertNotIn(ref, self.stored())
        self.assertNotIn(VISITOR, self.stored())
        # The times stay without a name, so that the limit for all visitors still holds.
        self.assertEqual(self.desk.ledger.pool(self.now)[:2], (3, 3))
        self.assertEqual(self.desk.ledger.own(ref, self.now), (0, 0))
        # A repeated LEAVE deletes again and costs no second transmission.
        self.now += 5
        self.assertEqual(self.say("LEAVE"), ("no_reply", None))
        # Their next message is a first one again.
        self.now += 5
        self.assertFalse(self.desk.ledger.known(ref, self.now))
        first = self.welcome("HELP")
        self.assertEqual(first, features.visitor_help(self.cfg))
        self.assertEqual(self.desk.status()["welcomes_under_way"], 1)

    def test_leave_is_honoured_when_no_reply_can_be_sent(self):
        self.assertEqual(self.say("HELP")[0], "IN_FLIGHT")
        self.assertTrue(self.ack())
        ref = self.desk._ref(VISITOR)
        self.assertTrue(self.desk.ledger.known(ref, self.now))
        self.gov.kill()
        self.assertEqual(self.say("LEAVE"), ("kill switch", None))
        self.assertFalse(self.desk.ledger.known(ref, self.now))
        self.assertNotIn(ref, self.stored())

    def test_a_reply_waits_for_a_route_a_clear_radio_or_transmit_time_and_then_goes(self):
        for refusal in (visitors.NO_ROUTE, BUSY, visitors.AIRTIME, STRAINED):
            key = f"{len(self.transport.sent) + 96:02x}" * 32
            self.transport.refusals = [refusal, refusal]
            if refusal == visitors.NO_ROUTE:
                # The flood offered behind each missing route is refused during the route grace.
                self.transport.refusals = [refusal, "receipt pending"] * 2
            self.assertEqual(self.say("HELP", key), (WAIT, None))
            self.assertEqual(self.desk.status()["waiting"], 1)
            self.assertIsNone(self.desk.step())            # not due yet
            self.now += visitors.RETRY_SECONDS
            self.assertEqual(self.desk.step(), WAIT)
            self.now += visitors.RETRY_SECONDS
            self.assertEqual(self.desk.step(), "IN_FLIGHT")
            self.assertEqual(self.transport.sent[-1][:2], (key, features.visitor_help(self.cfg)))
            self.assertEqual(self.desk.status()["waiting"], 0)
            self.now += 700
        self.assertEqual(self.counts()["answered"], 4)
        self.assertEqual({k for k in self.counts() if k.startswith("refused") or k == "reply_floods"}, set())

    def test_delayed_reply_can_use_75_seconds_but_welcome_still_expires_from_the_dm(self):
        received = self.now
        self.transport.refusals = [visitors.AIRTIME]
        self.assertEqual(self.say("HELP", follow_ups=2), (WAIT, None))
        self.now = received + 75
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertTrue(self.ack())
        self.assertIsNone(self.desk.step())
        self.assertEqual(self.desk.status()["welcomes_under_way"], 1)
        self.now = received + visitors.TOUR_SECONDS + 1
        self.assertIsNone(self.desk.step())
        self.assertFalse(self.desk.busy())
        self.assertEqual(len(self.transport.sent), 1)

    def test_no_transmission_after_the_75_second_window(self):
        received = self.now
        self.transport.refusals = [visitors.AIRTIME]
        self.assertEqual(self.say("HELP"), (WAIT, None))
        self.now = received + 75.1
        self.assertEqual(self.desk.step(), visitors.AIRTIME)
        self.assertFalse(self.transport.sent)
        self.assertEqual(len(self.transport.asked), 1)
        self.assertFalse(self.desk.busy())

    def test_a_reply_that_cannot_go_out_in_time_is_dropped_and_counted_by_its_cause(self):
        self.transport.refusals = [visitors.NO_ROUTE] * 100
        self.assertEqual(self.say("HELP"), (WAIT, None))
        for _ in range(WAIT_SECONDS // visitors.RETRY_SECONDS + 2):
            self.now += visitors.RETRY_SECONDS
            decision = self.desk.step()
            if decision != WAIT:
                break
        self.assertEqual(decision, visitors.NO_ROUTE)
        self.assertEqual(self.desk.status()["waiting"], 0)
        self.assertEqual(self.transport.sent, [])
        self.assertEqual(self.counts(), {"refused:unknown route": 1})
        # Nothing was sent, so nothing was charged to the person.
        self.assertEqual(self.desk.ledger.own(self.desk._ref(VISITOR), self.now), (0, 0))

    def test_a_refusal_that_will_not_pass_is_not_retried(self):
        for refusal in ("unknown contact", "authenticated command consumed or expired", "anything else"):
            self.transport.refusals = [refusal]
            decision, reply = self.say("HELP", f"{len(self.transport.asked) + 112:02x}" * 32)
            self.assertIsNone(reply)
            self.assertEqual(self.desk.status()["waiting"], 0)
        self.assertEqual(self.counts(), {"refused:unknown contact": 1,
                                         "refused:authenticated command consumed or expired": 1,
                                         "refused:transport declined quote": 1})

    def test_a_handoff_the_station_took_back_is_tried_again_and_an_uncertain_one_is_not(self):
        self.transport.result = {"sent": False, "untransmitted": True, "reason": "declined before transmit"}
        self.assertEqual(self.say("HELP")[0], WAIT)
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_replies").fetchone()[0], 0)
        self.transport.result = {}
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual(len(self.transport.sent), 2)
        self.now += 700
        self.transport.result = {"sent": False, "reason": "handoff unconfirmed"}
        self.assertEqual(self.say("HELP", SECOND)[0], "UNKNOWN_DELIVERY")
        self.transport.result = {}
        self.now += 5
        self.assertIsNone(self.desk.step())
        # The uncertain one stays charged and is never sent a second time.
        self.assertEqual(len(self.transport.sent), 3)
        self.assertEqual(self.desk.ledger.own(self.desk._ref(SECOND), self.now), (1, 1))

    def test_route_change_requote_uses_the_same_request_and_original_deadline(self):
        received = self.now
        self.transport.result = {"sent": False, "untransmitted": True, "reason": "quote changed"}
        self.assertEqual(self.say("HELP")[0], WAIT)
        self.assertEqual(self.desk.ledger.pool(self.now)[:3], (0, 0, 0))
        self.transport.result = {}
        self.now = received + WAIT_SECONDS - 0.25
        quote = self.transport.quote

        def slow_quote(*args, **kwargs):
            self.now += 0.5
            return quote(*args, **kwargs)

        with patch.object(self.transport, "quote", side_effect=slow_quote):
            self.assertEqual(self.desk.step(), "expired before reply")
        self.assertEqual(self.transport.asked[0], self.transport.asked[1])
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(self.desk.ledger.pool(self.now)[:3], (0, 0, 0))

    def test_help_welcome_and_recovery_get_the_full_ack_interval_after_handoff(self):
        send = self.transport.send_directed

        def slow_send(*args, **kwargs):
            self.now += 2
            return send(*args, **kwargs)

        with patch.object(self.transport, "send_directed", side_effect=slow_send):
            self.welcome("HELP")
            self.now += ACK_WINDOW - 1
            self.desk.prune()
            self.assertEqual(self.follow()[0], "IN_FLIGHT")
            self.now += ACK_WINDOW - 1
            self.assertTrue(self.ack())
            self.transport.refusals = [visitors.NO_ROUTE]
            self.transport.overrides["timeout_ms"] = 31000
            decision, text = self.say("LLM PING", SECOND)
            self.assertEqual((decision, text[:13]), ("IN_FLIGHT", "Pong, direct."))
            self.assertEqual(self.transport.sent[-1][2], pilot_requests.flood_fallback_id(self.transport.asked[-2][2]))
            tag = self.transport.sent[-1][3]
            arrived = self.now + 30
            self.now += 37
            self.assertTrue(self.desk.acknowledge(tag, received_at=arrived))
            self.assertFalse(self.desk.acknowledge(tag, arrived))
            self.assertEqual(self.counts()["acknowledged"], 3)

    def test_one_reply_in_flight_per_person_and_one_persons_lost_ack_holds_up_nobody_else(self):
        self.assertEqual(self.say("HELP")[0], "IN_FLIGHT")
        # No acknowledgement yet. Their next reply waits for it.
        self.assertEqual(self.say("MESH"), (WAIT, None))
        # Somebody else is answered meanwhile.
        self.assertEqual(self.say("HELP", SECOND)[0], "IN_FLIGHT")
        self.assertTrue(self.ack(0))
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.assertEqual([sent[:2] for sent in self.transport.sent],
                         [(VISITOR, features.visitor_help(self.cfg)), (SECOND, features.visitor_help(self.cfg)),
                          (VISITOR, MESH)])
        # A newer message takes the place of one that still waits.
        self.transport.refusals = [BUSY]
        self.now += 700
        self.assertEqual(self.say("HELP", OTHER), (WAIT, None))
        self.transport.refusals = []
        decision, reply = self.say("MESH", OTHER)
        self.assertEqual((decision, reply), ("IN_FLIGHT", MESH))
        self.assertEqual(self.counts()["refused:superseded by a newer message"], 1)
        # An acknowledgement that comes too late, or twice, settles nothing.
        self.now += ACK_WINDOW + 1
        self.assertFalse(self.ack())
        self.assertFalse(self.desk.acknowledge(1))
        self.assertFalse(self.desk.acknowledge("5001"))

    def test_only_a_few_visitors_wait_at_one_time(self):
        self.set_limits(all_per_10m=12)
        self.transport.refusals = [BUSY] * 50
        people = [f"{n:02x}" * 32 for n in range(128, 128 + MAX_WAITING + 1)]
        for key in people[:MAX_WAITING]:
            self.assertEqual(self.desk.offer(self.message("HELP", key)), "QUEUED")
        self.assertEqual(self.desk.offer(self.message("HELP", people[-1])), "visitor queue full")
        self.assertEqual(self.desk.status()["waiting"], MAX_WAITING)
        # Each is tried in turn, not the first one over and over.
        self.now += 1.1
        for _ in range(MAX_WAITING):
            self.assertEqual(self.desk.step(), WAIT)
        self.assertEqual([asked[0] for asked in self.transport.asked], people[:MAX_WAITING])

    def test_stop_switch_disconnect_and_pause(self):
        self.transport.refusals = [BUSY] * 10
        self.assertEqual(self.say("HELP"), (WAIT, None))
        # Stopped and armed again while it waited: it is not revived.
        self.gov.kill()
        self.live.arm()
        self.now += visitors.RETRY_SECONDS
        self.assertEqual(self.desk.step(), "kill switch")
        self.assertEqual(self.desk.status()["waiting"], 0)
        # Not armed: a message is not even queued.
        self.gov.kill()
        self.assertEqual(self.say("HELP"), ("kill switch", None))
        self.live.arm()
        # A disconnect ends what waits and settles what is in flight as unconfirmed.
        self.transport.refusals = []
        self.assertEqual(self.say("HELP", SECOND)[0], "IN_FLIGHT")
        self.transport.refusals = [BUSY]
        self.assertEqual(self.say("HELP", OTHER), (WAIT, None))
        self.desk.disconnected()
        self.assertEqual(self.desk.status()["waiting"], 0)
        self.assertFalse(self.ack())
        self.assertEqual(self.db.execute("SELECT state FROM visitor_replies").fetchone()[0], "UNKNOWN_DELIVERY")
        # The operator's pause: nothing is answered or worked out, and it survives a restart.
        self.transport.refusals = [BUSY]
        self.now += 700
        self.assertEqual(self.say("HELP", OTHER), (WAIT, None))
        self.assertEqual(self.desk.pause(True), {"paused": True})
        self.assertEqual(self.desk.status()["waiting"], 0)
        self.assertEqual(self.say("HELP", OTHER), ("paused", None))
        again = self.new_desk()
        self.assertTrue(again.paused)
        self.assertEqual(again.pause(False), {"paused": False})
        self.assertFalse(self.new_desk().paused)
        # The approved handset was armed and answered throughout.
        self.assertTrue(self.live.armed())

    def test_a_restart_settles_what_was_in_flight(self):
        self.assertEqual(self.say("HELP")[0], "IN_FLIGHT")
        self.new_desk()
        self.assertEqual(self.db.execute("SELECT state FROM visitor_replies").fetchone()[0], "UNKNOWN_DELIVERY")

    def test_a_stale_or_repeated_message_is_not_answered(self):
        event = self.message("HELP")
        self.assertEqual(self.desk.offer(event | {"received_at": self.now - 31}), "stale request")
        self.assertEqual(self.desk.offer(event), "QUEUED")
        self.now += 1.1
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.now += 5
        self.assertEqual(self.desk.offer(event), "duplicate request")
        self.assertEqual(len(self.transport.sent), 1)

    def test_shadow_works_everything_out_and_transmits_and_stores_nothing(self):
        self.set_limits(all_per_10m=10)
        before = self.stored()
        # A first message would be answered and welcomed: three transmissions each.
        self.assertEqual(self.say("LLM PING", shadow=True), ("SHADOW", None))
        self.assertEqual(self.say("TOUR", SECOND, shadow=True), ("SHADOW", None))
        # Two welcomes in the hour. A third newcomer would get the answer alone.
        self.assertEqual(self.say("REG", OTHER, shadow=True), ("SHADOW", None))
        self.assertEqual(self.say(question="thanks", key=OTHER, shadow=True), ("no_reply", None))
        # A LEAVE clears the shadow's own memory of that person as well.
        self.assertEqual(self.desk.shadow.own(self.desk._ref(OTHER), self.now), (1, 1))
        self.assertEqual(self.say("LEAVE", OTHER, shadow=True), ("answer", None))
        self.assertEqual(self.desk.shadow.own(self.desk._ref(OTHER), self.now), (0, 0))
        for _ in range(2):
            self.assertEqual(self.say("HELP", shadow=True), ("SHADOW", None))
        # The limits are applied to what would have been sent, so the status shows what they would refuse.
        self.assertEqual(self.say("HELP", shadow=True), ("visitor limit", None))
        self.assertEqual(self.say("HELP", "f6" * 32, shadow=True), ("SHADOW", None))
        self.assertEqual(self.say("HELP", "f7" * 32, shadow=True), ("all visitors limit", None))
        self.assertEqual(self.transport.asked, [])
        self.assertEqual(self.transport.sent, [])
        self.assertEqual(self.counts(), {"would_answer": 7, "would_welcome": 2, "would_no_reply": 1, "forgotten": 1,
                                         "would_refuse:visitor limit": 1, "would_refuse:all visitors limit": 1})
        # On disk: the daily numbers, and nothing else changed. No hash of anybody.
        after = json.loads(self.stored())
        self.assertEqual(len(after.pop("visitor_counts")), 6)
        earlier = json.loads(before)
        earlier.pop("visitor_counts")
        self.assertEqual(after, earlier)
        for key in (VISITOR, SECOND, OTHER):
            self.assertNotIn(self.desk._ref(key), self.stored())
        self.assertEqual(self.desk.status()["replies_24h"], 0)
        # A shadow message from someone never takes the place of a real reply that waits.
        self.transport.refusals = [BUSY]
        self.now += 700
        self.assertEqual(self.say("HELP", SECOND), (WAIT, None))
        self.assertEqual(self.say("MESH", SECOND, shadow=True), ("SHADOW", None))
        self.assertEqual(self.desk.status()["waiting"], 1)

    def test_the_stations_own_counts_reach_the_status_as_numbers(self):
        self.desk.count({"seen": 4, "passed": 3, "limited": 1})
        self.desk.count({"seen": 1, "passed": 0, "limited": 0})
        self.desk.stale()
        status = self.desk.status()
        self.assertEqual(status["today"], {"seen": 5, "passed": 3, "station_limited": 1,
                                           "refused:stale before handling": 1})
        self.assertEqual(status["last_7_days"], status["today"])
        self.assertEqual((status["stage"], status["negotiated"], status["paused"]), ("open", "open", False))
        self.assertEqual(status["limits"]["per_10m"], 3)
        # Yesterday's numbers stay in the week, and two weeks later they are deleted.
        self.now += 86400
        self.desk.count({"seen": 2, "passed": 2, "limited": 0})
        status = self.desk.status()
        self.assertEqual((status["today"]["seen"], status["last_7_days"]["seen"]), (2, 7))
        self.now += 15 * 86400
        self.desk.prune()
        self.assertEqual(self.desk.status()["last_7_days"], {})
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_counts").fetchone()[0], 0)

    def test_a_message_without_its_reception_gets_no_measured_answer(self):
        self.assertEqual(self.say("LLM PING", observed=False), ("no_reply", None))
        self.assertEqual(self.say("HELP", observed=False)[0], "IN_FLIGHT")


class Session(DeskCase):
    """The desk inside the worker's session loop, next to the approved handset."""

    def setUp(self):
        super().setUp()
        self.session = PilotSession(self.transport, self.live, visitors=self.desk)
        self.session.connected, self.session.generation = True, 1
        self.transport.welcome = False

    def deliver(self, event):
        self.session.visitor_events.put_nowait((1, time.monotonic(), event))

    def approved(self, text="HELP"):
        self.sequence += 1
        return dict(type="dm", public_key=HANDSET, recipient_key=CONSOLE, verified=True,
                    request_id=f"{self.sequence:064x}", text=text, received_at=self.now)

    # What the approved handset's station is asked for one message whose reply it floods in
    # place of the directed packet, and then for the flood that follows without a receipt.
    FLOODED = [("quote", "directed"), ("quote", "flood"), ("send", "flood")]
    AGAIN = [("quote", "second flood"), ("send", "second flood")]
    # And at a station that has a directed way back: for the directed reply, and then for the
    # flood that follows that one without a receipt.
    DIRECTED = [("quote", "directed"), ("send", "directed")]
    AFTER = [("quote", "flood"), ("send", "flood")]

    def far_handset(self, spacing, **flood):
        """The same session at a station that has no directed way back to the approved handset,
        which is six or more relays away: it refuses the directed quote for a reply to it,
        floods the reply in its place and says that one more flood may follow
        (tests.test_live_commands.FloodingTransport). Visitors are quoted as before.

        spacing: the seconds between replies to one radio, None for the shipped minute.
        flood: what the station's flood quotes carry besides, as they carry timeout_ms.
        Returns the station that the handset's replies are asked of.
        """
        self.cfg.dm_cooldown_seconds = spacing
        station = FloodingTransport(self.clock)
        station.overrides, station.flood, station.far = {"refusal": "unknown route"}, flood, True
        self.live = LiveHelp(self.gov, station, CONSOLE, mesh_summary=lambda: MESH)
        self.session = PilotSession(self.transport, self.live, visitors=self.desk)
        self.session.connected, self.session.generation = True, 1
        self.session.drain()
        return station

    def far_reply(self, station):
        """The approved handset writes, and its reply is flooded in the same pass (approved_writes)."""
        return self.approved_writes(station, self.FLOODED)

    def approved_writes(self, station, first):
        """The approved handset writes, and its reply goes out in the same pass. first: what the
        station is asked for that. Returns the message, and a function that tells what the
        station has been asked for it so far, in order: the operation, and which transmission
        of the reply it was for."""
        event = self.approved("MESH")
        # Its grace second is over (REQUEST_GRACE_SECONDS).
        self.session.events.put_nowait((1, time.monotonic() - 1, event))
        self.session.drain()
        origin = event["request_id"]
        names = {origin: "directed", pilot_requests.flood_fallback_id(origin): "flood",
                 pilot_requests.flood_retry_id(origin): "second flood"}

        def asked():
            return [(operation, names[ident]) for operation, ident, _ in station.asked]

        self.assertEqual((self.session.last_decision, asked()), ("IN_FLIGHT", first))
        return event, asked

    def approved_replies(self, start):
        """The approved handset's ledger: the state of each transmission, and when it went out."""
        rows = self.db.execute("SELECT state, created FROM delivery_transactions ORDER BY created").fetchall()
        return [(state, created - start) for state, created in rows]

    def refused(self):
        """What was refused of the approved handset's replies: how often, by reason."""
        return dict(self.db.execute("SELECT reason,n FROM suppression_counts"))

    def test_receipt_deadline_is_independent_of_the_five_second_dm_queue_age(self):
        self.session.drain()
        self.assertEqual(self.live.handle(self.approved()), "IN_FLIGHT")
        tag = self.transport.handoffs[-1][2]
        receipt = {"type": "ack", "tag": tag, "received_at": self.now + 1}
        self.session.events.put_nowait((1, time.monotonic() - 6, receipt))
        self.now += 7
        self.session.drain()
        self.assertEqual(self.session.status()["last_delivery_state"], "ACKNOWLEDGED")

    def test_queued_receipts_settle_before_maintenance_even_after_a_slow_send(self):
        self.session.drain()
        self.assertEqual(self.say("HELP")[0], "IN_FLIGHT")
        self.assertEqual(self.live.handle(self.approved()), "IN_FLIGHT")
        self.session.queue_receipt(dict(type="visitor_ack", tag=self.transport.sent[0][3], received_at=self.now + 1))
        self.session.queue_receipt(dict(type="ack", tag=self.transport.handoffs[-1][2], received_at=self.now + 2))
        self.now += 25
        self.session.drain()
        self.assertEqual(self.session.status()["last_delivery_state"], "ACKNOWLEDGED")
        self.assertEqual(self.counts()["acknowledged"], 1)

    def test_receipt_during_visitor_processing_is_settled_before_step_expires_it(self):
        self.session.drain()
        self.assertEqual(self.say("HELP")[0], "IN_FLIGHT")
        tag = self.transport.sent[-1][3]
        self.now += ACK_WINDOW - 2
        self.deliver(self.message("MESH", SECOND))
        offer = self.desk.offer

        def slow_offer(event):
            result = offer(event)
            self.session.queue_receipt(dict(type="visitor_ack", tag=tag, received_at=self.now + 1))
            self.now += 3
            return result

        with patch.object(self.desk, "offer", side_effect=slow_offer):
            self.session.drain()
        state = self.db.execute("SELECT state FROM visitor_replies WHERE ack_tag=?", (tag,)).fetchone()
        self.assertEqual(state[0], "ACKNOWLEDGED")

    def test_receipt_queues_are_bounded_and_do_not_cross_reconnections(self):
        self.session.drain()
        self.assertEqual(self.say("HELP")[0], "IN_FLIGHT")
        self.session.queue_receipt(dict(type="visitor_ack", tag=self.transport.sent[-1][3], received_at=self.now))
        for n in range(self.session.acks.maxsize + 2):
            self.session.queue_receipt(dict(type="ack", tag=n, received_at=self.now))
        self.assertEqual(self.session.status()["ack_queue_drops"], {"approved": 2, "visitor": 0})
        self.session.generation += 1
        self.session.drain()
        self.assertNotIn("acknowledged", self.counts())
        self.assertEqual(self.db.execute("SELECT state FROM visitor_replies").fetchone()[0], "UNKNOWN_DELIVERY")

    def test_the_approved_handset_goes_first_and_its_acknowledgement_is_waited_for(self):
        self.deliver(self.message("HELP"))
        self.session.events.put_nowait((1, time.monotonic(), self.approved()))
        self.now += 1.1
        self.session.drain()
        # The approved request is in its grace second. The visitor's reply stands aside.
        self.assertIsNotNone(self.session.pending_dm)
        self.assertEqual(self.transport.sent, [])
        self.assertEqual(self.desk.status()["waiting"], 1)
        with patch("mesh_edge.pilot.REQUEST_GRACE_SECONDS", 0):
            self.session.drain()
        self.assertEqual(self.session.last_decision, "IN_FLIGHT")
        self.assertEqual(len(self.transport.handoffs), 1)
        # Still nothing for the visitor while the approved reply waits for its acknowledgement.
        self.session.drain()
        self.assertEqual(self.transport.sent, [])
        self.session.events.put_nowait((1, time.monotonic(), {"type": "ack", "tag": int(self.now)}))
        self.session.drain()
        self.assertEqual(self.session.status()["last_delivery_state"], "ACKNOWLEDGED")
        self.assertEqual([sent[:2] for sent in self.transport.sent], [(VISITOR, features.visitor_help(self.cfg))])
        # The visitor's acknowledgement is not the approved handset's, and reaches the desk.
        self.session.events.put_nowait((1, time.monotonic(), {"type": "ack", "tag": self.transport.sent[0][3]}))
        self.session.drain()
        self.assertEqual(self.db.execute("SELECT state FROM visitor_replies").fetchone()[0], "ACKNOWLEDGED")
        status = self.session.status()["visitors"]
        self.assertEqual((status["today"]["answered"], status["today"]["acknowledged"], status["error"]), (1, 1, None))

    def test_a_visitor_goes_next_as_soon_as_the_approved_replys_receipt_time_runs_out(self):
        """An approved reply without a receipt holds visitors until its own time is up, not until a tick."""
        quote, send = self.transport.quote, self.transport.send_directed

        def flood_quote(key, text, stamp, *, visitor=False, flood_fallback=False, **more):
            result = quote(key, text, stamp, visitor=visitor, flood_fallback=flood_fallback, **more)
            if flood_fallback and not visitor:
                # The station floods the approved reply's fallback. A resend changes the
                # attempt number, so its receipt differs from the directed reply's.
                result = dict(result, is_flood=True, flood_fallback=True, learned_directed=False,
                              expected_ack=result["expected_ack"] + 1)
            return result

        def flood_send(*args, visitor=False, flood_fallback=False, **more):
            result = send(*args, visitor=visitor, flood_fallback=flood_fallback, **more)
            return dict(result, is_flood=True, flood_fallback=True) if flood_fallback and not visitor else result

        self.transport.quote, self.transport.send_directed = flood_quote, flood_send
        self.session.drain()
        start = self.now
        self.assertEqual(self.live.handle(self.approved()), "IN_FLIGHT")
        self.deliver(self.message("HELP"))
        for _ in range(60):
            self.now += 1
            self.session.drain()
            if self.transport.sent:
                break
        # Neither the directed reply nor its flood got a receipt, and nothing ran the tick
        # (service.py), whose next run could be up to 30 seconds away.
        rows = self.db.execute("SELECT state, created FROM delivery_transactions ORDER BY created").fetchall()
        self.assertEqual([(state, created - start) for state, created in rows],
                         [("UNKNOWN_DELIVERY", 0), ("UNKNOWN_DELIVERY", ACK_WINDOW)])
        self.assertEqual(self.now - start, 2 * ACK_WINDOW)
        self.assertEqual([sent[:2] for sent in self.transport.sent], [(VISITOR, features.visitor_help(self.cfg))])

    def held_for_one_receipt_time(self, wait, **flood):
        """With a minute between replies to one radio, as shipped: a reply to the approved
        handset is flooded first and gets no receipt. A visitor who wrote a second later is
        answered when that flood's receipt time is over, and not later."""
        station = self.far_handset(None, **flood)
        self.assertEqual(self.cfg.effective_dm_cooldown, 60)
        start = self.now
        _, asked = self.far_reply(station)
        # Nothing stands by behind the flood, and nothing is held for another try.
        self.assertIsNone(self.gov.standby)
        self.assertIsNone(self.gov.deferred)
        self.assertFalse(self.session.retrying)
        self.now += 1
        self.deliver(self.message("HELP"))
        while self.now < start + wait - 1:
            self.now += 1
            self.session.drain()
            self.assertFalse(self.session.retrying)
        self.assertEqual((self.transport.sent, self.desk.status()["waiting"]), ([], 1))
        # The receipt time ends without a receipt, and the visitor is answered in that pass.
        self.now += 1
        self.session.drain()
        self.assertEqual([sent[:2] for sent in self.transport.sent], [(VISITOR, features.visitor_help(self.cfg))])
        answered = [row[0] - start for row in self.db.execute("SELECT created FROM visitor_replies")]
        self.assertEqual(answered, [wait])
        self.session.queue_receipt(dict(type="visitor_ack", tag=self.transport.sent[0][3], received_at=self.now))
        # However long it is left, the station is asked for nothing more of the approved
        # reply. Nothing was refused either: a second flood was never kept.
        for _ in range(2 * int(DEFER_SECONDS)):
            self.now += 1
            self.session.drain()
            self.assertFalse(self.session.retrying)
        self.assertEqual((asked(), len(self.transport.sent)), (self.FLOODED, 1))
        self.assertEqual((self.approved_replies(start), self.refused()), ([("UNKNOWN_DELIVERY", 0)], {}))
        # What the operator reads is how the reply ended, not a refusal of a flood nobody was owed.
        self.assertEqual(self.session.status()["last_decision"], "UNKNOWN_DELIVERY")
        self.assertEqual(self.counts()["acknowledged"], 1)
        self.assertIsNone(self.session.last_visitor_error)

    def test_at_the_shipped_spacing_a_far_approved_reply_holds_a_visitor_for_one_receipt_time_and_no_longer(self):
        # The station quoted no time for the flood: the worker waits its own ten seconds.
        self.held_for_one_receipt_time(ACK_WINDOW)

    def test_at_the_shipped_spacing_a_visitor_is_answered_behind_the_longest_wait_of_a_far_approved_reply(self):
        # The longest receipt time the station quotes by distance, 45 s. The visitor wrote a
        # second after the approved handset and is answered inside the 75 s a visitor's reply
        # has. Behind a second flood held for the spacing, a minute after the first, and then
        # awaited as long again, those 75 s would have run out.
        longest = pilot_requests.FLOOD_WAIT_MAX_MS
        self.assertLess(longest // 1000, WAIT_SECONDS - 1)
        self.held_for_one_receipt_time(longest // 1000, timeout_ms=longest)

    def test_with_no_spacing_a_far_approved_replys_second_flood_stands_by_and_a_visitor_waits_behind_it(self):
        """As at the station the far radios were measured at: a reply that was flooded first
        is flooded once more when no receipt comes, and a visitor waits for both receipt times."""
        station = self.far_handset(0)
        start = self.now
        event, asked = self.far_reply(station)
        # The second flood stands by. That is not a reply held for another try.
        self.assertIsInstance(self.gov.standby, dict)
        self.assertEqual(self.gov.standby["event"]["request_id"], pilot_requests.flood_retry_id(event["request_id"]))
        self.assertIsNone(self.gov.deferred)
        self.assertFalse(self.session.retrying)
        self.now += 1
        self.deliver(self.message("HELP"))
        for second in range(2, 2 * ACK_WINDOW):
            self.now = start + second
            self.session.drain()
            # The second flood goes out when the first one's receipt time is over. The visitor
            # waits for the receipt time of that flood as well.
            self.assertEqual((asked(), self.transport.sent),
                             (self.FLOODED if second < ACK_WINDOW else self.FLOODED + self.AGAIN, []), second)
        self.assertIsNone(self.gov.standby)
        self.now = start + 2 * ACK_WINDOW
        self.session.drain()
        self.assertEqual([sent[:2] for sent in self.transport.sent], [(VISITOR, features.visitor_help(self.cfg))])
        self.assertEqual(self.approved_replies(start), [("UNKNOWN_DELIVERY", 0), ("UNKNOWN_DELIVERY", ACK_WINDOW)])
        self.assertEqual((asked(), self.refused()), (self.FLOODED + self.AGAIN, {}))

    def test_a_far_approved_replys_second_flood_that_the_spacing_stops_is_dropped_and_the_visitor_goes_at_once(self):
        """The operator sets a spacing while the second flood stands by. At its time the flood
        is dropped and counted. It is not held for the spacing, so the visitor behind it is
        answered in that pass and not a minute later."""
        station = self.far_handset(0)
        start = self.now
        _, asked = self.far_reply(station)
        self.assertIsInstance(self.gov.standby, dict)
        self.now += 1
        self.deliver(self.message("HELP"))
        # As the service applies a change: a new configuration in place of the old one.
        self.cfg = self.gov.config = self.cfg.updated({"dm_cooldown_seconds": 60})
        for second in range(2, ACK_WINDOW):
            self.now = start + second
            self.session.drain()
        self.assertEqual((self.transport.sent, self.desk.status()["waiting"]), ([], 1))
        self.now = start + ACK_WINDOW
        self.session.drain()
        # Dropped: nothing stands by, nothing is held, and the session waits for no other try.
        self.assertIsNone(self.gov.standby)
        self.assertIsNone(self.gov.deferred)
        self.assertFalse(self.session.retrying)
        self.assertEqual((asked(), self.refused()), (self.FLOODED, {"user cooldown": 1}))
        self.assertEqual([sent[:2] for sent in self.transport.sent], [(VISITOR, features.visitor_help(self.cfg))])
        self.session.queue_receipt(dict(type="visitor_ack", tag=self.transport.sent[0][3], received_at=self.now))
        for _ in range(2 * int(DEFER_SECONDS)):
            self.now += 1
            self.session.drain()
        # Counted once, and the station was never asked for it.
        self.assertEqual((asked(), self.refused(), len(self.transport.sent)), (self.FLOODED, {"user cooldown": 1}, 1))
        self.assertEqual(self.approved_replies(start), [("UNKNOWN_DELIVERY", 0)])

    def test_at_the_shipped_spacing_a_directed_approved_replys_flood_still_holds_a_visitor_for_the_minute(self):
        """Unchanged for a near handset. This station has a directed way back to the approved
        handset. The reply goes out directed and gets no receipt, and the flood that follows
        it waits in the deferred slot until the minute between replies is over. A visitor who
        wrote a second after the approved handset waits behind that flood and its receipt
        time, and is still answered inside the 75 s that a visitor's reply has."""
        station = self.far_handset(None)
        station.overrides = {}                              # not far: it quotes the directed reply
        minute = self.cfg.effective_dm_cooldown
        self.assertEqual(minute, 60)
        start = self.now
        _, asked = self.approved_writes(station, self.DIRECTED)
        self.now += 1
        self.deliver(self.message("HELP"))
        held = []
        for second in range(2, minute + ACK_WINDOW):
            self.now = start + second
            self.session.drain()
            if self.session.retrying:
                held.append(second)
                waiting = self.gov.deferred
                self.assertEqual((waiting["cause"], waiting["due"] - start), ("user cooldown", minute))
            self.assertEqual((asked(), self.transport.sent),
                             (self.DIRECTED if second < minute else self.DIRECTED + self.AFTER, []), second)
        # From the end of the directed reply's receipt time the flood was held for the spacing,
        # and it went out when the minute was over.
        self.assertEqual(held, list(range(ACK_WINDOW, minute)))
        self.now = start + minute + ACK_WINDOW
        self.session.drain()
        self.assertEqual([sent[:2] for sent in self.transport.sent], [(VISITOR, features.visitor_help(self.cfg))])
        self.assertLess(self.now - (start + 1), WAIT_SECONDS)
        self.assertEqual(self.approved_replies(start), [("UNKNOWN_DELIVERY", 0), ("UNKNOWN_DELIVERY", minute)])
        self.assertEqual((asked(), self.refused()), (self.DIRECTED + self.AFTER, {}))

    def test_a_visitors_second_flood_stands_aside_for_the_approved_handset_and_then_goes(self):
        """The flood that stands behind a flooded reply is a visitor's transmission like any
        other: it is not offered to the radio while the approved handset waits for a receipt."""
        self.session.drain()
        start = self.now
        self.transport.refusals, self.transport.far = [visitors.NO_ROUTE], True
        self.deliver(self.message("HELP"))
        self.now += 1.1
        self.session.drain()
        original = self.transport.asked[0][2]
        self.assertEqual([sent[2] for sent in self.transport.sent], [pilot_requests.flood_fallback_id(original)])
        # The approved handset writes while the visitor's flood is still awaited.
        self.now = start + ACK_WINDOW - 1
        self.assertEqual(self.live.handle(self.approved()), "IN_FLIGHT")
        tag = self.transport.handoffs[-1][2]
        # The visitor's receipt time runs out two seconds later. The second flood is due, and stands aside.
        for seconds in (2, 3, 4):
            self.now = start + ACK_WINDOW + seconds
            self.session.drain()
            self.assertEqual(len(self.transport.sent), 1)
        self.session.events.put_nowait((1, time.monotonic(), {"type": "ack", "tag": tag}))
        self.session.drain()
        self.assertEqual(self.session.status()["last_delivery_state"], "ACKNOWLEDGED")
        # The approved handset waits for nothing now, and the second flood goes out under its own request id.
        self.assertEqual([sent[2] for sent in self.transport.sent[1:]], [pilot_requests.flood_retry_id(original)])
        self.assertIsNone(self.session.last_visitor_error)

    def test_a_receipt_queued_in_time_ends_the_second_flood_however_late_the_loop_gets_to_it(self):
        self.session.drain()
        self.transport.refusals, self.transport.far = [visitors.NO_ROUTE], True
        self.deliver(self.message("HELP"))
        self.now += 1.1
        self.session.drain()
        self.assertTrue(self.desk.busy())
        # The listener notes when the receipt arrived: a second after the flood went out.
        self.session.queue_receipt(dict(type="visitor_ack", tag=self.transport.sent[0][3], received_at=self.now + 1))
        # The loop is held up until long after the flood's receipt time. Receipts are settled
        # before the desk steps, so no second flood goes out on what the ledger said before.
        self.now += 25
        self.session.drain()
        self.assertEqual([row[0] for row in self.db.execute("SELECT state FROM visitor_replies")], ["ACKNOWLEDGED"])
        self.assertEqual(len(self.transport.sent), 1)
        self.assertFalse(self.desk.busy())

    def test_a_visitor_waits_while_the_approved_handsets_tour_is_under_way(self):
        from mesh_edge.tour import FollowUps

        follow = self.live.follow
        self.assertIsInstance(follow, FollowUps)
        self.deliver(self.message("HELP"))
        # A visitor's reply sent now could delay the approved handset's next page.
        follow.run = dict(key=HANDSET)
        with patch.object(follow, "step"):
            self.now += 1.1
            for _ in range(3):
                self.session.drain()
                self.now += 2
            self.assertEqual(self.transport.sent, [])
            self.assertEqual(self.desk.status()["waiting"], 1)
            follow.run = None
            self.session.drain()
        self.assertEqual([sent[:2] for sent in self.transport.sent], [(VISITOR, features.visitor_help(self.cfg))])

    def test_acknowledgements_of_visitor_replies_have_a_queue_of_their_own(self):
        self.deliver(self.message("HELP"))
        self.now += 1.1
        self.session.drain()
        tag = self.transport.sent[0][3]
        frames = [{"type": "connected", "visitors": "open"}]
        frames += [{"type": "visitor_ack", "tag": tag}] + [{"type": "visitor_ack", "tag": n} for n in range(1, 40)]

        calls = []

        def events():
            calls.append(None)
            if len(calls) == 1:
                yield from frames
            # A second call would mean the connection was ended and opened again.
            self.session.stop.set()

        self.transport.events = events
        self.transport.close_stream = lambda: None
        # The same connection as the reply went out on: the greeting makes it number one again.
        self.session.generation = 0
        self.session._listen()
        # Forty acknowledgements took none of the approved handset's sixteen places, and the
        # ones that found no room were dropped without ending the connection.
        self.assertIsNone(self.session.last_error)
        self.assertEqual((self.session.events.qsize(), self.session.visitor_acks.qsize()), (0, 16))
        self.assertEqual(self.session.status()["ack_queue_drops"], {"approved": 0, "visitor": 24})
        self.session.connected = True
        self.session.drain()
        self.assertEqual(self.db.execute("SELECT state FROM visitor_replies").fetchone()[0], "ACKNOWLEDGED")
        self.assertEqual(self.session.visitor_acks.qsize(), 0)

    def test_a_leave_the_main_loop_reaches_too_late_still_deletes(self):
        self.deliver(self.message("HELP"))
        self.now += 1.1
        self.session.drain()
        self.session.events.put_nowait((1, time.monotonic(), {"type": "ack", "tag": self.transport.sent[0][3]}))
        self.session.drain()
        ref = self.desk._ref(VISITOR)
        self.assertTrue(self.desk.ledger.known(ref, self.now))
        self.session.visitor_events.put_nowait((1, time.monotonic() - 6, self.message("LEAVE")))
        self.session.drain()
        self.assertFalse(self.desk.ledger.known(ref, self.now))
        self.assertNotIn(ref, self.stored())
        self.assertEqual(len(self.transport.sent), 1)

    def test_counts_arrive_from_the_listener_without_touching_the_database_there(self):
        frames = [{"type": "connected", "visitors": "open"},
                  {"type": "visitors", "seen": 3, "passed": 2, "limited": 1, "repeats": 2},
                  {"type": "visitors", "seen": 1, "passed": 0, "limited": 0}]
        frames += [self.message("HELP", f"{n:02x}" * 32) for n in range(160, 172)]

        def events():
            yield from frames
            self.session.stop.set()

        self.transport.events = events
        self.transport.close_stream = lambda: None
        self.session.generation = 0
        self.session._listen()
        # Eight places. The rest were dropped and counted, and the connection was not ended.
        self.assertIsNone(self.session.last_error)
        self.assertEqual(self.session.visitor_events.qsize(), 8)
        self.assertEqual(self.session.visitor_counts, {"seen": 4, "passed": 2, "limited": 5, "repeats": 2})
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_counts").fetchone()[0], 0)
        self.session.connected = True
        self.session.drain()
        self.assertEqual(self.session.visitor_counts, {})
        today = self.desk.status()["today"]
        self.assertEqual((today["seen"], today["passed"], today["station_limited"]), (4, 2, 5))
        # Later attempts of a message that had its reply: counted, and nothing else is known of them.
        self.assertEqual(today["repeats"], 2)
        # Four of the eight wait for the radio. The other four found the desk's own queue full.
        self.assertEqual((self.desk.status()["waiting"], today["refused:visitor queue full"]), (MAX_WAITING, 4))

    def test_an_old_or_foreign_message_is_dropped_and_a_fault_in_the_desk_stops_nothing(self):
        self.session.visitor_events.put_nowait((1, time.monotonic() - 6, self.message("HELP")))
        self.session.visitor_events.put_nowait((7, time.monotonic(), self.message("HELP", SECOND)))
        self.session.drain()
        self.assertEqual(self.desk.status()["waiting"], 0)
        self.assertEqual(self.counts(), {"refused:stale before handling": 1})
        with patch.object(self.desk, "offer", side_effect=KeyError("fault")):
            self.deliver(self.message("HELP"))
            self.session.drain()
        self.assertEqual(self.session.last_visitor_error, "KeyError")
        self.assertEqual(self.session.status()["visitors"]["error"], "KeyError")
        # The approved handset is answered as if nothing had happened.
        self.session.events.put_nowait((1, time.monotonic(), self.approved()))
        with patch("mesh_edge.pilot.REQUEST_GRACE_SECONDS", 0):
            self.session.drain()
        self.assertEqual(self.session.last_decision, "IN_FLIGHT")

    def test_a_new_connection_ends_what_the_old_one_left(self):
        self.transport.refusals = [BUSY] * 5
        self.deliver(self.message("HELP"))
        self.now += 1.1
        self.session.drain()
        self.assertEqual(self.desk.status()["waiting"], 1)
        self.session.generation = 2
        self.session.drain()
        self.assertEqual(self.desk.status()["waiting"], 0)
        self.assertEqual(self.counts()["refused:disconnected before reply"], 1)
        self.deliver(self.message("HELP"))
        self.session.thread = MagicMock(is_alive=lambda: False)
        self.transport.close_stream = lambda: None
        self.session.close()
        self.assertTrue(self.session.visitor_events.empty())

    def test_without_the_stage_the_session_is_as_before(self):
        plain = PilotSession(self.transport, self.live)
        plain.connected, plain.generation = True, 1
        self.assertIsNone(plain.visitors)
        self.assertNotIn("visitors", plain.status())
        plain.drain()


class Service(unittest.TestCase):
    """The service builds the desk from the commissioned stage and gives the operator its switches."""

    def platform(self, db=None, **changes):
        from mesh_edge.service import Platform

        if db is None:
            db = connect()
            self.addCleanup(db.close)
        directory = self.enterContext(tempfile.TemporaryDirectory())
        token = Path(directory) / "token"
        token.write_text("ba" * 32)
        os.chmod(token, 0o600)
        self.enterContext(patch.dict(os.environ, MESH_EDGE_PILOT_TOKEN_FILE=str(token)))
        platform = Platform(db, config(**changes), clock=lambda: 1_800_000_000, linktest_settings={})
        self.addCleanup(platform.worker.shutdown)
        if platform.pilot and platform.pilot.visitors:
            self.addCleanup(platform.pilot.visitors.shadow.db.close)
        if platform.linktest_model is not None:
            self.addCleanup(platform.linktest_model.close)
        return platform

    def test_open_chat_uses_the_shared_model_without_approved_history(self):
        platform = self.platform(ai=True)
        guest = platform.pilot.visitors.chat
        self.assertIs(guest.model, platform.chat.model)
        self.assertIsNot(guest.turns, platform.chat.turns)
        guest.control(VISITOR, "CHAT ON")
        platform.admin("configure", {"ai": False})
        platform.admin("configure", {"ai": True})
        self.assertFalse(guest.on(VISITOR))
        self.assertIsNone(self.platform(ai=True, visitors="shadow", visitor_review="").pilot.visitors.chat)

    def test_a_kept_decision_to_arm_at_boot_outlives_this_option_and_ends_when_a_stage_is_commissioned(self):
        import hashlib
        import json
        from dataclasses import asdict, fields
        from unittest.mock import Mock

        from mesh_edge.service import Platform

        def station(db, **changes):
            pilot = Mock()
            pilot.status.return_value = dict(connected=True, linktest_live_negotiated=True,
                                             linktest_channel_negotiated=True, stream_error=None)
            with patch("mesh_edge.service.create_session", return_value=pilot):
                p = Platform(db, config(linktest_live="#bot", **changes), clock=lambda: 1_800_000_000,
                             linktest_settings={})
            self.addCleanup(p.worker.shutdown)
            self.addCleanup(p.linktest_model.close)
            pilot.responder.arm.side_effect = lambda: p.governor.arm_help(CONSOLE)
            pilot.responder.armed.side_effect = lambda: p.governor.help_armed(CONSOLE)
            p.linktest_channel = True
            return p

        db = connect()
        self.addCleanup(db.close)
        p = station(db, visitors="off", visitor_review="")
        # What a worker from before this option kept the decision under: the commissioning
        # without any of the visitor fields.
        commissioning = asdict(p.base)
        new = {"visitors", "visitor_keys", "visitor_review", "visitor_limits", "visitor_wywo"}
        self.assertEqual(new, {field.name for field in fields(p.base) if field.name.startswith("visitor")})
        before = hashlib.sha256(json.dumps({name: value for name, value in commissioning.items() if name not in new},
                                           sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with db:
            db.execute("INSERT OR REPLACE INTO settings VALUES('linktest_boot_approval',?)", (before,))
            db.execute("INSERT OR REPLACE INTO settings VALUES('tx_kill','false')")
        self.assertTrue(p.boot_arm()["armed"])
        # The same decision does not arm a station that has since been commissioned to answer
        # other people. The operator arms that station, and keeps the decision, anew.
        p.governor._arm_nonce = "another process"
        staged = station(db, visitors="count", visitor_review="")
        staged.governor._arm_nonce = "another process again"
        self.assertFalse(staged.boot_arm()["armed"])
        self.assertTrue(staged.boot_arm(remember=True)["armed"])
        staged.governor._arm_nonce = "after the next boot"
        self.assertTrue(staged.boot_arm()["armed"])

    def test_the_desk_is_built_with_a_formatter_of_its_own_and_station_facts_only(self):
        p = self.platform(visitors="named", visitor_review="", visitor_keys=[VISITOR])
        desk = p.pilot.visitors
        self.assertIsInstance(desk, VisitorDesk)
        self.assertEqual((p.pilot.transport.visitors, p.pilot.transport.visitor_keys), ("named", frozenset({VISITOR})))
        # What a visitor is told, and how often, never touches the approved handset's rations.
        self.assertIs(desk.linktest, p.visitor_linktest)
        for approved in (p.linktest.worker, p.live_linktest.worker):
            self.assertIsNot(desk.linktest, approved)
            self.assertIsNot(desk.linktest.router, approved.router)
        self.assertIsNone(desk.reference())
        self.assertIsInstance(desk.context(1_800_000_000), dict)
        self.assertIsInstance(desk.mesh_summary(), str)
        self.assertEqual(desk.companion_key, CONSOLE)
        status = p.admin("pilot_status", {})["visitors"]
        self.assertEqual((status["stage"], status["negotiated"], status["paused"], status["error"]),
                         ("named", None, False, None))
        # The stage that only counts needs no formatter, and a station without a stage has no desk.
        counting = self.platform(visitors="count", visitor_review="")
        self.assertIsNone(counting.visitor_linktest)
        self.assertIsNone(counting.pilot.visitors.linktest)
        self.assertEqual(counting.admin("visitors", {"operation": "status"})["stage"], "count")
        plain = self.platform(visitors="off", visitor_review="")
        self.assertIsNone(plain.pilot.visitors)
        self.assertEqual(plain.pilot.transport.visitors, "off")
        self.assertNotIn("visitors", plain.admin("pilot_status", {}))
        self.assertEqual(plain.admin("visitors", {"operation": "status"}), {"stage": "off"})
        for operation in ("pause", "resume"):
            with self.assertRaises(ValueError):
                plain.admin("visitors", {"operation": operation})

    def test_the_operator_can_pause_visitors_and_change_a_limit_without_an_install(self):
        p = self.platform()
        desk = p.pilot.visitors
        status = p.admin("visitors", {"operation": "status"})
        self.assertEqual((status["stage"], status["paused"], status["limits"]["per_10m"]), ("open", False, 3))
        self.assertEqual(p.admin("visitors", {"operation": "pause"}), {"paused": True})
        self.assertTrue(p.admin("visitors", {"operation": "status"})["paused"])
        self.assertEqual(p.admin("visitors", {"operation": "resume"}), {"paused": False})
        changed = p.admin("visitors", {"operation": "limit", "name": "per_10m", "value": 2})
        self.assertEqual(changed["limits"]["per_10m"], 2)
        self.assertEqual(changed["limits"]["all_per_10m"], 6)
        self.assertEqual(desk.config.visitor_limit("per_10m"), 2)
        p.admin("visitors", {"operation": "limit", "name": "welcomes_per_hour", "value": 0})
        # Both are kept for the next start of the service, with the operator's other settings.
        self.assertEqual(p.saved_overrides()["visitor_limits"], {"per_10m": 2, "welcomes_per_hour": 0})
        for bad in ({"operation": "limit", "name": "per_10m", "value": 13},
                    {"operation": "limit", "name": "per_10m", "value": 0},
                    {"operation": "limit", "name": "per_minute", "value": 1},
                    {"operation": "limit", "name": "per_10m", "value": "2"},
                    {"operation": "limit", "name": "per_10m"}, {"operation": "status", "more": 1},
                    {"operation": "open"}, {}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                p.admin("visitors", bad)
        self.assertEqual(p.config.visitor_limits, {"per_10m": 2, "welcomes_per_hour": 0})
        # The stage itself is commissioning. No setting of the service changes it.
        for change in ({"visitors": "off"}, {"visitors": "open"}, {"visitor_keys": [VISITOR]},
                       {"visitor_review": "Another review."}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                p.admin("configure", change)
        self.assertEqual(p.config.visitors, "open")
        # An operating mode without live replies has no visitors, whatever was commissioned.
        for mode in ("OFF", "PASSIVE", "SHADOW"):
            view = p.operating_config(p.base, mode)
            self.assertEqual((view.visitors, view.visitor_keys, view.visitor_review), ("off", (), ""))
        self.assertEqual(p.base.visitors, "open")
        # A limit an operator set stays valid when the stage is switched off later.
        self.assertEqual(config(visitors="off", visitor_review="", visitor_limits={"per_10m": 2}).visitors, "off")

    def test_a_station_without_a_stage_keeps_nothing_about_visitors(self):
        now = 1_800_000_000
        p = self.platform()
        db, desk = p.db, p.pilot.visitors
        ref = desk._ref(VISITOR)
        with db:
            desk.ledger.see(ref, now)
            desk.ledger.welcome(ref, now)
            desk.ledger.mark("new", now)
            desk.ledger.record("token", ref, "request", now, "ACKNOWLEDGED", 460, 7, "reply")
        desk.count({"seen": 3, "passed": 3, "limited": 0})
        desk.pause(True)
        # The same database, started again after the stage was switched off.
        off = self.platform(db, visitors="off", visitor_review="")
        self.assertIsNone(off.pilot.visitors)
        for table in ("visitor_replies", "visitor_known", "visitor_welcomes", "visitor_marks"):
            self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0, table)
        self.assertIsNone(db.execute("SELECT 1 FROM settings WHERE key='visitor_ref_key'").fetchone())
        # The day's numbers name nobody and stay for the operator.
        self.assertEqual(dict(db.execute("SELECT name,n FROM visitor_counts").fetchall()), {"seen": 3, "passed": 3})
        # Commissioned again later, the same person is somebody new, and the operator's pause still holds.
        again = self.platform(db).pilot.visitors
        self.assertNotEqual(again._ref(VISITOR), ref)
        self.assertTrue(again.paused)
        # A stage that answers nobody keeps nothing about anybody either.
        with db:
            again.ledger.see(again._ref(VISITOR), now)
        for stage in ("count", "shadow"):
            self.platform(db, visitors=stage, visitor_review="")
            self.assertEqual(db.execute("SELECT count(*) FROM visitor_known").fetchone()[0], 0, stage)
        # A station that never had a stage has no such tables.
        never = self.platform(visitors="off", visitor_review="")
        self.assertEqual(never.db.execute(
            "SELECT count(*) FROM sqlite_master WHERE name LIKE 'visitor%'").fetchone()[0], 0)

    def test_a_passive_mode_keeps_the_records_the_limits_are_counted_from_and_goes_on_expiring_them(self):
        now = [1_800_000_000]
        p = self.platform()
        p.clock = p.governor.clock = lambda: now[0]
        db, desk = p.db, p.pilot.visitors
        ref, other = desk._ref(VISITOR), desk._ref(SECOND)
        with db:
            for who in (ref, other):
                desk.ledger.see(who, now[0])
                desk.ledger.welcome(who, now[0])
            desk.ledger.mark("welcome", now[0])
            desk.ledger.record("token", ref, "request", now[0], "ACKNOWLEDGED", 460, 7, "reply")
        # The operator switches to a passive mode and back. Nobody is answered meanwhile, and
        # the day's replies, the welcome marks and the hashes are as they were.
        self.assertTrue(p.set_mode("PASSIVE"))
        self.assertIsNone(p.pilot)
        self.assertEqual(db.execute("SELECT count(*) FROM visitor_replies").fetchone()[0], 1)
        # The operator's deletion of a person reaches a visitor's records without a desk.
        p.admin("delete_user", {"public_key": SECOND})
        self.assertEqual([row[0] for row in db.execute("SELECT ref FROM visitor_known")], [ref])
        self.assertEqual([row[0] for row in db.execute("SELECT ref FROM visitor_welcomes")], [ref])
        # Expiry goes on while no desk runs: a day for the replies, thirty for the welcome.
        now[0] += 86401
        p.tick()
        self.assertEqual(db.execute("SELECT count(*) FROM visitor_replies").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT count(*) FROM visitor_known").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT count(*) FROM visitor_welcomes").fetchone()[0], 1)
        self.assertTrue(p.set_mode("PILOT"))
        back = p.pilot.visitors
        self.addCleanup(back.shadow.db.close)
        self.addCleanup(p.pilot.close)
        self.assertEqual(back._ref(VISITOR), ref)
        self.assertIsNotNone(back.ledger.welcomed(ref))
        # With a desk, the same deletion goes through it.
        p.admin("delete_user", {"public_key": VISITOR})
        self.assertIsNone(back.ledger.welcomed(ref))

    def test_the_command_line_reaches_the_same_switches(self):
        from mesh_edge import cli

        calls = []

        def control(socket, operation, args=None):
            calls.append((operation, args))
            return {"ok": True}

        with patch("mesh_edge.pilot.control", control), patch("builtins.print"):
            for argv in (["visitors", "status"], ["visitors", "pause"], ["visitors", "resume"],
                         ["visitors", "limit", "per_10m", "2"]):
                cli.main(argv)
            for argv in (["visitors", "limit"], ["visitors", "limit", "per_10m"], ["visitors", "status", "per_10m"],
                         ["visitors", "pause", "per_10m", "2"], ["visitors", "open"], ["visitors"]):
                with self.subTest(argv=argv), self.assertRaises(SystemExit), patch("sys.stderr"):
                    cli.main(argv)
        self.assertEqual(calls, [("visitors", {"operation": "status"}), ("visitors", {"operation": "pause"}),
                                 ("visitors", {"operation": "resume"}),
                                 ("visitors", {"operation": "limit", "name": "per_10m", "value": 2})])

    def test_the_advert_command_floods_by_default_and_waits_out_a_busy_station(self):
        from mesh_edge import cli

        calls, answers, naps = [], [], []

        def control(socket, operation, args=None, timeout=12):
            calls.append((operation, dict(args), timeout))
            return {"decision": answers.pop(0)}

        def run(argv, *decisions):
            calls.clear()
            answers[:] = decisions
            with patch("mesh_edge.pilot.control", control), patch("builtins.print") as shown, patch(
                    "time.sleep", naps.append):
                try:
                    cli.main(argv)
                    status = 0
                except SystemExit as stop:
                    status = stop.code
            self.assertFalse(answers)
            self.assertEqual(json.loads(shown.call_args.args[0]), {"decision": decisions[-1]})
            return status

        # A busy station spent nothing, so the same request is offered until it is taken.
        self.assertEqual(run(["advert"], "discovery quote unavailable", "declined before transmit",
                             "submitted single flood advert"), 0)
        self.assertEqual([(op, args["flood"], timeout) for op, args, timeout in calls],
                         [("manual_advert", True, 20)] * 3)
        self.assertEqual(len({args["request_id"] for _, args, _ in calls}), 1)
        self.assertRegex(calls[0][1]["request_id"], r"\A[0-9a-f]{32}\Z")
        self.assertEqual(naps, [2, 2])
        self.assertEqual(run(["advert", "--zero-hop"], "submitted single local advert"), 0)
        self.assertIs(calls[0][1]["flood"], False)
        # Anything else is final: an uncertain handoff is never asked for twice, and neither is a refusal.
        for decision in ("handoff uncertain", "user cooldown", "manual discovery disabled or disarmed"):
            self.assertEqual(run(["advert"], decision), 1)
            self.assertEqual(len(calls), 1)
        self.assertEqual(run(["advert", "--wait", "0"], "congestion or unknown load"), 1)
        self.assertEqual(len(naps), 2)


class Client(unittest.TestCase):
    """The worker's connection: what it asks of the station and what it accepts from it."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.credential = Path(temporary.name) / "token"
        self.credential.write_text("ba" * 32)
        os.chmod(self.credential, 0o600)
        self.connection = self.enterContext(patch.object(client.http.client, "HTTPConnection"))
        self.conn = self.connection.return_value
        self.hello = {"type": "connected", "public_key": HANDSET, "recipient_key": CONSOLE, "verified_channels": [],
                      "linktest_live": "dm"}

    def make(self, stage, keys=()):
        return client.OpenHopPilot(self.credential, "Demo-Relay", CONSOLE, HANDSET, live_commands=True,
                                   linktest_live="dm", visitors=stage, visitor_keys=keys)

    def stream(self, pilot, *events):
        wire = b"".join(("data: " + json.dumps(e)).encode() + b"\n\n" for e in events)
        response = io.BytesIO(wire)
        response.status = 200
        response.getheader = lambda *args: "text/event-stream"
        self.conn.getresponse.return_value = response
        gen = pilot.events()
        self.addCleanup(gen.close)
        return gen

    def frame(self, key=VISITOR, text="LLM PING", **changes):
        request, reception = "9a" * 32, "9b" * 16
        return dict(type="visitor", verified=True, recipient_key=CONSOLE, public_key=key, request_id=request,
                    packet_id=request, reception_id=reception, text=text, received_at=time.time(),
                    observation=dict(verified=True, source="sx1262_rx", request_id=request, packet_id=request,
                                     reception_id=reception, public_key=key, route="relayed", hops=2,
                                     path_hashes=["ab", "cd"], snr_db=-6.5, rssi_dbm=-101)) | changes

    def test_the_stage_is_asked_for_and_must_be_the_one_answered(self):
        for stage in ("count", "shadow", "named", "open"):
            pilot = self.make(stage, (VISITOR,) if stage == "named" else ())
            self.assertEqual(next(self.stream(pilot, self.hello | {"visitors": stage}))["visitors"], stage)
            asked = self.conn.request.call_args.kwargs["headers"]["X-Edge-Visitors"]
            # The named stage is asked for with a digest of its keys, so two ends with different lists agree on nothing.
            self.assertEqual(asked, visitors.scope(stage, pilot.visitor_keys))
            self.assertEqual(asked == stage, stage != "named")
            self.assertEqual(pilot.visitors_negotiated, stage)
        # A station that has not been given the stage says nothing, and then nobody new is answered.
        pilot = self.make("open")
        self.assertNotIn("visitors", next(self.stream(pilot, self.hello)))
        self.assertIsNone(pilot.visitors_negotiated)
        self.assertFalse(pilot.answers_visitor(VISITOR))
        # A stage that was not asked for, or another one, ends the connection.
        for stage, answer in (("off", "count"), ("shadow", "open"), ("count", "shadow"), ("open", True)):
            pilot = self.make(stage)
            with self.subTest(stage=stage, answer=answer), self.assertRaises(ValueError):
                next(self.stream(pilot, self.hello | {"visitors": answer}))
        self.assertNotIn("X-Edge-Visitors", self.conn.request.call_args_list[-4].kwargs["headers"])
        for arguments in (dict(visitors="everyone"), dict(visitors="named"), dict(visitors="open", visitor_keys=[VISITOR]),
                          dict(visitors="named", visitor_keys=[HANDSET]), dict(visitors="named", visitor_keys=[CONSOLE]),
                          dict(visitors="named", visitor_keys=[VISITOR[:10]])):
            with self.subTest(**arguments), self.assertRaises(ValueError):
                client.OpenHopPilot(self.credential, "Demo-Relay", CONSOLE, HANDSET, live_commands=True,
                                    linktest_live="dm", **arguments)
        with self.assertRaises(ValueError):
            client.OpenHopPilot(self.credential, "Demo-Relay", CONSOLE, HANDSET, visitors="count")

    def test_an_acknowledgement_the_station_marks_as_a_visitors_is_kept_apart(self):
        marked, plain = {"type": "ack", "tag": 77, "visitor": True}, {"type": "ack", "tag": 78}
        for stage, keys in (("open", ()), ("named", (VISITOR,))):
            gen = self.stream(self.make(stage, keys), self.hello | {"visitors": stage}, marked, plain,
                              marked | {"visitor": "yes"}, marked | {"tag": -1}, {"type": "heartbeat"})
            next(gen)
            self.assertEqual([next(gen) for _ in range(3)],
                             [{"type": "visitor_ack", "tag": 77}, {"type": "ack", "tag": 78}, {"type": "ack", "tag": 77}])
        # Where nobody is answered there is no such acknowledgement, and the mark means nothing.
        for stage in ("off", "count", "shadow"):
            hello = self.hello | ({"visitors": stage} if stage != "off" else {})
            gen = self.stream(self.make(stage), hello, marked)
            next(gen)
            self.assertEqual(next(gen), {"type": "ack", "tag": 77})
        # The two ends name the same thing at connect, and their two copies of it agree.
        for stage, keys in (("count", []), ("open", []), ("named", [VISITOR]), ("named", [SECOND, VISITOR])):
            self.assertEqual(visitors.scope(stage, keys), visitor_events.scope(stage, keys))
            self.assertEqual(visitors.scope(stage, keys), visitors.scope(stage, list(reversed(keys))))
        self.assertNotEqual(visitors.scope("named", [VISITOR]), visitors.scope("named", [SECOND]))

    def test_a_visitors_message_keeps_only_checked_fields(self):
        pilot = self.make("open")
        gen = self.stream(pilot, self.hello | {"visitors": "open"},
                          self.frame(extra="x", follow_ups=2, request_retry_after=600),
                          self.frame(text="LLM ASK", question="can you hear me?"), self.frame(text="REG"),
                          self.frame(text="HELP", observation=None, reception_id=None),
                          self.frame(observation=None), {"type": "visitors", "seen": 2, "passed": 1, "limited": 0})
        next(gen)
        event = next(gen)
        self.assertEqual(event["public_key"], VISITOR)
        self.assertEqual(event["follow_ups"], 2)
        self.assertEqual(event["request_retry_after"], 600)
        self.assertEqual(event["observation"]["path_hashes"], ["ab", "cd"])
        self.assertNotIn("extra", event)
        self.assertNotIn("shadow", event)
        self.assertEqual(next(gen)["question"], "can you hear me?")
        self.assertEqual(next(gen)["text"], "REG")
        self.assertNotIn("observation", next(gen))
        # A link test without its reception cannot be answered and is not passed on.
        self.assertEqual(next(gen), {"type": "heartbeat"})
        self.assertEqual(next(gen), {"type": "visitors", "seen": 2, "passed": 1, "limited": 0})

    def test_the_stations_numbers_may_name_later_attempts_of_a_message(self):
        pilot = self.make("open")
        gen = self.stream(pilot, self.hello | {"visitors": "open"},
                          {"type": "visitors", "seen": 3, "passed": 1, "limited": 0, "repeats": 2},
                          {"type": "visitors", "seen": 1, "passed": 1, "limited": 0})
        next(gen)
        self.assertEqual(next(gen), {"type": "visitors", "seen": 3, "passed": 1, "limited": 0, "repeats": 2})
        # A station that names none sends the frame it always sent.
        self.assertEqual(next(gen), {"type": "visitors", "seen": 1, "passed": 1, "limited": 0})
        for bad in (-1, True, "2", 100001):
            with self.subTest(repeats=bad), self.assertRaises(ValueError):
                pilot._visitor_count({"type": "visitors", "seen": 1, "passed": 1, "limited": 0, "repeats": bad})

    def test_frames_that_do_not_fit_the_stage_end_the_connection(self):
        bad = [
            ("open", (), self.frame(HANDSET)), ("open", (), self.frame(CONSOLE)),
            ("open", (), self.frame(VISITOR[:20])), ("open", (), self.frame(verified=False)),
            ("open", (), self.frame(recipient_key=OTHER)), ("open", (), self.frame(request_id="9a")),
            ("open", (), self.frame(text="ANYTHING")), ("open", (), self.frame(text="hello there")),
            ("open", (), self.frame(received_at="now")),
            ("open", (), self.frame(text="LLM ASK")), ("open", (), self.frame(text="LLM ASK", question="x" * 81)),
            ("open", (), self.frame(question="can you hear me?")),
            # Whether a message may be answered follows from the stage, never from the frame.
            ("open", (), self.frame(shadow=True)), ("shadow", (), self.frame()),
            ("shadow", (), self.frame(shadow=True, follow_ups=2)),
            ("shadow", (), self.frame(shadow=True, request_retry_after=10)),
            *(("open", (), self.frame(request_retry_after=n)) for n in (0, -1, 601, "60", True, None, 3.5)),
            ("named", (VISITOR,), self.frame(SECOND)), ("named", (VISITOR,), self.frame(shadow=True)),
            ("open", (), self.frame(follow_ups=3)), ("open", (), self.frame(follow_ups=True)),
            ("count", (), self.frame()), ("count", (), self.frame(shadow=True)),
            ("open", (), {"type": "visitors", "seen": -1}), ("open", (), {"type": "visitors", "seen": 1.5}),
            ("open", (), {"type": "visitors", "seen": 1, "key": VISITOR}),
        ]
        for stage, keys, frame in bad:
            pilot = self.make(stage, keys)
            gen = self.stream(pilot, self.hello | {"visitors": stage}, frame)
            next(gen)
            with self.subTest(stage=stage, frame=frame), self.assertRaises(ValueError):
                next(gen)
        # Before the stage was agreed, and without it, such frames are foreign.
        for frame in (self.frame(), {"type": "visitors", "seen": 1}):
            gen = self.stream(self.make("open"), self.hello, frame)
            next(gen)
            with self.assertRaises(ValueError):
                next(gen)
        # In the named stage a listed key may be answered and any other is shadow only.
        pilot = self.make("named", (VISITOR,))
        gen = self.stream(pilot, self.hello | {"visitors": "named"}, self.frame(), self.frame(SECOND, shadow=True))
        next(gen)
        self.assertNotIn("shadow", next(gen))
        self.assertIs(next(gen)["shadow"], True)
        self.assertTrue(pilot.answers_visitor(VISITOR))
        self.assertFalse(pilot.answers_visitor(SECOND))

    def test_a_reply_is_addressed_to_the_visitors_own_key_and_marked(self):
        pilot = self.make("open")
        next(self.stream(pilot, self.hello | {"visitors": "open"}))
        self.enterContext(patch.object(client, "_resources_ok", return_value=True))
        request = "9a" * 32

        def quoted(key):
            return dict(sent=False, quote_token="abc", is_flood=False, sender_public_key=CONSOLE,
                        recipient_public_key=key, expected_ack=321, queue_clear=True, estimated_ms=460,
                        local_tx_pct=2.5, observed_at=time.time())

        with patch.object(pilot, "_post", side_effect=[quoted(VISITOR), quoted(VISITOR) | {"sent": True}]) as post:
            quote = pilot.quote(VISITOR, "x" * 150, 12, request_id=request, visitor=True)
            self.assertEqual(pilot.send_directed(VISITOR, "x" * 150, 12, quote, request_id=request, visitor=True),
                             {"sent": True, "is_flood": False, "expected_ack": 321})
        body = post.call_args_list[0].args[0]
        self.assertEqual((body["visitor"], body["pub_key"], body["request_id"], body["operation"]),
                         (True, VISITOR, request, "quote"))
        self.assertNotIn("linktest", body)
        # The approved handset's replies carry no such mark, before and after.
        with patch.object(pilot, "_post", return_value=quoted(HANDSET)) as post:
            pilot.quote(HANDSET, "hello", 12, request_id=request)
        self.assertNotIn("visitor", post.call_args.args[0])
        with patch.object(pilot, "_post") as post:
            for arguments in ((HANDSET, "hello"), (CONSOLE, "hello"), (VISITOR, "x" * 151), (VISITOR, "two\nlines")):
                with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                    pilot.quote(*arguments, 12, request_id=request, visitor=True)
            # Without the mark a visitor's key is refused, as any key but the approved one always was.
            with self.assertRaises(ValueError):
                pilot.quote(VISITOR, "hello", 12, request_id=request)
            with self.assertRaises(ValueError):
                pilot.quote(VISITOR, "hello", 12, request_id=request, visitor=True, linktest=True)
            post.assert_not_called()
        # A quote the station addressed to somebody else is not used.
        with patch.object(pilot, "_post", return_value=quoted(SECOND)), self.assertRaises(ValueError):
            pilot.quote(VISITOR, "hello", 12, request_id=request, visitor=True)
        # In the stages that answer nobody new, no reply to a visitor leaves the worker.
        for stage, keys in (("count", ()), ("shadow", ()), ("named", (SECOND,))):
            other = self.make(stage, keys)
            next(self.stream(other, self.hello | {"visitors": stage}))
            with patch.object(other, "_post") as post, self.assertRaises(ValueError):
                other.quote(VISITOR, "hello", 12, request_id=request, visitor=True)
            post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
