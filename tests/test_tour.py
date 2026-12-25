"""The feature tour and the welcome: the one place where one message gets more than one reply."""

import itertools
import re
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import meshdiag_prompt as prompt
from deploy.live import pilot_requests
from deploy.openhop import pilot_events
from mesh_edge import commands as command_table
from mesh_edge import features, tour
from mesh_edge.commands import Commands, limit_phrase
from mesh_edge.config import Config
from mesh_edge.governor import AIRTIME, DEFER_SECONDS, Governor, request_digest
from mesh_edge.live_help import (
    ACK_WINDOW, ACK_WINDOW_MAX, BUSY, FLOOD_WINDOW, FLOODS_ALL, STRAINED, LiveHelp, ack_wait, flood_fallback_id,
    flood_retry_id, mark_reply_flood,
)
from mesh_edge.pilot import PilotSession
from mesh_edge.storage import connect
from mesh_edge.wywo_channels import channel_command
from tests.test_live_commands import FloodingTransport, RequestTransport
from tests.test_live_help import CONSOLE, HANDSET, OTHER

LOOSE = dict(dm_cooldown_seconds=0, user_per_10m=30, global_per_10m=30, global_per_day=1000)


def config(**changes):
    base = dict(mode="PILOT", live_help=True, live_commands=True, operator_approved=True,
                pilot_companion_key=CONSOLE, pilot_companion_name="Demo-Relay", users={HANDSET: "Tester"},
                meshdiag=True, wywo=True, linkiq=True, channels=("#austin",), linktest_live="dm", ai=True,
                hold_policy="APPROVED_MENTIONS", community_review="test fixture", **LOOSE)
    return Config(**(base | changes))


# Every station setting that changes what the lines say.
VARIANTS = [dict(zip(("ai", "linktest_live", "linkiq", "meshdiag", "wywo"), values))
            for values in itertools.product((True, False), ("dm", "#bot", None), (True, False), (True, False),
                                            (True, False))]
POLICIES = [dict(hold_policy="APPROVED_MENTIONS"), dict(hold_policy="EXPLICIT_HOLD", retention_hours=36),
            dict(hold_policy="DISABLED"), dict(channels=(), trial_channel=None),
            dict(dm_cooldown_seconds=None, user_per_10m=3, global_per_10m=6, global_per_day=24),
            dict(pilot_companion_name="North Hill Water Tower Bot")]
# Words a line may write in capitals: every word of a command or of a way to type one, what
# the link-test bot and chat take, and two names that are not commands.
REAL = ({word for line in command_table.COMMANDS | set(command_table.ALIASES) for word in line.split()}
        | {verb.upper() for verb in prompt.DM_VERBS} | {"CHAT", "ON", "OFF"} | {"AI", "WYWO"}
        # WYWO ADD and WYWO DEL take a channel name, so they are read apart from the table.
        | {word for line in ("WYWO ADD #austin", "WYWO DEL #austin") if channel_command(line) for word in line.split()[:2]})
CAPITALS = re.compile(r"(?<![\w!#@])[A-Z][A-Z]+(?![a-z])")


class Wording(unittest.TestCase):
    def lines(self, cfg):
        phrase = limit_phrase(cfg)
        cmd = Commands(connect(), cfg)
        self.addCleanup(cmd.db.close)
        command = [features.tour_intro(cfg, phrase), *features.tour_pages(cfg, phrase),
                   *features.tour_pages(cfg, phrase, True), features.help_menu(cfg, phrase),
                   features.help_menu(cfg, phrase, True), features.HELP_PING, features.HELP_LINK, features.HELP_MESH,
                   features.HELP_CHAT, features.HELP_CHAT_OFF,
                   *(cmd.wywo_help(page) for page in ("HELP WYWO", "HELP WYWO CHANNELS", "HELP WYWO MORE",
                                                      "HELP WYWO TRIAL"))]
        plain = [features.fact(fact.name, cfg) for fact in features.FACTS] + [features.overview(cfg, 150)]
        return [line for line in command if line], [line for line in plain if line]

    def test_every_line_fits_one_reply_and_names_only_real_commands(self):
        for changes in [variant | policy for variant in VARIANTS for policy in POLICIES]:
            cfg = config(**changes)
            command, plain = self.lines(cfg)
            for limit, lines in ((120, command), (150, plain)):
                for line in lines:
                    with self.subTest(line=line, **changes):
                        self.assertLessEqual(len(line.encode()), limit)
                        self.assertTrue(line.isascii() and line.isprintable())
                        self.assertEqual(set(CAPITALS.findall(line)) - REAL, set())

    def test_tour_is_at_most_four_numbered_messages_and_leaves_out_what_is_off(self):
        for changes in VARIANTS:
            cfg = config(**changes)
            pages, intro = features.tour_pages(cfg, limit_phrase(cfg)), features.tour_intro(cfg, limit_phrase(cfg))
            self.assertLessEqual(len(pages), features.TOUR_PAGES)
            self.assertEqual(features.TOUR_PAGES, tour.FOLLOW_UPS)
            self.assertEqual([page[:10] for page in pages],
                             [f"Tour {n}/{len(pages)}: " for n in range(1, len(pages) + 1)])
            # It says how many follow, that they take a while, and what stops them.
            self.assertIn("1 message shows" if len(pages) == 1 else f"{len(pages)} messages show", intro)
            self.assertIn("a few minutes", intro)
            self.assertIn("Any message stops it." if len(pages) == 1 else "Any message stops them.", intro)
            self.assertLessEqual(len(intro.encode()), 120)
            # After an ordinary answer to a new handset the first message greets, whatever is on.
            welcome = features.tour_pages(cfg, limit_phrase(cfg), True)
            self.assertTrue(welcome[0].startswith(f"Welcome! Tour 1/{len(pages)}: "), welcome[0])
            self.assertEqual(welcome[1:], pages[1:])
            text = " ".join(pages)
            on = features.services(cfg)
            for service, word in (("ping", "PING"), ("mesh", "MESH"), ("chat", "CHAT ON"), ("wywo", "REG")):
                self.assertEqual(word in text, on[service], (service, changes))
            self.assertEqual("LINK" in text, on["link"], changes)
            # What a person can always do: find the commands, and have their data deleted.
            self.assertIn("HELP lists", pages[-1])
            self.assertIn("LEAVE deletes all I keep about you", pages[-1])
        station = config()
        self.assertIn("30 replies per 10 min", features.tour_pages(station, limit_phrase(station))[-1])
        self.assertEqual(features.tour_intro(station, limit_phrase(station)),
                         f"Hi, I'm {station.pilot_companion_name}, a bot on this repeater. "
                         "Over a few minutes, 4 messages show what I can do. Any message stops them.")
        self.assertTrue(features.tour_pages(station, limit_phrase(station), True)[0].startswith("Welcome! Tour 1/4: "))
        self.assertEqual(features.tour_pages(station, limit_phrase(station), True)[1:],
                         features.tour_pages(station, limit_phrase(station))[1:])

    def test_tour_says_that_reg_starts_a_signup(self):
        # REG only asks, and YES signs up. No tour line says that REG signs anyone up.
        for changes in [variant | policy for variant in VARIANTS for policy in POLICIES]:
            cfg = config(**changes)
            phrase = limit_phrase(cfg)
            for page in (*features.tour_pages(cfg, phrase), *features.tour_pages(cfg, phrase, True)):
                with self.subTest(page=page, **changes):
                    self.assertNotIn("signs you up", page)
                    self.assertEqual("REG starts signup" in page, "REG" in page)
        station = config(retention_hours=72)
        self.assertEqual(features.tour_pages(station, limit_phrase(station))[1],
                         "Tour 2/4: Away from your radio? I hold channel replies that @mention you, up to 3 days. "
                         "REG starts signup, ? reads them.")

    def test_a_visitors_tour_names_help_and_leave_and_says_how_long_it_takes(self):
        for wywo, ai, name in itertools.product((True, False), (True, False), ("Demo-Relay", "R" * 20, "R" * 32)):
            with self.subTest(wywo=wywo, ai=ai, name=name):
                cfg = config(visitors="open", visitor_review="test fixture", visitor_wywo=wywo, ai=ai,
                             pilot_companion_name=name,
                             visitor_limits={"per_10m": 12, "all_per_10m": 20, "per_day": 20})
                pages, intro = features.visitor_pages(cfg), features.visitor_intro(cfg)
                self.assertEqual(len(pages), features.VISITOR_PAGES)
                # What a person can always do: find the commands, and have what is kept deleted.
                self.assertIn("HELP lists", pages[-1])
                self.assertIn("LEAVE deletes what I keep", pages[-1])
                self.assertNotIn("your data", pages[-1])
                self.assertIn("12 replies per 10 min", pages[-1])
                # How many follow, that they take a while, what to do when none comes, what stops them.
                self.assertTrue(intro.endswith(
                    "2 tips follow over a few minutes. If not, send HELP. Any message stops them."), intro)
                self.assertTrue(intro.startswith(f"Hi, I'm {name}"), intro)
                self.assertEqual("a bot" in intro, len(name) <= 27)
                self.assertLessEqual(len(intro.encode()), 120)
                # The one line that answers TOUR when no tour is due always says where the rest is.
                overview = features.visitor_overview(cfg)
                self.assertTrue(overview.endswith("Send HELP for more."), overview)
                self.assertLessEqual(len(overview.encode()), 120)
                for word, enabled in (("PING", True), ("PATH", True), ("MESH", True), ("REG", wywo), ("CHAT ON", ai)):
                    self.assertEqual(word in overview, enabled, (word, overview))
        station = config(visitors="open", visitor_review="test fixture", visitor_wywo=True,
                         visitor_limits={"per_10m": 12, "all_per_10m": 20, "per_day": 20})
        self.assertEqual(features.visitor_pages(station)[1],
                         "2/2: MESH shows mesh traffic. REG starts WYWO signup. HELP lists more. "
                         "LEAVE deletes what I keep. 12 replies per 10 min.")
        self.assertEqual(features.visitor_intro(station),
                         "Hi, I'm Demo-Relay, a bot on this repeater. 2 tips follow over a few minutes. "
                         "If not, send HELP. Any message stops them.")
        self.assertEqual(features.visitor_overview(station),
                         "Try PING (signal), PATH (route), MESH (traffic), REG (saved mentions), CHAT ON (AI chat). "
                         "Send HELP for more.")
        # Where there is room, as with MESH off, the page still says how held mentions are read.
        quiet = config(visitors="open", visitor_review="test fixture", visitor_wywo=True, meshdiag=False,
                       visitor_limits={"per_10m": 12, "all_per_10m": 20, "per_day": 20})
        self.assertEqual(features.visitor_pages(quiet)[1],
                         "2/2: REG starts WYWO signup. ? reads mentions. HELP lists more. LEAVE deletes what I keep. "
                         "12 replies per 10 min.")

    def test_guest_chat_help_fits_with_or_without_wywo(self):
        for stage, wywo, ai in itertools.product(("named", "open"), (True, False), (True, False)):
            with self.subTest(stage=stage, wywo=wywo, ai=ai):
                cfg = config(visitors=stage, visitor_keys=(OTHER,) if stage == "named" else (),
                             visitor_review="test fixture" if stage == "open" else "",
                             visitor_wywo=wywo, ai=ai, pilot_companion_name="R" * 32,
                             visitor_limits={"per_10m": 12, "all_per_10m": 20, "per_day": 20})
                pages = features.visitor_pages(cfg, welcome=True)
                self.assertEqual(len(pages), 2)
                self.assertIn("12 replies per 10 min", pages[-1])
                self.assertEqual("REG" in pages[-1], wywo)
                for line in (features.visitor_help(cfg), features.visitor_overview(cfg), pages[0],
                             features.visitor_pointer(cfg), features.visitor_alive(cfg)):
                    self.assertLessEqual(len(line.encode()), 120)
                    self.assertEqual("CHAT ON" in line, ai)
                if ai:
                    kind, text = features.visitor_describe("How do I turn on chat?", cfg)
                    self.assertEqual(kind, "fact")
                    self.assertIn("CHAT ON", text)
                    self.assertIn("CHAT OFF", text)
                    self.assertNotIn("approval", text)

    def test_help_ping_is_the_link_test_bots_own_help_line(self):
        self.assertEqual(features.HELP_PING, prompt.DM_HELP)

    def test_a_question_about_the_station_gets_the_matching_fact_and_any_other_gets_nothing(self):
        cfg = config(retention_hours=72)
        wanted = {
            "how do i sign up for held replies": "REG", "how do i read my held messages": "Send ?",
            "how do i stop it saving my mentions": "PAUSE", "can i delete what you keep about me": "LEAVE",
            "what do you keep about me": "LEAVE", "how do i clear my held replies": "CLEAR",
            "which channels do you watch for me": "WYWO CHANNELS", "how long are held replies kept": "3 days",
            "what does !nohold do": "!nohold", "can i try wywo out": "HELP WYWO TRIAL",
            "what is the multi command": "MULTI", "what does health show": "HEALTH", "what does path do": "PATH",
            "what is link advice": "LINK ADVICE", "how do i see my link history": "LINK HIST",
            "how do i check my link history": "LINK HIST", "how do i turn chat off": "CHAT OFF",
            "tell me about the mesh command": "MESH", "what is while you were out": "While You Were Out",
            "how do i test my signal": "PING", "what is the link command": "LINK PATH",
            "is there a list of commands": "TOUR",
            "what can you do": "I can test your signal (PING)", "what features does this station have": "(WYWO)",
        }
        for question, part in wanted.items():
            services, text = features.describe(question, cfg)
            self.assertTrue(services, question)
            self.assertIn(part, text, question)
        for question in ("what is the capital of texas", "tell me a joke", "how are you", "should i leave my radio on",
                         "is the sky clear", "how long is a lora packet", "lets chat about antennas",
                         "how do i join the mesh", "what is link budget", "hello", "thanks",
                         # Ordinary talk that shares a word with a command. Someone chatting with the
                         # model says these, and a line about the station would cut across the chat.
                         "traffic was terrible on i35", "i watched a movie last night", "do you watch football",
                         "what do you think about cats", "what do you mean", "what does it mean",
                         "what do you know about cats", "what can you tell me about mars", "i need to update my resume",
                         "lets pause for a second", "how long do they live", "how long should i keep it in the oven",
                         "is coffee good for your health", "how busy are you", "i took a tour of the capitol",
                         "forget all that", "i will leave in an hour", "clear skies tonight"):
            self.assertEqual(features.describe(question, cfg), ((), ""), question)
        # The same words, asked about the station.
        for question, part in (("what do you know about me", "LEAVE"), ("how do i pause wywo", "PAUSE"),
                               ("what is pause", "PAUSE"), ("are you watching #austin for me", "WYWO CHANNELS"),
                               ("how long do you keep them", "3 days"), ("what does health show", "HEALTH"),
                               ("how busy is the mesh", "MESH"), ("is there a tour", "TOUR"),
                               ("what do you do", "I can test your signal"), ("what do you know", "I can test your signal")):
            self.assertIn(part, features.describe(question, cfg)[1], question)

    def test_where_the_table_has_an_answer_a_fact_replaces_it_only_when_it_answers_better(self):
        cfg = config(retention_hours=72)

        def line(question, topic):
            return features.describe(question, cfg, topic=topic)[1]

        # The table's help line covers the link tests only.
        self.assertIn("Send LINK and I report", line("what is the link command", "help"))
        self.assertIn("Send HELP for the list of commands, or TOUR", line("list all commands", "help"))
        for question in ("what can you do", "what commands are there", "help me understand this bot"):
            self.assertTrue(line(question, "help").startswith("I can test your signal (PING)"), question)
        # A question about the station's state is the table's. One about its features is not.
        self.assertTrue(line("what features does this station have", "station").startswith("I can test your signal"))
        for question in ("is the station ok", "how noisy is it there", "what is your battery"):
            self.assertEqual(features.describe(question, cfg, topic="station"), ((), ""), question)
        # About held replies: the particular how-to where there is one, and the general line otherwise.
        for question, part in (("how do i sign up", "Send REG"), ("how do i register", "Send REG"),
                               ("how do i clear my held replies", "Send CLEAR"), ("how do i pause wywo", "Send PAUSE"),
                               ("what is wywo", "While You Were Out"), ("how does wywo work", "While You Were Out")):
            self.assertIn(part, line(question, "about"), question)
        self.assertEqual(features.describe("how do i join", cfg, topic="about"), ((), ""))
        # "Anything for me?" is told how many are held. Only a how-to about one particular thing is not.
        for question, part in (("can i try wywo out", "HELP WYWO TRIAL"), ("how do i delete my held messages", "Send CLEAR"),
                               ("how long are my messages kept", "3 days")):
            self.assertIn(part, line(question, "messages"), question)
        for question in ("any messages for me", "what did i miss on my channels", "can i see my messages",
                         "did anyone leave me a message", "anything waiting on my channels", "how do i read my held messages"):
            self.assertEqual(features.describe(question, cfg, topic="messages"), ((), ""), question)
        # What one link-test command does.
        for question, part in (("what does multi do", "Send MULTI"), ("what is health", "Send HEALTH"),
                               ("what is ping", "Send PING"), ("what does path do", "Send PATH")):
            self.assertIn(part, line(question, "verb"), question)
        self.assertEqual(features.describe("what is trace", cfg, topic="verb"), ((), ""))
        # A reading is always the table's.
        for topic in ("signal", "route", "advice", "history", "mesh"):
            self.assertEqual(features.describe("how do i test my signal and what can you do", cfg, topic=topic), ((), ""))
        # A service that is off is not described here either.
        self.assertEqual(features.describe("how do i sign up", config(wywo=False), topic="about"), ((), ""))
        self.assertNotIn("WYWO", features.describe("what can you do", config(wywo=False), topic="help")[1])

    def test_joining_the_mesh_itself_is_not_read_as_signing_up_or_as_a_traffic_question(self):
        for question in ("how do i join the mesh", "how can i join austin mesh", "how do i join a channel",
                         "is joining the network hard"):
            self.assertIsNone(prompt.topic(question), question)
            self.assertFalse(prompt.steering(question), question)       # the chat model may still be asked
        self.assertEqual((prompt.topic("how do i join"), prompt.about_messages("how do i join")), ("messages", True))
        self.assertEqual(prompt.topic("how do i sign up"), "messages")
        self.assertEqual(prompt.topic("is the mesh busy"), "mesh")
        self.assertEqual(prompt.topic("cant reach the mesh tonight"), "mesh")

    def test_a_follow_up_is_read_against_the_service_just_described(self):
        cfg = config()
        self.assertEqual(features.describe("how do i turn it on", cfg), ((), ""))
        self.assertIn("REG", features.describe("how do i turn it on", cfg, ("wywo",))[1])
        self.assertIn("PAUSE", features.describe("how do i turn it off", cfg, ("wywo",))[1])
        self.assertIn("CHAT OFF", features.describe("how do i turn it off", cfg, ("chat",))[1])
        self.assertIn("LINK PATH", features.describe("tell me more", cfg, ("link",))[1])
        self.assertEqual(features.describe("how are you", cfg, ("wywo",)), ((), ""))

    def test_a_switched_off_service_is_not_described_and_the_hold_rule_follows_the_policy(self):
        self.assertEqual(features.describe("how do i sign up for held replies", config(wywo=False)), ((), ""))
        self.assertEqual(features.describe("what is the multi command", config(linktest_live=None)), ((), ""))
        self.assertEqual(features.describe("how do i turn chat off", config(ai=False)), ((), ""))
        self.assertNotIn("CHAT", features.describe("what can you do", config(ai=False))[1])
        # Deleting one's data is always described.
        self.assertIn("LEAVE", features.describe("can i delete what you keep about me", config(wywo=False))[1])
        explicit = config(hold_policy="EXPLICIT_HOLD", retention_hours=36)
        self.assertIn("only when its writer adds !hold", features.describe("what does !hold do", explicit)[1])
        self.assertIn("with !hold, up to 36 hours", features.describe("what is wywo", explicit)[1])
        self.assertIn("unless its writer adds !nohold", features.describe("what does !nohold do", config())[1])


    def test_no_tour_is_offered_where_the_reply_limits_cannot_carry_one(self):
        # The tightest limits that still carry four messages after a first reply.
        edge = dict(dm_cooldown_seconds=35, user_per_10m=6, global_per_10m=6, global_per_day=50)
        self.assertEqual(len(features.tour_pages(config(**edge))), 4)
        self.assertIn("Or send TOUR.", features.help_menu(config(**edge), limit_phrase(config(**edge)), True))
        for tighter in (dict(user_per_10m=5), dict(global_per_10m=5), dict(dm_cooldown_seconds=36),
                        dict(global_per_day=49),
                        dict(dm_cooldown_seconds=None, cooldown_seconds=60, user_per_10m=3, global_per_10m=6,
                             global_per_day=24)):
            cfg = config(**(edge | tighter))
            phrase = limit_phrase(cfg)
            with self.subTest(**tighter):
                self.assertEqual((features.tour_pages(cfg, phrase), features.tour_pages(cfg, phrase, True),
                                  features.tour_intro(cfg, phrase)), ([], [], None))
                lines = [features.help_menu(cfg, phrase), features.help_menu(cfg, phrase, True),
                         features.overview(cfg, 150), features.fact("help", cfg)]
                for line in lines:
                    self.assertTrue(line)
                    self.assertNotIn("TOUR", line)
                # The limit is the reason, and HELP states it.
                self.assertIn(phrase, lines[0])
        # A shorter tour needs less: two messages fit four replies in ten minutes, 70 s apart.
        short = dict(user_per_10m=4, global_per_10m=4, dm_cooldown_seconds=70, global_per_day=30)
        self.assertTrue(features.tour_room(config(**short), 2))
        for tighter in (dict(user_per_10m=3), dict(global_per_10m=3), dict(dm_cooldown_seconds=71),
                        dict(global_per_day=29)):
            self.assertFalse(features.tour_room(config(**(short | tighter)), 2), tighter)
        self.assertFalse(features.tour_room(config(**short), 3))


class SameOnBothSides(unittest.TestCase):
    """The worker and the station plugin hold these separately. They must not drift apart."""

    def test_follow_up_grants_and_the_commands_that_may_carry_a_welcome(self):
        self.assertEqual((tour.FOLLOW_UPS, tour.FOLLOW_UP_SECONDS),
                         (pilot_requests.FOLLOW_UPS, pilot_requests.FOLLOW_UP_SECONDS))
        self.assertLess(tour.TOUR_SECONDS, tour.FOLLOW_UP_SECONDS)
        for origin in ("ab" * 32, "0" * 64):
            for n in range(1, tour.FOLLOW_UPS + 1):
                self.assertEqual(tour.follow_up_id(origin, n), pilot_requests.follow_up_id(origin, n))
        ids = {tour.follow_up_id("ab" * 32, n) for n in range(1, 5)} | {tour.follow_up_id("cd" * 32, 1)}
        self.assertEqual(len(ids), 5)
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{64}", value) for value in ids))
        self.assertEqual(pilot_events.COMMANDS, command_table.COMMANDS)
        self.assertEqual(pilot_events.ALIASES, command_table.ALIASES)
        self.assertEqual(pilot_events.WELCOME_AFTER, command_table.WELCOME_AFTER)

    def test_the_floods_of_a_reply_have_the_same_names_limits_and_waits(self):
        for origin in ("ab" * 32, "0" * 64, f"{41:064x}"):
            self.assertEqual(flood_fallback_id(origin), pilot_requests.flood_fallback_id(origin))
            self.assertEqual(flood_retry_id(origin), pilot_requests.flood_retry_id(origin))
            # The directed reply, the flood, the second flood and each tour message are requests of
            # their own: the station gives every one its single opportunity.
            ids = [origin, flood_fallback_id(origin), flood_retry_id(origin),
                   *(tour.follow_up_id(origin, n) for n in range(1, tour.FOLLOW_UPS + 1))]
            self.assertEqual(len(set(ids)), len(ids))
            self.assertTrue(all(re.fullmatch(r"[0-9a-f]{64}", value) for value in ids))
            # The second flood is named after the message, as the first is, and not after the first flood.
            self.assertNotEqual(flood_retry_id(origin), flood_fallback_id(flood_fallback_id(origin)))
        self.assertNotEqual(flood_retry_id("ab" * 32), flood_retry_id("cd" * 32))
        # The worker counts the floods so that it asks for none the station would refuse.
        self.assertEqual((FLOOD_WINDOW, FLOODS_ALL), (pilot_requests.FLOOD_WINDOW, pilot_requests.FLOODS_ALL))
        # Both wait as long for a receipt, and both give a reply up after the same time.
        self.assertEqual((ACK_WINDOW, ACK_WINDOW_MAX), (pilot_requests.ACK_FLOOR, pilot_requests.ACK_CEILING))
        for timeout_ms in (1, 9_999, 10_000, 14_481, 45_000, 120_000, 120_001, 500_000):
            self.assertEqual(pilot_requests.ack_seconds(timeout_ms), ack_wait({"timeout_ms": timeout_ms}), timeout_ms)
        self.assertEqual(DEFER_SECONDS, pilot_requests.WORKER_HOLD)
        self.assertLess(pilot_requests.WORKER_HOLD, pilot_requests.GRANT_SECONDS)

    def test_the_station_lets_the_second_flood_go_when_the_workers_wait_for_the_first_is_over(self):
        origin, clock = "ab" * 32, [0.0]
        flood, again = pilot_requests.flood_fallback_id(origin), pilot_requests.flood_retry_id(origin)
        patcher = patch("deploy.live.pilot_requests.time.monotonic", side_effect=lambda: clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        # The message came by flood through seven relays, to a station that holds no route to its
        # radio: only a reply flooded first to a radio that far away is flooded once more.
        seen = dict(route="relayed", hops=7, snr_db=9.5, rssi_dbm=-88,
                    path_hashes=[bytes([0x30 + n]).hex() for n in range(7)])
        # The receipt wait the station quoted for the flood, in milliseconds. The last one ends
        # later than the worker holds a reply, and the last but one exactly then.
        for timeout_ms in (1, 5_000, 10_000, 12_500, 27_600, 45_000, 69_000, 70_000):
            with self.subTest(timeout_ms=timeout_ms):
                grants = pilot_requests.RequestGrants()
                clock[0] = arrived = 5000.0
                self.assertTrue(grants.offer(origin, seen, saved=(-1, b"")))
                grants.offer_flood_fallback(origin, mirror=True)        # the reply is flooded in its place
                clock[0] = handed = arrived + pilot_requests.ROUTE_GRACE
                far = grants.far(flood, -1, b"")
                self.assertTrue(far)
                self.assertTrue(grants.claim(flood))
                grants.flood_handed(flood, 7001, b"what was sent", far)
                grants.offer_flood_retry(flood, timeout_ms=timeout_ms)
                # How long the worker waits for the flood's receipt before it asks for the second flood.
                wait = ack_wait({"timeout_ms": timeout_ms})
                kept = handed + wait <= arrived + DEFER_SECONDS
                self.assertEqual(kept, timeout_ms != 70_000)
                clock[0] = handed + wait - 0.01
                self.assertIsNone(grants.available(again))
                clock[0] = handed + wait
                self.assertEqual(grants.available(again) is not None, kept)
                clock[0] = arrived + DEFER_SECONDS
                self.assertEqual(grants.available(again) is not None, kept)

    def test_a_welcome_never_follows_a_command_that_stores_deletes_or_consents(self):
        allowed = command_table.WELCOME_AFTER
        self.assertTrue(allowed <= command_table.COMMANDS)
        self.assertNotIn("TOUR", allowed)   # TOUR has its follow-ups whether or not a welcome is owed
        for command in command_table.COMMANDS - allowed - {"TOUR"}:
            self.assertFalse(command.startswith("HELP"), command)
        for command in ("?", "M", "REG", "YES", "PAUSE", "RESUME", "CLEAR", "LEAVE", "LINK ON", "LINK OFF",
                        "WYWO TEST", "WYWO TEST #TESTING", "WYWO CHANNELS"):
            self.assertNotIn(command, allowed)


class Sequence(unittest.TestCase):
    def setUp(self):
        self.now, self.sequence = 1_800_000_000, 0
        self.clock = lambda: self.now
        self.db = connect()
        self.addCleanup(self.db.close)
        self.cfg = config()
        self.cmd = Commands(self.db, self.cfg, self.clock)
        self.gov = Governor(self.db, self.cfg, self.cmd, self.clock)
        self.cmd.on_leave = self.gov.forget
        # A station that sends a reply as a directed packet, and floods it when it is asked to.
        self.transport = FloodingTransport(self.clock)
        self.live = LiveHelp(self.gov, self.transport, CONSOLE, mesh_summary=lambda: "Local RX 6/min.")
        self.live.arm()
        self.follow = self.live.follow

    def dm(self, text, **changes):
        self.sequence += 1
        return dict(type="dm", public_key=HANDSET, recipient_key=CONSOLE, verified=True,
                    request_id=f"{self.sequence:064x}", text=text, received_at=self.now) | changes

    def sent(self):
        return [handoff[1] for handoff in self.transport.handoffs]

    def acknowledge(self):
        self.assertTrue(self.live.acknowledge(self.transport.handoffs[-1][2]))

    def start(self, text="TOUR", granted=4):
        event = self.dm(text, follow_ups=granted)
        self.assertEqual(self.live.handle(event), "IN_FLIGHT")
        return event, self.live.follow_up(event)

    def run_out(self, steps=400, acknowledge=True):
        """Let time pass a second at a time, acknowledging each message as it goes out."""
        for _ in range(steps):
            before = len(self.transport.handoffs)
            self.follow.step()
            if acknowledge and len(self.transport.handoffs) > before:
                self.acknowledge()
            self.now += 1
            if self.follow.run is None:
                return

    def test_tour_is_the_introduction_and_four_messages_each_sent_after_the_one_before_was_acknowledged(self):
        self.gov.mark_welcomed()
        event, started = self.start()
        self.assertTrue(started)
        self.assertEqual(self.sent(), [self.cmd.tour_intro()])
        # Nothing follows a reply that is not acknowledged yet.
        for _ in range(5):
            self.now += 1
            self.assertIsNone(self.follow.step())
        self.assertEqual(len(self.transport.handoffs), 1)
        self.acknowledge()
        self.assertIsNone(self.follow.step())          # acknowledged: the gap starts now
        self.now += tour.GAP_SECONDS - 1
        self.assertIsNone(self.follow.step())
        self.now += 1
        self.assertEqual(self.follow.step(), "IN_FLIGHT")
        self.assertEqual(self.transport.last_request, tour.follow_up_id(event["request_id"], 1))
        self.assertEqual(self.follow.status()["sent"], 1)
        self.acknowledge()
        self.run_out()
        pages = self.cmd.tour_pages()
        self.assertEqual(self.sent(), [self.cmd.tour_intro(), *pages])
        self.assertEqual(len(self.transport.handoffs), 1 + tour.FOLLOW_UPS)
        self.assertEqual(self.follow.status() | {"welcome_owed": None},
                         dict(active=False, sent=None, of=None, welcome_owed=None, last_end="completed",
                              started=1, completed=1, stopped=0, messages=4))
        # Each went through the ledger as its own request, and each is charged like any reply.
        requests = {row[0] for row in self.db.execute("SELECT request FROM delivery_transactions")}
        self.assertEqual(requests, {request_digest(HANDSET, event["request_id"])} | {
            request_digest(HANDSET, tour.follow_up_id(event["request_id"], n)) for n in (1, 2, 3, 4)})
        self.assertEqual(self.db.execute("SELECT count(*) FROM delivery_transactions WHERE state='ACKNOWLEDGED'")
                         .fetchone()[0], 5)
        # Nothing more is sent however long it is left.
        self.run_out(60)
        self.assertEqual(len(self.transport.handoffs), 5)

    def test_a_reply_that_is_not_acknowledged_ends_the_tour(self):
        self.gov.mark_welcomed()
        event, _ = self.start()
        self.now += ACK_WINDOW + 1
        self.gov.prune()
        # The introduction is a reply like any other: it is kept to go out once more, as a
        # flood. The tour waits for that one too.
        self.assertIsNone(self.follow.step())
        self.assertTrue(self.follow.status()["active"])
        self.assertEqual(self.gov.resume()[1], "IN_FLIGHT")
        self.assertEqual(self.transport.asked[-1], ("send", flood_fallback_id(event["request_id"]), True))
        self.assertIsNone(self.follow.step())
        self.assertTrue(self.follow.status()["active"])
        # Neither is acknowledged, and the tour ends.
        self.now += ACK_WINDOW + 1
        self.gov.prune()
        self.assertIsNone(self.follow.step())
        self.assertEqual((self.follow.run, self.follow.last_end), (None, "not acknowledged"))
        self.run_out(60)
        self.assertEqual(len(self.transport.handoffs), 2)
        # A tour message goes out once. When it is the one that is lost, the tour ends with its time.
        self.now += 700
        self.start()
        self.acknowledge()
        self.now += tour.GAP_SECONDS
        self.follow.step()                           # starts the gap
        self.now += tour.GAP_SECONDS
        self.assertEqual(self.follow.step(), "IN_FLIGHT")
        self.now += ACK_WINDOW + 1
        self.gov.prune()
        self.assertIsNone(self.gov.resume())         # nothing is kept to follow a tour message
        self.run_out(60, acknowledge=False)
        self.assertEqual(self.follow.last_end, "not acknowledged")
        self.assertEqual(len(self.transport.handoffs), 4)
        self.assertEqual(sum(sent for operation, _, sent in self.transport.asked if operation == "send"), 1)

    def test_a_reply_stands_as_acknowledged_when_either_of_its_transmissions_got_its_receipt(self):
        origin = "ab" * 32
        names = self.gov.reply_requests(HANDSET, origin)
        self.assertEqual(names, [request_digest(HANDSET, ident)
                                 for ident in (origin, flood_fallback_id(origin), flood_retry_id(origin))])

        def stands(*states):
            with self.db:
                self.db.execute("DELETE FROM delivery_transactions")
                for n, state in enumerate(states):
                    if state:
                        self.db.execute("INSERT INTO delivery_transactions VALUES(?,?,?,?,?,NULL,NULL,400)",
                                        (f"token {n}", names[n], HANDSET, self.now, state))
            return self.gov.reply_state(HANDSET, origin)

        lost = "UNKNOWN_DELIVERY"
        for states, expected in (
                ((), None), (("IN_FLIGHT",), "IN_FLIGHT"), (("ACKNOWLEDGED",), "ACKNOWLEDGED"), ((lost,), lost),
                # the directed reply, then its flood
                ((lost, "IN_FLIGHT"), "IN_FLIGHT"), ((lost, "ACKNOWLEDGED"), "ACKNOWLEDGED"), ((lost, lost), lost),
                (("ACKNOWLEDGED", lost), "ACKNOWLEDGED"),
                # the flood that took the directed reply's place, then one flood more
                ((None, "IN_FLIGHT"), "IN_FLIGHT"), ((None, lost, "IN_FLIGHT"), "IN_FLIGHT"),
                ((None, lost, "ACKNOWLEDGED"), "ACKNOWLEDGED"), ((None, "ACKNOWLEDGED", lost), "ACKNOWLEDGED"),
                ((None, lost, lost), lost)):
            with self.subTest(states=states):
                self.assertEqual(stands(*states), expected)
        # While the second transmission is kept to be sent, the reply is still on its way.
        self.assertEqual(stands(lost), lost)
        for slot in ("standby", "deferred"):
            for name in names[1:]:
                with self.subTest(slot=slot, name=names.index(name)):
                    setattr(self.gov, slot, {"request": name})
                    self.assertEqual(self.gov.reply_state(HANDSET, origin), "IN_FLIGHT")
                    setattr(self.gov, slot, None)
        # Another reply that is kept says nothing about this one, nor does another message's row.
        self.gov.standby = {"request": request_digest(HANDSET, "cd" * 32)}
        self.assertEqual(self.gov.reply_state(HANDSET, origin), lost)
        self.gov.standby = None
        self.assertIsNone(self.gov.reply_state(HANDSET, "cd" * 32))
        self.assertIsNone(self.gov.reply_state(OTHER, origin))

    def test_a_message_the_radio_cannot_take_yet_waits_its_turn_and_never_takes_the_held_reply_slot(self):
        self.gov.mark_welcomed()
        self.start()
        self.acknowledge()
        self.follow.step()
        self.now += tour.GAP_SECONDS
        for refusal in (AIRTIME, BUSY, STRAINED):
            self.transport.overrides = {"learned_directed": False, "refusal": refusal}
            self.assertEqual(self.follow.step(), tour.WAIT)
            self.assertIsNone(self.gov.deferred)
            self.assertIsNone(self.follow.step())      # asked again only after a pause
            self.now += tour.RETRY_SECONDS
        self.assertEqual(len(self.transport.handoffs), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM delivery_transactions").fetchone()[0], 1)
        self.assertEqual(dict(self.db.execute("SELECT reason,n FROM suppression_counts")), {})
        self.assertEqual(self.gov.retries, {"deferred": 0, "sent_after_wait": 0, "gave_up": 0})
        self.transport.overrides = {}
        self.assertEqual(self.follow.step(), "IN_FLIGHT")
        self.assertEqual(len(self.transport.handoffs), 2)

    def test_a_reply_a_person_is_waiting_for_goes_first(self):
        self.gov.mark_welcomed()
        self.start()
        self.acknowledge()
        self.follow.step()
        self.now += tour.GAP_SECONDS
        self.gov.deferred = {"due": self.now + 5}       # a held reply to someone's own request
        quoted = len(self.transport.quoted)
        self.assertEqual(self.follow.step(), tour.WAIT)
        self.assertEqual(len(self.transport.quoted), quoted)   # the radio was not even asked
        self.gov.deferred = None
        self.now += tour.RETRY_SECONDS
        self.assertEqual(self.follow.step(), "IN_FLIGHT")

    def test_any_other_refusal_the_stop_switch_and_time_end_the_tour(self):
        self.gov.mark_welcomed()
        self.start()
        self.acknowledge()
        self.follow.step()
        self.now += tour.GAP_SECONDS
        self.transport.overrides = {"resources_ok": False}
        decision = self.follow.step()
        self.assertNotIn(decision, ("IN_FLIGHT", tour.WAIT, None))
        self.assertEqual((self.follow.run, self.follow.last_end), (None, decision))
        self.transport.overrides = {}
        self.run_out(60)
        self.assertEqual(len(self.transport.handoffs), 1)
        # Stopped and armed again: the tour that was under way does not come back.
        self.now += 700
        self.start()
        self.acknowledge()
        self.gov.kill()
        self.live.arm()
        self.now += tour.GAP_SECONDS
        self.assertIsNone(self.follow.step())
        self.assertEqual(self.follow.last_end, "kill switch")
        # Out of time: the station's follow-up opportunities are about to end.
        self.now += 700
        self.start()
        self.acknowledge()
        self.follow.step()
        self.now += tour.TOUR_SECONDS + 1
        self.assertIsNone(self.follow.step())
        self.assertEqual(self.follow.last_end, "out of time")
        self.assertEqual(len(self.transport.handoffs), 3)
        # A disconnect ends it too: the opportunities belonged to that connection.
        self.now += 700
        self.start()
        self.live.disconnected()
        self.assertEqual((self.follow.run, self.follow.last_end), (None, "disconnected"))

    def test_only_what_the_station_granted_is_used(self):
        self.gov.mark_welcomed()
        event = self.dm("TOUR")
        self.assertEqual(self.live.handle(event), "IN_FLIGHT")
        self.assertFalse(self.live.follow_up(event))                 # no grant, no follow-ups
        for bad in (0, 5, -1, True, "4", 2.0, None):
            self.assertFalse(self.follow.begin(self.dm("TOUR", follow_ups=bad), self.cmd.tour_pages()), bad)
        self.assertFalse(self.follow.begin(self.dm("TOUR", follow_ups=4, public_key=OTHER), self.cmd.tour_pages()))
        self.assertIsNone(self.follow.run)
        self.now += 700
        event, started = self.start(granted=2)
        self.assertTrue(started)
        self.acknowledge()
        self.run_out()
        self.assertEqual(self.sent()[1:], [self.cmd.tour_intro(), *self.cmd.tour_pages()[:2]])
        # The governor refuses a follow-up outside the four the station can grant, and any
        # that is not for the commissioned handset. Nothing is quoted for them.
        quoted = len(self.transport.quoted)
        origin = event["request_id"]
        for key, number in ((HANDSET, 0), (HANDSET, 5), (HANDSET, True), (OTHER, 1)):
            self.assertEqual(self.gov.send_follow_up(key, origin, number, "x", CONSOLE, self.transport), "ignored")
        self.assertEqual(self.gov.send_follow_up(HANDSET, "nonsense", 1, "x", CONSOLE, self.transport), "ignored")
        self.assertEqual(self.gov.send_follow_up(HANDSET, origin, 3, "x" * 121, CONSOLE, self.transport),
                         "payload limit")
        self.assertEqual(len(self.transport.quoted), quoted)
        # One that was sent is not sent twice.
        self.now += 700
        self.assertEqual(self.gov.send_follow_up(HANDSET, origin, 1, "again", CONSOLE, self.transport),
                         "duplicate request")

    def limits(self, **values):
        for name, value in values.items():
            setattr(self.cfg, name, value)

    def test_where_the_limits_cannot_carry_a_tour_the_help_line_is_the_whole_answer(self):
        # One reply a minute and three in ten minutes, as the project ships.
        self.limits(dm_cooldown_seconds=None, cooldown_seconds=60, user_per_10m=3, global_per_10m=6, global_per_day=24)
        # No welcome is owed where there is no tour to give, so none is asked of the station.
        self.assertFalse(self.gov.welcome_owed())
        event, started = self.start()
        self.assertFalse(started)
        self.assertEqual(self.sent(), [self.cmd.help_text()])
        self.assertNotIn("TOUR", self.sent()[0])
        self.acknowledge()
        self.run_out(120)
        self.assertEqual(len(self.transport.handoffs), 1)
        self.assertEqual(self.follow.status()["started"], 0)

    def test_a_tour_at_the_edge_of_the_reply_limits_keeps_to_them_and_leaves_one_reply(self):
        self.limits(dm_cooldown_seconds=35, user_per_10m=6, global_per_10m=6, global_per_day=50)
        self.gov.mark_welcomed()
        self.start()
        self.acknowledge()
        times = [self.now]
        for _ in range(400):
            before = len(self.transport.handoffs)
            self.follow.step()
            if len(self.transport.handoffs) > before:
                times.append(self.now)
                self.acknowledge()
            self.now += 1
            if self.follow.run is None:
                break
        self.assertEqual(self.sent(), [self.cmd.tour_intro(), *self.cmd.tour_pages()])
        self.assertEqual(self.follow.last_end, "completed")
        # The operator's spacing holds between the tour's messages too.
        self.assertTrue(all(later - earlier >= 35 for earlier, later in zip(times, times[1:])), times)
        self.assertLessEqual(times[-1] - times[0], tour.TOUR_SECONDS)
        # One reply is left for what the person sends next, and then the limit holds.
        self.now += 35
        self.assertEqual(self.live.handle(self.dm("HELP")), "IN_FLIGHT")
        self.acknowledge()
        self.now += 35
        self.assertNotEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        self.assertEqual(len(self.transport.handoffs), 6)

    def test_a_tour_stops_when_the_persons_replies_for_the_ten_minutes_are_used_up(self):
        self.limits(user_per_10m=6, global_per_10m=6)
        self.gov.mark_welcomed()
        for text in ("HELP", "MESH"):
            self.assertEqual(self.live.handle(self.dm(text)), "IN_FLIGHT")
            self.acknowledge()
            self.now += 5
        self.start()
        self.acknowledge()
        self.run_out()
        # Two earlier answers, the introduction and three of the four messages make six.
        self.assertEqual(self.sent()[2:], [self.cmd.tour_intro(), *self.cmd.tour_pages()[:3]])
        self.assertIsNone(self.follow.run)
        self.assertNotIn(self.follow.last_end, ("completed", None))
        self.run_out(60)
        self.assertEqual(len(self.transport.handoffs), 6)

    def test_welcome_is_given_once_after_an_ordinary_answer_and_again_only_after_leave(self):
        self.assertTrue(self.gov.welcome_owed())
        self.assertTrue(self.follow.status()["welcome_owed"])
        event, started = self.start("HELP")
        self.assertTrue(started)
        self.assertEqual(self.sent(), [self.cmd.help_text()])
        # Handing over the answer is not yet the welcome. The first tour message is.
        self.assertTrue(self.gov.welcome_owed())
        self.acknowledge()
        self.run_out()
        pages = self.cmd.tour_pages(welcome=True)
        self.assertTrue(pages[0].startswith("Welcome! Tour 1/4: "))
        self.assertEqual(self.sent(), [self.cmd.help_text(), *pages])
        self.assertFalse(self.gov.welcome_owed())
        # What is stored is one digest. No key, no name, no text.
        stored = self.db.execute("SELECT value FROM settings WHERE key='welcomed'").fetchone()[0]
        self.assertRegex(stored, r"^[0-9a-f]{64}$")
        self.assertNotIn(HANDSET, stored)
        # Welcomed: an ordinary command is answered once, even if the station marked it.
        self.now += 700
        event, started = self.start("MESH")
        self.assertFalse(started)
        self.run_out(60)
        self.assertEqual(len(self.transport.handoffs), 6)
        # TOUR still gives the tour.
        self.now += 700
        self.assertTrue(self.start()[1])
        self.acknowledge()
        self.run_out()
        self.assertEqual(len(self.transport.handoffs), 11)
        # LEAVE removes the record with everything else, so the next message is a first one.
        self.now += 700
        self.assertEqual(self.live.handle(self.dm("LEAVE")), "IN_FLIGHT")
        self.assertIsNone(self.db.execute("SELECT 1 FROM settings WHERE key='welcomed'").fetchone())
        self.assertTrue(self.gov.welcome_owed())

    def test_a_welcome_that_did_not_get_as_far_as_its_first_message_is_still_owed(self):
        event, started = self.start("LINK")
        self.assertTrue(started)
        self.now += ACK_WINDOW + 1
        self.gov.prune()
        self.assertEqual(self.gov.resume()[1], "IN_FLIGHT")      # the answer once more, as a flood
        self.now += ACK_WINDOW + 1
        self.gov.prune()
        self.follow.step()
        self.assertEqual(self.follow.last_end, "not acknowledged")
        self.assertTrue(self.gov.welcome_owed())
        # TOUR counts as the welcome from its first reply.
        self.now += 700
        self.start()
        self.assertFalse(self.gov.welcome_owed())

    def test_a_command_that_stores_deletes_or_consents_never_starts_a_welcome(self):
        self.assertTrue(self.gov.welcome_owed())
        for text in ("REG", "?", "PAUSE", "RESUME", "CLEAR", "LINK ON", "LINK OFF", "WYWO TEST", "WYWO CHANNELS"):
            self.assertFalse(self.live.follow_up(self.dm(text, follow_ups=4)), text)
        self.assertIsNone(self.follow.run)
        self.assertTrue(self.gov.welcome_owed())

    def test_no_welcome_is_owed_where_there_is_not_exactly_one_commissioned_handset_or_commands_are_off(self):
        self.assertTrue(self.gov.welcome_owed())
        for change in (dict(users={}), dict(users={HANDSET: "A", OTHER: "B"}), dict(live_commands=False)):
            saved = {name: getattr(self.cfg, name) for name in change}
            for name, value in change.items():
                setattr(self.cfg, name, value)
            self.assertFalse(self.gov.welcome_owed(), change)
            self.gov.mark_welcomed()
            self.assertIsNone(self.db.execute("SELECT 1 FROM settings WHERE key='welcomed'").fetchone(), change)
            for name, value in saved.items():
                setattr(self.cfg, name, value)
        self.assertTrue(self.gov.welcome_owed())

    def test_status_reports_the_tour_to_the_operator(self):
        self.gov.mark_welcomed()
        self.assertEqual(self.live.status()["tour"],
                         dict(active=False, sent=None, of=None, welcome_owed=False, last_end=None,
                              started=0, completed=0, stopped=0, messages=0))
        self.start()
        self.assertEqual(self.live.status()["tour"] | {"last_end": None},
                         dict(active=True, sent=0, of=4, welcome_owed=False, last_end=None,
                              started=1, completed=0, stopped=0, messages=0))


class Session(unittest.TestCase):
    """The session cancels a tour on anything new from the person and steps it only when idle."""

    def setUp(self):
        Sequence.setUp(self)
        self.gov.mark_welcomed()
        self.tick = [1000.0]
        self.session = PilotSession(self.transport, self.live)
        self.session.generation, self.session.connected = 1, True
        patcher = patch("mesh_edge.pilot.time.monotonic", side_effect=lambda: self.tick[0])
        patcher.start()
        self.addCleanup(patcher.stop)

    dm = Sequence.dm
    sent = Sequence.sent

    def advance(self, seconds):
        self.tick[0] += seconds
        self.now += seconds

    def put(self, event):
        self.session.events.put_nowait((1, self.tick[0], event))
        self.session.drain()

    def settle(self, seconds=1.2):
        self.advance(seconds)
        self.session.drain()

    def ack(self):
        self.put({"type": "ack", "tag": self.transport.handoffs[-1][2]})

    def test_the_session_runs_a_tour_and_any_new_message_from_the_person_stops_it(self):
        self.put(self.dm("TOUR", follow_ups=4))
        self.settle()
        self.assertEqual(self.sent(), [self.cmd.tour_intro()])
        self.assertTrue(self.live.follow.status()["active"])
        self.ack()
        for _ in range(tour.GAP_SECONDS + 2):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro(), self.cmd.tour_pages()[0]])
        self.ack()
        # The person sends something. It is answered, and nothing more of the tour is sent.
        self.put(self.dm("MESH"))
        self.assertEqual((self.live.follow.run, self.live.follow.last_end), (None, "superseded by a newer request"))
        self.settle()
        self.assertEqual(len(self.transport.handoffs), 3)
        self.assertIn("Local RX", self.sent()[-1])
        self.ack()
        for _ in range(60):
            self.settle(1)
        self.assertEqual(len(self.transport.handoffs), 3)

    def test_a_message_too_old_to_answer_still_stops_the_tour(self):
        self.put(self.dm("TOUR", follow_ups=4))
        self.settle()
        self.ack()
        self.session.events.put_nowait((1, self.tick[0] - 30, self.dm("HELP")))
        self.session.drain()
        self.assertEqual(self.live.follow.last_end, "superseded by a newer request")
        for _ in range(30):
            self.settle(1)
        self.assertEqual(len(self.transport.handoffs), 1)

    def test_an_acknowledgement_or_a_channel_post_does_not_stop_it_and_a_plain_message_does(self):
        self.put(self.dm("TOUR", follow_ups=4))
        self.settle()
        self.ack()
        self.put({"type": "channel", "channel": "#austin", "sender": "Ann", "text": "hello", "received_at": self.now})
        self.assertTrue(self.live.follow.status()["active"])
        plain = dict(type="linktest_live", via="dm", public_key=HANDSET, recipient_key=CONSOLE, verified=True,
                     request_id="ee" * 32, text="LLM ASK", question="stop", received_at=self.now)
        self.session.linktest_live = lambda event: None      # the question itself gets no answer here
        self.transport.accepts_linktest = lambda event: True
        self.put(plain)
        self.assertEqual(self.live.follow.last_end, "superseded by a newer request")
        for _ in range(30):
            self.settle(1)
        self.assertEqual(len(self.transport.handoffs), 1)

    def test_a_tour_waits_while_a_request_is_pending_and_the_session_tells_the_station_when_a_welcome_is_owed(self):
        self.assertIs(self.transport.__dict__.get("welcome", False), False)
        self.session.drain()
        self.assertIs(self.transport.welcome, False)
        self.db.execute("DELETE FROM settings WHERE key='welcomed'")
        self.db.commit()
        self.advance(6)
        self.session.drain()
        self.assertIs(self.transport.welcome, True)
        # A welcome after an ordinary answer, started by the session itself.
        self.put(self.dm("HELP", follow_ups=4))
        self.settle()
        self.assertEqual(self.sent(), [self.cmd.help_text()])
        self.assertTrue(self.live.follow.status()["active"])
        self.ack()
        for _ in range(tour.GAP_SECONDS + 2):
            self.settle(1)
        self.assertTrue(self.sent()[-1].startswith("Welcome! Tour 1/4: "))
        self.assertFalse(self.gov.welcome_owed())
        self.settle(6)                              # the session looks again within five seconds
        self.assertIs(self.transport.welcome, False)

    def flooding(self, **session):
        """The same session at a station that holds no way back to the handset, which is six or
        more relays away: it refuses the directed reply, floods the reply when it is asked to,
        and says that the flood may be followed by one more."""
        self.transport = FloodingTransport(self.clock)
        self.transport.overrides, self.transport.far = {"refusal": "unknown route"}, True
        self.live = LiveHelp(self.gov, self.transport, CONSOLE, mesh_summary=lambda: "Local RX 6/min.")
        self.follow = self.live.follow
        self.session = PilotSession(self.transport, self.live, **session)
        self.session.generation, self.session.connected = 1, True

    def receipt(self):
        """The receipt of the reply that went out last."""
        self.put({"type": "ack", "tag": self.transport.tag()})

    def test_a_tour_whose_introduction_is_flooded_twice_is_started_once_and_goes_on_after_the_second_floods_receipt(self):
        self.flooding()
        event = self.dm("TOUR", follow_ups=4)
        self.put(event)
        self.settle()
        # The introduction went out as a flood, and the tour waits for that flood's receipt.
        self.assertEqual(self.sent(), [self.cmd.tour_intro()])
        self.assertEqual(self.transport.asked[-1], ("send", flood_fallback_id(event["request_id"]), True))
        self.assertTrue(self.follow.status()["active"])
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        # No receipt: the introduction is flooded once more. It is the same reply again and
        # starts nothing, and the tour waits for this one as it did for the first.
        self.assertEqual(self.sent(), [self.cmd.tour_intro()] * 2)
        self.assertEqual(self.transport.asked[-1], ("send", flood_retry_id(event["request_id"]), True))
        self.assertTrue(self.follow.status()["active"])
        # The second flood arrives and is acknowledged, and with it the station learns the
        # way to the handset. The person has the introduction, so the tour goes on.
        self.transport.overrides = {}
        self.receipt()
        self.assertEqual(self.session.status()["last_decision"], "ACKNOWLEDGED")
        for _ in range(tour.GAP_SECONDS + 2):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro()] * 2 + [self.cmd.tour_pages()[0]])
        self.assertEqual(self.transport.asked[-1], ("send", tour.follow_up_id(event["request_id"], 1), False))
        for page in range(tour.FOLLOW_UPS):
            self.receipt()
            for _ in range(tour.GAP_SECONDS + 2):
                self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro()] * 2 + self.cmd.tour_pages())
        counts = self.follow.status()
        self.assertEqual((counts["started"], counts["completed"], counts["stopped"], counts["messages"]), (1, 1, 0, 4))
        # Two floods for the introduction, and nothing else was flooded.
        self.assertEqual([call[1] for call in self.transport.asked if call[0] == "send" and call[2]],
                         [flood_fallback_id(event["request_id"]), flood_retry_id(event["request_id"])])

    def test_a_tour_whose_introduction_is_flooded_twice_ends_when_neither_flood_is_acknowledged(self):
        self.flooding()
        event = self.dm("TOUR", follow_ups=4)
        self.put(event)
        self.settle()
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro()] * 2)
        self.assertTrue(self.follow.status()["active"])
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        self.gov.prune()                             # the service's tick settles what ran out of time
        self.settle(1)
        # The second flood's time is up as well. Nothing more is sent to a handset that may not be hearing.
        self.assertEqual((self.follow.run, self.follow.last_end), (None, "not acknowledged"))
        for _ in range(60):
            self.settle(1)
        self.assertEqual(len(self.transport.handoffs), 2)
        counts = self.follow.status()
        self.assertEqual((counts["started"], counts["stopped"], counts["messages"]), (1, 1, 0))

    def test_a_tour_goes_on_when_its_introduction_arrived_as_the_flood_that_follows_the_directed_reply(self):
        event = self.dm("TOUR", follow_ups=4)
        self.put(event)
        self.settle()
        self.assertEqual(self.sent(), [self.cmd.tour_intro()])
        self.assertEqual(self.transport.asked[-1], ("send", event["request_id"], False))
        # No receipt for the directed packet in its time. The same words go out as a flood,
        # and the tour is still waiting: the introduction may yet arrive.
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro()] * 2)
        self.assertEqual(self.transport.asked[-1], ("send", flood_fallback_id(event["request_id"]), True))
        self.assertEqual(self.gov.delivery_state(request_digest(HANDSET, event["request_id"])), "UNKNOWN_DELIVERY")
        self.assertTrue(self.follow.status()["active"])
        for _ in range(3):
            self.settle(1)
        self.assertEqual(len(self.transport.handoffs), 2)
        # The flood arrives and is acknowledged. The tour goes on with its four messages,
        # each a directed packet, each after the one before it was acknowledged.
        self.receipt()
        for page in range(tour.FOLLOW_UPS):
            for _ in range(tour.GAP_SECONDS + 2):
                self.settle(1)
            self.assertEqual(self.sent()[2:], self.cmd.tour_pages()[:page + 1])
            self.assertEqual(self.transport.asked[-1],
                             ("send", tour.follow_up_id(event["request_id"], page + 1), False))
            self.receipt()
        for _ in range(60):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro()] * 2 + self.cmd.tour_pages())
        counts = self.follow.status()
        self.assertEqual((counts["last_end"], counts["started"], counts["completed"], counts["stopped"],
                          counts["messages"]), ("completed", 1, 1, 0, 4))
        # The introduction's one flood, and nothing else was flooded.
        self.assertEqual([call[1] for call in self.transport.asked if call[0] == "send" and call[2]],
                         [flood_fallback_id(event["request_id"])])

    def test_a_tour_ends_when_neither_the_directed_introduction_nor_its_flood_is_acknowledged(self):
        event = self.dm("TOUR", follow_ups=4)
        self.put(event)
        self.settle()
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro()] * 2)
        self.assertTrue(self.follow.status()["active"])
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        self.gov.prune()                             # the service's tick settles what ran out of time
        self.settle(1)
        self.assertEqual((self.follow.run, self.follow.last_end), (None, "not acknowledged"))
        for _ in range(60):
            self.settle(1)
        self.assertEqual(len(self.transport.handoffs), 2)
        counts = self.follow.status()
        self.assertEqual((counts["started"], counts["stopped"], counts["messages"]), (1, 1, 0))

    def test_a_tour_ends_with_its_directed_introduction_where_the_station_has_no_flood_for_it(self):
        self.transport.refusals = ["flood fallback unavailable"]
        self.put(self.dm("TOUR", follow_ups=4))
        self.settle()
        for _ in range(ACK_WINDOW):
            self.settle(1)
            if self.follow.run is None:
                break
        # The radio has had its floods for now. Nothing is on its way, and the tour ends.
        self.assertEqual((self.follow.run, self.follow.last_end), (None, "not acknowledged"))
        self.assertEqual(self.sent(), [self.cmd.tour_intro()])
        for _ in range(60):
            self.settle(1)
        self.assertEqual(len(self.transport.handoffs), 1)

    def test_a_tour_waits_while_the_flood_of_its_introduction_is_held_for_a_busy_radio(self):
        self.transport.refusals = [BUSY, BUSY]
        event = self.dm("TOUR", follow_ups=4)
        self.put(event)
        self.settle()
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        # The flood fell due and the radio could not take it. It is kept, and so is the tour.
        self.assertEqual(self.sent(), [self.cmd.tour_intro()])
        self.assertTrue(self.follow.status()["active"])
        for _ in range(6):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro()] * 2)
        self.assertTrue(self.follow.status()["active"])
        self.receipt()
        for _ in range(tour.GAP_SECONDS + 2):
            self.settle(1)
        self.assertEqual(self.sent()[2:], self.cmd.tour_pages()[:1])

    def test_a_receipt_that_comes_after_its_time_for_the_introduction_lets_the_tour_go_on_without_the_flood(self):
        # The radio is busy when the flood falls due, so the flood is still kept when the
        # directed packet's receipt comes in, too late to count as delivered in the ledger.
        self.transport.refusals = [BUSY] * 4
        event = self.dm("TOUR", follow_ups=4)
        self.put(event)
        self.settle()
        directed = self.transport.tag()
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro()])
        self.assertTrue(self.follow.status()["active"])
        self.put({"type": "ack", "tag": directed})
        self.assertEqual(self.gov.delivery_state(request_digest(HANDSET, event["request_id"])), "UNKNOWN_DELIVERY")
        self.assertTrue(self.follow.status()["active"])
        # The person has the introduction. No flood is spent on it, and the tour goes on.
        for _ in range(tour.GAP_SECONDS + 2):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro(), self.cmd.tour_pages()[0]])
        self.assertEqual([call for call in self.transport.asked if call[0] == "send" and call[2]], [])

    def test_a_late_receipt_for_the_directed_introduction_counts_when_its_flood_gets_none(self):
        event = self.dm("TOUR", follow_ups=4)
        self.put(event)
        self.settle()
        directed = self.transport.tag()
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro()] * 2)
        # The flood is out when the directed packet's receipt comes in. The flood gets none.
        self.put({"type": "ack", "tag": directed})
        self.assertTrue(self.follow.status()["active"])
        for _ in range(ACK_WINDOW + tour.GAP_SECONDS + 4):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro()] * 2 + [self.cmd.tour_pages()[0]])
        self.assertEqual(self.follow.status()["messages"], 1)

    def test_a_late_receipt_for_a_tour_message_finds_the_tour_ended(self):
        self.put(self.dm("TOUR", follow_ups=4))
        self.settle()
        self.receipt()
        for _ in range(tour.GAP_SECONDS + 2):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro(), self.cmd.tour_pages()[0]])
        page = self.transport.tag()
        for _ in range(ACK_WINDOW + 2):
            self.settle(1)
            self.gov.prune()                         # the service's tick settles what ran out of time
        self.assertEqual((self.follow.run, self.follow.last_end), (None, "not acknowledged"))
        self.put({"type": "ack", "tag": page})
        for _ in range(60):
            self.settle(1)
        self.assertEqual(len(self.transport.handoffs), 2)

    def test_a_late_receipt_for_an_earlier_reply_is_not_taken_for_the_introductions(self):
        self.transport.refusals = ["flood fallback unavailable"] * 2
        # An ordinary reply gets no receipt in its time, and the station has no flood for it.
        self.put(self.dm("MESH"))
        self.settle()
        earlier = self.transport.tag()
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        self.assertEqual(len(self.transport.handoffs), 1)
        # Then TOUR. While its introduction waits, the earlier reply's receipt comes in.
        self.put(self.dm("TOUR", follow_ups=4))
        self.settle()
        self.assertEqual(self.sent(), [self.sent()[0], self.cmd.tour_intro()])
        self.put({"type": "ack", "tag": earlier})
        self.assertTrue(self.follow.status()["active"])
        # That says nothing about the introduction, which gets no receipt. The tour ends.
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        self.assertEqual((self.follow.run, self.follow.last_end), (None, "not acknowledged"))
        for _ in range(60):
            self.settle(1)
        self.assertEqual(len(self.transport.handoffs), 2)

    def test_a_receipt_that_comes_late_where_no_flood_was_kept_still_lets_the_tour_go_on(self):
        # The station's floods for these ten minutes are used up, so nothing is kept to follow
        # the introduction, and nothing settles it until the service's next tick.
        with self.db:
            for n in range(FLOODS_ALL):
                mark_reply_flood(self.db, self.now, f"another reply {n}")
        event = self.dm("TOUR", follow_ups=4)
        self.put(event)
        self.settle()
        directed = self.transport.tag()
        self.assertIsNone(self.gov.standby)
        for _ in range(ACK_WINDOW + 2):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro()])
        self.assertEqual(self.gov.delivery_state(request_digest(HANDSET, event["request_id"])), "IN_FLIGHT")
        # Its receipt comes after its time: not a delivery in the ledger, and still the person has it.
        self.put({"type": "ack", "tag": directed})
        self.assertEqual(self.gov.delivery_state(request_digest(HANDSET, event["request_id"])), "UNKNOWN_DELIVERY")
        for _ in range(tour.GAP_SECONDS + 2):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro(), self.cmd.tour_pages()[0]])

    def test_a_tour_goes_on_after_the_receipt_of_its_flooded_introduction_and_nothing_is_flooded_again(self):
        self.flooding()
        event = self.dm("TOUR", follow_ups=4)
        self.put(event)
        self.settle()
        self.assertEqual(self.sent(), [self.cmd.tour_intro()])
        # The flood's receipt comes back, and with it the station learns the way to the handset.
        self.transport.overrides = {}
        self.receipt()
        self.assertTrue(self.follow.status()["active"])
        for _ in range(tour.GAP_SECONDS + 2):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro(), self.cmd.tour_pages()[0]])
        # A tour message follows the person's message, whichever way the first reply went out.
        self.assertEqual(self.transport.asked[-1], ("send", tour.follow_up_id(event["request_id"], 1), False))
        for page in range(tour.FOLLOW_UPS):
            self.receipt()                              # each message is acknowledged, and the next follows
            for _ in range(tour.GAP_SECONDS + 2):
                self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.tour_intro(), *self.cmd.tour_pages()])
        self.assertEqual(self.follow.last_end, "completed")
        # The introduction was flooded once, and nothing else was flooded at all.
        self.assertEqual([call[1] for call in self.transport.asked if call[2]],
                         [flood_fallback_id(event["request_id"])] * 2)

    def test_a_welcome_after_an_answer_that_is_flooded_twice_is_started_once_and_is_still_owed(self):
        self.db.execute("DELETE FROM settings WHERE key='welcomed'")
        self.db.commit()
        self.flooding()
        self.put(self.dm("HELP", follow_ups=4))
        self.settle()
        self.assertEqual(self.sent(), [self.cmd.help_text()])
        self.assertTrue(self.follow.status()["active"])
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        # The answer is flooded once more. The welcome waits for it, and is still owed.
        self.assertEqual(self.sent(), [self.cmd.help_text()] * 2)
        self.assertTrue(self.follow.status()["active"])
        self.assertTrue(self.gov.welcome_owed())
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        self.gov.prune()                             # the service's tick settles what ran out of time
        self.settle(1)
        # No receipt for either. None of the welcome went out, so the next first message is still welcomed.
        self.assertEqual((self.follow.run, self.follow.last_end), (None, "not acknowledged"))
        for _ in range(60):
            self.settle(1)
        self.assertEqual(len(self.transport.handoffs), 2)
        self.assertEqual(self.follow.status()["started"], 1)
        self.assertTrue(self.gov.welcome_owed())

    def test_a_welcome_follows_an_answer_whose_second_flood_is_acknowledged_and_is_given_once(self):
        self.db.execute("DELETE FROM settings WHERE key='welcomed'")
        self.db.commit()
        self.flooding()
        self.put(self.dm("HELP", follow_ups=4))
        self.settle()
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        self.assertEqual(self.sent(), [self.cmd.help_text()] * 2)
        self.transport.overrides = {}
        self.receipt()
        self.assertTrue(self.gov.welcome_owed())
        for _ in range(tour.GAP_SECONDS + 2):
            self.settle(1)
        # The answer arrived, so the welcome follows it, and it counts as given from its first message.
        self.assertEqual(self.sent()[2:], self.cmd.tour_pages(welcome=True)[:1])
        self.assertFalse(self.gov.welcome_owed())
        self.assertEqual(self.follow.status()["started"], 1)

    def test_a_link_test_answer_that_is_flooded_twice_is_recorded_once_and_starts_its_welcome_once(self):
        self.db.execute("DELETE FROM settings WHERE key='welcomed'")
        self.db.commit()
        admitted = Mock()
        self.flooding(linktest_live=lambda event: "Pong. SNR -4 dB.", linktest_admitted=admitted)
        self.transport.accepts_linktest = lambda event: True
        event = dict(type="linktest_live", via="dm", public_key=HANDSET, recipient_key=CONSOLE, verified=True,
                     request_id="ee" * 32, text="LLM PING", received_at=self.now, follow_ups=4)
        self.put(event)
        self.settle()
        self.assertEqual(self.sent(), ["Pong. SNR -4 dB."])
        self.assertTrue(self.follow.status()["active"])
        for _ in range(ACK_WINDOW + 1):
            self.settle(1)
        self.assertEqual(self.sent(), ["Pong. SNR -4 dB."] * 2)
        self.assertEqual(self.transport.asked[-1], ("send", flood_retry_id(event["request_id"]), True))
        # The welcome waits for the second flood as it did for the first, and is still owed.
        self.assertTrue(self.follow.status()["active"])
        self.assertTrue(self.gov.welcome_owed())
        self.transport.overrides = {}
        self.receipt()
        self.assertEqual(self.session.status()["last_linktest_decision"], "ACKNOWLEDGED")
        for _ in range(tour.GAP_SECONDS + 2):
            self.settle(1)
        # The answer arrived, so its welcome follows: started once, by the request that was answered once.
        self.assertEqual(self.sent()[2:], self.cmd.tour_pages(welcome=True)[:1])
        self.assertEqual(self.follow.status()["started"], 1)
        self.assertFalse(self.gov.welcome_owed())
        # The request was answered once, whichever copy of the answer arrived.
        admitted.assert_called_once()
        request, words = admitted.call_args.args
        self.assertEqual((request["request_id"], words), (event["request_id"], "Pong. SNR -4 dB."))
        self.assertIsNone(self.session.status()["linktest_live_error"])


class StationSide(unittest.TestCase):
    """The plugin marks the message. It is tested in full on the station (deploy/openhop/test_pilot_rx.py)."""

    def setUp(self):
        from tests.test_live_openhop import PEER, STATION, Bridge
        self.peer = PEER
        policy = dict(mode="commands-v1", live_commands=True, channels=[])
        self.sub = pilot_events.Subscription(Bridge(), PEER, STATION, lambda: True, policy=policy, welcome=True)
        self.count = 0

    def send(self, text):
        self.count += 1
        self.sub.on_dm(SimpleNamespace(sender_key=bytes.fromhex(self.peer), txt_type=0, sender_prefix=b"", text=text,
                                       packet_hash=f"{self.count:064x}"))
        return self.sub.queue.get_nowait()

    def test_tour_and_one_first_message_are_marked_and_a_new_message_withdraws_the_rest(self):
        grants = self.sub.grants
        # A command that stores, deletes or consents is not the first message that is welcomed.
        for text in ("reg", "?", "yes", "pause", "link on"):
            self.assertNotIn("follow_ups", self.send(text), text)
        self.assertTrue(self.sub.welcome)
        first = self.send("help")
        self.assertEqual(first["follow_ups"], 4)
        self.assertFalse(self.sub.welcome)
        derived = [pilot_requests.follow_up_id(first["request_id"], n) for n in (1, 2, 3, 4)]
        self.assertTrue(all(grants.available(value) and grants.is_follow_up(value) for value in derived))
        self.assertFalse(grants.is_follow_up(first["request_id"]))
        # The next message is an ordinary one: one reply, and the earlier follow-ups are gone.
        second = self.send("mesh")
        self.assertNotIn("follow_ups", second)
        self.assertFalse(any(grants.available(value) for value in derived))
        self.assertTrue(grants.available(first["request_id"]) and grants.available(second["request_id"]))
        # TOUR is marked every time, and each TOUR withdraws the one before.
        third, fourth = self.send("tour"), self.send("features")
        self.assertEqual((third["follow_ups"], fourth["follow_ups"], third["text"], fourth["text"]), (4, 4, "TOUR", "TOUR"))
        self.assertFalse(grants.available(pilot_requests.follow_up_id(third["request_id"], 1)))
        self.assertTrue(grants.available(pilot_requests.follow_up_id(fourth["request_id"], 4)))
        self.assertFalse(grants.available(pilot_requests.follow_up_id(fourth["request_id"], 5)))

    def test_a_follow_up_is_taken_once_and_lasts_five_minutes(self):
        grants = pilot_requests.RequestGrants()
        origin = "ab" * 32
        self.assertEqual(grants.offer_follow_ups(origin), 0)       # not a message this station accepted
        self.assertTrue(grants.offer(origin))
        with patch("deploy.live.pilot_requests.time.monotonic", return_value=1000.0):
            self.assertTrue(grants.offer("cd" * 32))
            self.assertEqual(grants.offer_follow_ups("cd" * 32), 4)
        derived = pilot_requests.follow_up_id("cd" * 32, 1)
        with patch("deploy.live.pilot_requests.time.monotonic", return_value=1000.0 + pilot_requests.FOLLOW_UP_SECONDS - 1):
            self.assertTrue(grants.available(derived))
            self.assertTrue(grants.claim(derived))
            self.assertFalse(grants.available(derived))
            self.assertFalse(grants.claim(derived))
        with patch("deploy.live.pilot_requests.time.monotonic", return_value=1000.0 + pilot_requests.FOLLOW_UP_SECONDS + 1):
            self.assertFalse(grants.available(pilot_requests.follow_up_id("cd" * 32, 2)))


class PlainQuestions(unittest.TestCase):
    """A plain question about the station is answered from its own lines, with AI chat on or off."""

    def setUp(self):
        from mesh_edge.chat import Chat
        from mesh_edge.inference import Headroom
        from mesh_edge.linktest_live import LiveLinkTest
        from mesh_edge.linktest_shadow import Shadow
        from tests import test_chat
        self.fixture = test_chat
        self.db = connect()
        self.addCleanup(self.db.close)
        self.now = 1800000000
        self.cfg = test_chat.config(wywo=True, linkiq=True, meshdiag=True, channels=("#austin",),
                                    hold_policy="APPROVED_MENTIONS", community_review="test fixture")
        self.model, self.topics, self.intro = test_chat.ScriptedModel(), [], None
        self.chat = Chat(self.db, self.model, stamp=lambda: self.now, room=lambda: None)

        class Topics:
            def submit(inner, question, headroom):
                self.topics.append(question)
                return None

        # What the other services say for a question the table places, as mesh_edge/service.py wires them.
        self.held = "Messages: 2 held for you. Send ? to read the first."
        answers = {"messages": lambda key, obs: self.held,
                   "about_messages": lambda key, obs: features.fact("wywo", self.cfg, 120)}
        self.live = LiveLinkTest(Shadow(self.db, {}, clock=lambda: self.now), self.cfg, {}, Topics(), Headroom,
                                 chat=self.chat, welcome=lambda: self.intro, answers=answers,
                                 describe=lambda question, previous, topic=None: features.describe(
                                     question, self.cfg, previous, topic=topic))

    def ask(self, text, **extra):
        return self.live.answer(self.fixture.request("LLM ASK", **extra) | {"question": text, "received_at": self.now})

    def test_chat_off_the_fact_is_sent_and_no_model_is_asked(self):
        peer = self.fixture.PEER
        self.assertIn("Send LEAVE", self.ask("can i delete what you keep about me"))
        self.assertTrue(self.ask("what can you do").startswith("I can test your signal (PING)"))
        self.assertIn("CHAT OFF", self.ask("how do i turn chat off"))
        self.assertIn("CHAT ON", self.ask("and how do i turn it on"))        # read against the answer before
        self.assertEqual((self.topics, self.model.asked), ([], []))
        # A measured answer and the glossary still come first, a sign-off still gets nothing,
        # and what is not about the station goes where it went before.
        self.assertTrue(self.ask("can you hear me?").startswith("Signal:"))
        self.assertEqual(self.ask("what is snr"), prompt.GLOSSARY["snr"])
        self.assertIsNone(self.ask("thanks, 73"))
        from mesh_edge import chat
        self.assertEqual(self.ask("what is for dinner"), chat.POINTER)
        self.assertEqual(self.topics, ["what is for dinner"])
        # The service an answer was about is remembered for ten minutes, and not past LEAVE.
        self.ask("how do i turn chat off")
        self.now += 601
        self.assertEqual(self.ask("and how do i turn it on"), chat.POINTER)
        self.ask("how do i turn chat off")
        self.live.forget(peer)
        self.assertEqual(self.live.described, {})
        self.assertEqual(self.ask("and how do i turn it on"), chat.POINTER)
        # Only a verified DM from the commissioned handset is answered at all.
        self.assertIsNone(self.ask("what can you do", public_key="ef" * 32))
        channel = self.live.answer(self.fixture.request("LLM ASK", "channel") | {"question": "what can you do"})
        self.assertNotIn("I can test your signal", channel or "")

    def test_chat_on_the_fact_is_sent_unmarked_and_the_model_gets_only_what_is_left(self):
        self.ask("chat on")
        answer = self.ask("which channels do you watch for me")
        self.assertTrue(answer.startswith("Send WYWO CHANNELS"))
        self.assertFalse(answer.startswith("AI:"))
        self.assertTrue(self.ask("what features does this station have").startswith("I can test your signal"))
        self.assertEqual((self.topics, self.model.asked), ([], []))
        self.model.answers.append("Tacos are popular in Austin.")
        future, finish = self.ask("what is for dinner")
        self.assertEqual(finish(future.result()), "AI: Tacos are popular in Austin.")
        self.assertEqual(len(self.model.asked), 1)

    def test_a_question_the_table_places_keeps_its_reading_and_a_how_to_gets_the_commands_own_line(self):
        from mesh_edge import chat
        for switch in (None, "chat on"):
            if switch:
                self.ask(switch)
            with self.subTest(chat=bool(switch)):
                # Counts, readings and the glossary are the table's.
                for question in ("any messages for me?", "what did i miss on my channels"):
                    self.assertTrue(self.ask(question).startswith(self.held), question)
                self.assertTrue(self.ask("can you hear me?").startswith("Signal:"))
                self.assertEqual(self.ask("what is snr"), prompt.GLOSSARY["snr"])
                self.assertEqual(self.ask("what is trace"), prompt.DM_HELP)
                # How one thing is done, and what one command does.
                self.assertEqual(self.ask("how do i clear my held replies"), "Send CLEAR to delete your held replies.")
                self.assertTrue(self.ask("how do i sign up for held replies").startswith("Send REG to sign up"))
                self.assertTrue(self.ask("can i try wywo out").startswith("Send HELP WYWO TRIAL"))
                self.assertTrue(self.ask("what does multi do").startswith("Send MULTI and I list every route"))
                self.assertTrue(self.ask("what is health").startswith("Send HEALTH for my own status"))
                self.assertTrue(self.ask("what is the link command").startswith("Send LINK and I report"))
                self.assertTrue(self.ask("what is wywo").startswith("WYWO (While You Were Out) holds"))
                self.assertEqual((self.topics, self.model.asked), ([], []))
        # With no particular line the table's own stands. For someone who is chatting, a message
        # that does not name the station's service is part of the chat (meshdiag_prompt.pointed).
        self.model.answers.append("Join what?")
        future, finish = self.ask("how do i join")
        self.assertEqual(finish(future.result()), "AI: Join what?")
        # Joining the mesh itself is an open question: the pointer, or the model for someone with chat on.
        self.model.answers.append("Ask a local mesh group.")
        future, finish = self.ask("how do i join the mesh")
        self.assertEqual(finish(future.result()), "AI: Ask a local mesh group.")
        self.ask("chat off")
        self.assertEqual(self.ask("how do i join the mesh"), chat.POINTER)
        self.assertTrue(self.ask("how do i join").startswith("WYWO (While You Were Out) holds"))

    def test_without_the_station_lines_wired_nothing_changes(self):
        from mesh_edge import chat
        self.live.describe = None
        self.assertEqual(self.ask("can i delete what you keep about me"), chat.POINTER)

    def test_first_message_of_a_new_handset_gets_the_introduction_where_it_would_get_nothing_or_a_pointer(self):
        from mesh_edge import chat
        self.intro = "Hi, I'm Demo-Relay. Over a few minutes, 4 messages show what I can do. Any message stops them."
        self.live.describe = None
        marked = dict(follow_ups=4)
        self.assertIsNone(self.ask("thanks"))                               # not marked: no reply, as before
        self.assertEqual(self.ask("thanks", **marked), self.intro)
        self.assertEqual(self.ask("what is for dinner"), chat.POINTER)
        self.assertEqual(self.ask("what is for dinner", **marked), self.intro)
        # A real answer stands. The tour follows it.
        self.assertTrue(self.ask("can you hear me?", **marked).startswith("Signal:"))
        self.assertEqual(self.ask("chat", **marked), chat.ABOUT)
        # Nothing to introduce, or not a DM: unchanged.
        self.intro = None
        self.assertIsNone(self.ask("thanks", **marked))
        self.intro = "Hi."
        channel = self.fixture.request("LLM ASK", "channel", **marked) | {"question": "thanks"}
        self.assertNotEqual(self.live.answer(channel), "Hi.")

    def test_introduction_also_replaces_a_pointer_that_comes_after_waiting_for_a_model(self):
        from concurrent.futures import Future
        self.intro = "Hi."
        self.live.describe = None

        class Slow:
            def submit(inner, question, headroom):
                future = Future()
                future.set_result("none")
                return future

        self.live.model = Slow()
        future, finish = self.ask("what is for dinner", follow_ups=4)
        self.assertEqual(finish(future.result()), "Hi.")
        self.ask("chat on")
        self.model.answers.append("Tacos.")
        future, finish = self.ask("what is for dinner", follow_ups=4)
        from mesh_edge import chat
        self.assertEqual(finish.patience, chat.PATIENCE)              # the longer wait for a chat answer is kept
        self.assertEqual(finish(future.result()), "AI: Tacos.")


class Transport(unittest.TestCase):
    """The worker accepts a follow-up grant only where it asked for one or for TOUR."""

    def setUp(self):
        import os
        import tempfile
        from pathlib import Path
        from mesh_edge import live_openhop
        from tests.test_live_openhop import PEER, STATION
        self.module, self.peer, self.station = live_openhop, PEER, STATION
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        credential = Path(folder.name) / "token"
        credential.write_text("ba" * 32)
        os.chmod(credential, 0o600)
        self.client = live_openhop.OpenHopPilot(credential, "console", STATION, PEER, live_commands=True)
        self.plain = live_openhop.OpenHopPilot(credential, "console", STATION, PEER)
        connection = patch.object(live_openhop.http.client, "HTTPConnection")
        self.conn = connection.start().return_value
        self.addCleanup(connection.stop)
        self.hello = {"type": "connected", "public_key": PEER, "recipient_key": STATION, "verified_channels": []}
        self.count = 0
        self.open = None

    def stream(self, pilot, *events):
        import io
        import json
        if self.open is not None:
            self.open.close()                     # one stream at a time, as on the station
        wire = b"".join(("data: " + json.dumps(event)).encode() + b"\n\n" for event in events)
        response = io.BytesIO(wire)
        response.status = 200
        response.getheader = lambda *args: "text/event-stream"
        self.conn.getresponse.return_value = response
        generator = self.open = pilot.events()
        self.addCleanup(generator.close)
        return generator

    def dm(self, text, **extra):
        import time
        self.count += 1
        return dict(type="dm", verified=True, recipient_key=self.station, public_key=self.peer,
                    request_id=f"{self.count:064x}", text=text, received_at=time.time()) | extra

    def headers(self):
        return self.conn.request.call_args.kwargs["headers"]

    def test_welcome_is_asked_for_only_when_owed_and_agreed_only_when_asked(self):
        stream = self.stream(self.client, self.hello, self.dm("HELP"))
        self.assertEqual(next(stream), {"type": "connected", "verified_channels": []})
        self.assertNotIn("X-Edge-Welcome", self.headers())
        self.assertNotIn("follow_ups", next(stream))
        # The station cannot switch a welcome on by itself.
        stream = self.stream(self.client, self.hello | {"welcome": True})
        with self.assertRaises(ValueError):
            next(stream)
        self.client.welcome = True
        stream = self.stream(self.client, self.hello | {"welcome": True}, self.dm("HELP", follow_ups=4),
                             self.dm("MESH", follow_ups=4))
        self.assertEqual(next(stream), {"type": "connected", "verified_channels": [], "welcome": True})
        self.assertEqual(self.headers()["X-Edge-Welcome"], "1")
        self.assertEqual(next(stream)["follow_ups"], 4)
        with self.assertRaises(ValueError):       # one welcome for one connection
            next(stream)
        # A subscription without the full command set never asks.
        self.plain.welcome = True
        stream = self.stream(self.plain, {key: value for key, value in self.hello.items() if key != "verified_channels"})
        next(stream)
        self.assertNotIn("X-Edge-Welcome", self.headers())

    def test_a_grant_is_taken_only_for_tour_or_the_agreed_welcome_and_only_in_range(self):
        self.client.welcome = True
        for command, accepted in (("TOUR", True), ("HELP", True), ("LINK", True), ("MESH", True), ("REG", False),
                                  ("?", False), ("YES", False), ("PAUSE", False), ("LINK ON", False),
                                  ("WYWO CHANNELS", False)):
            stream = self.stream(self.client, self.hello | {"welcome": True}, self.dm(command, follow_ups=2))
            next(stream)
            if accepted:
                self.assertEqual(next(stream)["follow_ups"], 2, command)
            else:
                with self.assertRaises(ValueError, msg=command):
                    next(stream)
        self.client.welcome = False
        for value in (0, 5, -1, True, "4", 2.5, None, [4]):
            stream = self.stream(self.client, self.hello, self.dm("TOUR", follow_ups=value))
            next(stream)
            with self.assertRaises(ValueError, msg=repr(value)):
                next(stream)
        # Without an agreed welcome only TOUR may carry one.
        stream = self.stream(self.client, self.hello, self.dm("TOUR", follow_ups=4), self.dm("HELP", follow_ups=4))
        next(stream)
        self.assertEqual(next(stream)["follow_ups"], 4)
        with self.assertRaises(ValueError):
            next(stream)


if __name__ == "__main__":
    unittest.main()
