"""Replies a person can act on: what terms mean, how many replies wait, where a reading stands."""
import sqlite3
import unittest
from concurrent.futures import Future
from unittest.mock import Mock, patch

import meshdiag_prompt as prompt
from mesh_edge.commands import Commands
from mesh_edge.config import Config
from mesh_edge.inference import Headroom
from mesh_edge.linkiq import GENERAL, Observation, assess, margin_words
from mesh_edge.linktest import LinkTest
from mesh_edge.service import Platform
from mesh_edge.storage import connect

A, B = "ab" * 32, "ab" * 31 + "cd"
STATION = "cd" * 32
PROFILE = "sx1262:sf7:bw62500:cr5"
REFERENCE = dict(profile=PROFILE, source="data sheet", reference_db=-7.5, uncertainty_db=1, moderate_db=5,
                 comfortable_db=10)


class Bench(unittest.TestCase):
    reference = None

    def setUp(self):
        self.now, self.seq = 1_800_000_000, 0
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.conf = Config(mode="SHADOW", users={A: "Dave", B: "Jo"}, channels=("#test",), wywo=True, linkiq=True,
                           snr_reference=self.reference)
        self.c = Commands(self.db, self.conf, clock=lambda: self.now)

    def dm(self, command, key=A, route=None, **observation):
        self.seq += 1
        ev = dict(type="dm", verified=True, request_id=str(self.seq), packet_id=f"pkt{self.seq}", public_key=key,
                  reception_id=f"rx{self.seq}", text=command)
        if route:
            obs = {k: ev[k] for k in ("verified", "public_key", "packet_id", "request_id", "reception_id")}
            obs.update(route=route, snr_db=-6.2, rssi_dbm=-105, profile=PROFILE)
            obs.update(observation)
            ev["observation"] = obs
        reply = self.c.dispatch(ev)
        return reply.text if reply else None

    def channel(self, text):
        self.seq += 1
        return self.c.collect(dict(type="channel", public_channel=True, channel="#test", sender="Dana", text=text,
                                   packet_id=f"channel{self.seq}"))


class HeldCount(Bench):
    def test_a_question_about_messages_is_told_how_many_wait_and_never_what_they_say(self):
        not_signed_up = self.c.held_summary(A)
        self.assertEqual(not_signed_up, "Messages: none. You are not signed up for held replies: REG signs you up "
                                        "(it asks first). HELP WYWO explains.")
        self.dm("REG")
        self.dm("YES")
        self.assertEqual(self.c.held_summary(A), "Messages: none held for you right now.")
        self.assertEqual(self.channel("@[Dave] !hold the hill behind the school works"), "held")
        self.assertEqual(self.c.held_summary(A), "Messages: 1 held for you. Send ? to read it.")
        self.assertEqual(self.channel("@[Dave] !hold and bring the long antenna"), "held")
        two = self.c.held_summary(A)
        self.assertEqual(two, "Messages: 2 held for you. Send ? to read the first.")
        for text in (not_signed_up, two):
            self.assertLessEqual(len(text.encode()), 120)
            for private in ("hill", "school", "antenna", "Dana", "#test"):
                self.assertNotIn(private, text)
        # Someone else's count is their own.
        self.assertIn("You are not signed up", self.c.held_summary(B))

    def test_counting_changes_nothing_and_the_read_command_still_delivers(self):
        self.dm("REG")
        self.dm("YES")
        self.channel("@[Dave] !hold first one")
        self.channel("@[Dave] !hold second one")

        def state():
            return (self.c.aggregates(),
                    [tuple(row) for row in self.db.execute("SELECT id,state,quote_offset FROM held_messages ORDER BY id")])

        before = state()
        for _ in range(3):
            self.assertEqual(self.c.wywo.waiting(A, self.now), (True, 2))
            self.c.held_summary(A)
        self.assertEqual(state(), before)
        self.assertIn("first one", self.dm("?"))
        # An expired reply is not counted, exactly as it is not delivered.
        self.assertEqual(self.c.wywo.waiting(A, self.now + 49 * 3600), (True, 0))

    def test_a_station_that_is_not_saving_says_so(self):
        self.conf.hold_policy = "DISABLED"
        self.assertEqual(self.c.held_summary(A),
                         "Messages: none. Held replies are not being saved at this station right now.")
        self.conf.hold_policy, self.conf.channels = "EXPLICIT_HOLD", ()
        self.assertIn("not being saved at this station", self.c.held_summary(A))


class Terms(unittest.TestCase):
    def test_every_explanation_is_one_whole_reply(self):
        self.assertEqual(set(prompt._TERMS.values()), set(prompt.GLOSSARY))
        for term, text in prompt.GLOSSARY.items():
            self.assertLessEqual(len(text.encode()), 150, term)
            self.assertTrue(text.endswith("."), term)
            self.assertNotIn("|", text)

    def test_a_bare_what_is_gets_the_explanation_and_a_question_about_my_own_gets_the_measurement(self):
        for asked, term in (("what is snr", "snr"), ("What does RSSI mean?", "rssi"), ("so what is snr", "snr"),
                            ("what is a saved path", "saved path"), ("how do i reset path", "reset path"),
                            ("where is reset path in the app", "reset path"), ("what's a repeater", "hop"),
                            ("what is a hop", "hop"), ("what is noise floor", "noise floor"), ("define ack", "ack"),
                            ("explain db", "db"), ("what is dbm", "db"), ("what does direct mean", "direct"),
                            ("what is a mesh", "mesh"), ("what is lora", "lora"), ("whats a dm", "dm"),
                            ("what is a channel", "channel"), ("what are packets", "packet"),
                            ("what is a flood", "flood")):
            self.assertEqual(prompt.explain(asked), prompt.GLOSSARY[term], asked)
        # What a link-test word does is answered by the list that says so.
        for asked in ("what does ping do", "what is ping", "what does path do", "what is multi"):
            self.assertEqual(prompt.explain(asked), prompt.DM_HELP, asked)
        # These ask for a figure or a report, so they are left to the measured answers.
        for asked in ("what is my snr", "what is my route", "what is the noise floor", "what is path",
                      "what is the mesh doing", "what is snr and rssi", "what is link history", "what is wywo",
                      "what is for dinner", "what is a", "explain", "is my snr ok", None, 7):
            self.assertIsNone(prompt.explain(asked), asked)

    def test_the_bot_answers_a_term_by_dm_with_fixed_text_and_still_measures_what_is_mine(self):
        clock = [0]
        bot = LinkTest(bot_name="Demo-Relay", site="G3", clock=lambda: clock[0])
        direct = Observation("direct", 0, 12.0, -56.0, PROFILE)

        def ask(text, via="dm", **more):
            clock[0] += 700
            who = dict(sender="Sam", public_key=A) if via == "dm" else dict(sender="Sam", channel="#bot",
                                                                            public_channel=True)
            return bot.preview("LLM ASK" if via == "dm" else text, via=via, observation=direct, live=True,
                               commit=False, **who, **({"dm_question": text} if via == "dm" else {}), **more)

        for asked, term in (("what is snr", "snr"), ("what is a saved path", "saved path"),
                            ("how do i reset path", "reset path")):
            reply = ask(asked)
            self.assertEqual(reply.action, "preview")
            self.assertTrue(reply.text.startswith(prompt.GLOSSARY[term]), reply.text)
            self.assertLessEqual(len(reply.text.encode()), 150)
            # A label from the model cannot replace the explanation.
            self.assertTrue(ask(asked, topic="mesh").text.startswith(prompt.GLOSSARY[term]))
        self.assertTrue(ask("what is my snr").text.startswith("Signal: direct. I hear you at SNR +12.0 dB."))
        self.assertTrue(ask("what does ping do").text.startswith(prompt.DM_HELP))

    def test_help_and_pointer_lines_fit_and_name_real_commands(self):
        for line in (prompt.DM_HELP, prompt.UNSURE):
            self.assertLessEqual(len(line.encode()), 150)
        self.assertLessEqual(len(prompt.DM_HELP_SHORT.encode()), 120)
        for verb in ("ping", "path", "multi", "health"):
            self.assertIn(verb.upper(), prompt.DM_HELP)
            self.assertIn(verb.upper(), prompt.DM_HELP_SHORT)
        # Every example the pointer offers is one the bot answers.
        self.assertEqual(prompt.topic("can you hear me?"), "signal")
        self.assertEqual(prompt.topic("what is my route?"), "route")
        self.assertEqual(prompt.explain("what is SNR?"), prompt.GLOSSARY["snr"])
        for example in ("can you hear me?", "what is my route?", "what is SNR?"):
            self.assertIn(example, prompt.UNSURE)


class Advice(Bench):
    def test_one_ungraded_reading_gets_the_general_rule_and_no_verdict(self):
        advice = self.dm("LINK ADVICE", route="direct", hops=0, snr_db=-12.0)
        self.assertEqual(advice, f"I hear you directly, SNR -12.0 dB. {GENERAL} LINK ON logs readings to compare.")
        self.assertLessEqual(len(advice.encode()), 120)
        for verdict in ("weak", "strong", "fair", "Try the antenna", "I can read"):
            self.assertNotIn(verdict, advice)
        # With no reading at all the rule and the next step still fit.
        bare = self.dm("LINK ADVICE", route="direct", hops=0, snr_db=None, rssi_dbm=None)
        self.assertEqual(bare, f"I hear you directly. {GENERAL} LINK ON logs readings to compare spots.")

    def test_a_short_log_says_how_far_it_is_from_ranking(self):
        self.dm("LINK ON")
        self.dm("YES")
        for snr in (1.0, 2.0):
            self.dm("LINK", route="direct", hops=0, snr_db=snr)
        advice = self.dm("LINK ADVICE", route="direct", hops=0, snr_db=3.0)
        self.assertEqual(advice, f"{GENERAL} I rank each reading once your log has 5 direct ones (3 so far).")
        self.assertNotIn("LINK ON", advice)  # history is already on

    def test_a_reading_is_ranked_among_the_persons_own(self):
        self.dm("LINK ON")
        self.dm("YES")
        for snr in (-9, -8, -7, -5, -2, -1):
            self.dm("LINK", route="direct", hops=0, snr_db=snr)
        typical = self.dm("LINK ADVICE", route="direct", hops=0, snr_db=-6)
        self.assertEqual(typical, "SNR -6 dB now: typical for you. Most of your 7 direct readings were -8 to -2 dB. "
                                  "Test one change at a time.")
        best = self.dm("LINK ADVICE", route="direct", hops=0, snr_db=5.4)
        self.assertTrue(best.startswith("SNR +5 dB now: among your best. Most of your 8 direct readings were "), best)
        self.assertTrue(best.endswith(" Keep this setup."), best)
        worst = self.dm("LINK ADVICE", route="direct", hops=0, snr_db=-12)
        self.assertTrue(worst.startswith("SNR -12 dB now: among your weakest. Most of your 9 direct readings were "),
                        worst)
        self.assertTrue(worst.endswith(" Try another spot."), worst)
        # A reading that could not be the sender's own is never ranked.
        for route, more in (("relayed", dict(hops=2)), ("unknown", {})):
            other = self.dm("LINK ADVICE", route=route, snr_db=20.0, **more)
            self.assertNotIn("now:", other)
            self.assertNotIn("+20", other)
        hidden = self.dm("LINK ADVICE", route="unknown", snr_db=20.0)
        self.assertTrue(hidden.startswith("No direct reading this time. Most of your 9 earlier direct readings were "))
        for text in (typical, best, worst, hidden):
            self.assertLessEqual(len(text.encode()), 120)

    def test_readings_that_do_not_vary_are_called_steady(self):
        self.dm("LINK ON")
        self.dm("YES")
        for _ in range(6):
            self.dm("LINK", route="direct", hops=0, snr_db=4.0)
        self.assertEqual(self.dm("LINK ADVICE", route="direct", hops=0, snr_db=4.0),
                         "Steady: most of your 7 direct readings were about +4 dB. How you hear me may differ.")

    def test_every_count_and_range_fits_one_reply(self):
        self.dm("LINK ON")
        self.dm("YES")
        longest = 0
        for i in range(400):
            self.now += 7
            self.dm("LINK", route="direct", hops=0, snr_db=-20 + (i * 7) % 31)
        for snr in (-20, -19.6, -5, 9.5, 10.4):
            self.now += 7
            text = self.dm("LINK ADVICE", route="direct", hops=0, snr_db=snr)
            longest = max(longest, len(text.encode()))
            self.assertIn(" now: ", text)
        self.assertLessEqual(longest, 120)


class Graded(Bench):
    reference = REFERENCE

    def test_margin_is_rounded_down_and_a_decoded_reading_is_never_below_a_limit(self):
        self.assertEqual(margin_words(19.9), "about 19 dB above the faintest I can read")
        self.assertEqual(margin_words(1.0), "about 1 dB above the faintest I can read")
        for value in (0.99, 0.0, -4.5):
            self.assertEqual(margin_words(value), "at the very edge of what I can read")
        self.assertEqual(self.dm("LINK", route="direct", hops=0, snr_db=12.0),
                         "I hear you directly: strong signal, SNR +12.0 dB, about 19 dB above the faintest I can read. "
                         "How you hear me may differ.")
        edge = self.dm("LINK", route="direct", hops=0, snr_db=-9.0)
        self.assertIn("weak signal, SNR -9.0 dB, at the very edge of what I can read.", edge)
        self.assertNotIn("below", edge)

    def test_a_weak_grade_outranks_the_log(self):
        self.dm("LINK ON")
        self.dm("YES")
        for snr in (-9, -8, -7, -5, -2, -1):
            self.dm("LINK", route="direct", hops=0, snr_db=snr)
        weak = self.dm("LINK ADVICE", route="direct", hops=0, snr_db=-6.0)
        self.assertTrue(weak.startswith("On this one reading your signal is weak. Try the antenna higher"), weak)


class Repeaters(unittest.TestCase):
    def test_the_repeater_that_was_heard_is_named_as_the_thing_measured(self):
        one = assess("LINK", Observation("relayed", 1, -2.0, -100.0, PROFILE, ("a5",)), None)
        self.assertEqual(one, "Your message came through 1 repeater. I heard it (a5) at SNR -2.0 dB: "
                              "that is its signal, not yours.")
        two = assess("LINK", Observation("relayed", 2, -4.5, -100.0, PROFILE, ("0d", "a5")), None)
        self.assertEqual(two, "Your message came through 2 repeaters. I heard the last one (a5) at SNR -4.5 dB: "
                              "that is its signal, not yours.")
        unnamed = assess("LINK", Observation("relayed", 3, -4.5, -100.0, PROFILE), None)
        self.assertIn("I heard the last one at SNR -4.5 dB", unnamed)
        uncounted = assess("LINK", Observation("relayed", None, -4.5, -100.0, PROFILE), None)
        self.assertEqual(uncounted, "Your message was relayed. I heard the last repeater at SNR -4.5 dB: "
                                    "that is its signal, not yours.")
        for text in (one, two, unnamed, uncounted):
            self.assertLessEqual(len(text.encode()), 120)
            # A repeater's reading is never graded, whatever reference is commissioned.
            for grade in ("strong", "fair", "weak", "I can read"):
                self.assertNotIn(grade, text)
        graded = assess("LINK", Observation("relayed", 2, 12.0, -60.0, PROFILE, ("0d", "a5")), REFERENCE)
        self.assertNotIn("strong", graded)


class LiveQuestions(unittest.TestCase):
    """The same questions through the live link test, with the other services behind it."""

    def setUp(self):
        self.now = 1_800_000_000
        self.db = connect()
        self.addCleanup(self.db.close)
        self.asked = []
        with patch("mesh_edge.service.create_session", return_value=Mock()):
            cfg = Config(mode="PILOT", live_help=True, live_commands=True, operator_approved=True, users={A: "Dave"},
                         pilot_companion_name="Demo-Relay", pilot_companion_key=STATION, linktest_live="dm",
                         linkiq=True, meshdiag=True, wywo=True, channels=("#test",))
            self.p = Platform(self.db, cfg, clock=lambda: self.now, linktest_settings={})
        self.addCleanup(self.p.worker.shutdown)
        self.addCleanup(self.p.linktest_model.close)
        asked = self.asked

        class Model:
            def submit(self, question, headroom):
                asked.append(question)
                future = Future()
                future.set_result("none")
                return future

        self.live = self.p.live_linktest
        self.live.model, self.live.headroom = Model(), lambda: Headroom(383, True, True, True, True)
        self.count = 0

    def ask(self, text):
        self.count += 1
        self.now += 700
        ids = dict(request_id=f"{self.count:064x}", packet_id=f"{self.count:064x}", reception_id=f"{self.count:032x}")
        obs = dict(**ids, verified=True, source="sx1262_rx", public_key=A, route="direct", hops=0, snr_db=12.0)
        event = dict(**ids, observation=obs, received_at=self.now, text="LLM ASK", recipient_key=STATION, via="dm",
                     type="linktest_live", verified=True, public_key=A, question=text)
        reply = self.live.answer(event)
        if isinstance(reply, tuple):
            reply = reply[1](reply[0].result())
        return reply.removesuffix(prompt.DM_HINT) if isinstance(reply, str) else reply

    def test_messages_questions_get_the_count_or_the_explanation_and_never_the_model(self):
        commands = self.p.commands
        self.assertEqual(self.ask("any messages for me?"), commands.held_summary(A))
        self.assertIn("You are not signed up", self.ask("do i have any held replies"))
        from mesh_edge import features
        # What the service is: its own line (mesh_edge/features.py), with the room a DM answer has.
        about = features.fact("wywo", self.p.config)
        for question in ("what is wywo", "what does wywo stand for"):
            self.assertEqual(self.ask(question), about, question)
        # How to sign up: the line for that. Asked in a word that names nothing, the service's own answer.
        self.assertEqual(self.ask("how do i sign up for held replies"),
                         "Send REG to sign up for held replies. I ask first, and you answer YES.")
        self.assertEqual(self.ask("how do i join"), self.p.about_wywo())
        # The name in full, how to sign up and how to read, in one reply.
        for line in (about, self.p.about_wywo()):
            for part in ("While You Were Out", "REG", "?"):
                self.assertIn(part, line)
        self.assertEqual(self.ask("what is snr"), prompt.GLOSSARY["snr"])
        self.assertEqual(self.asked, [])  # none of these was sent to the model
        # With held replies switched off, neither is answered for it. Nothing is made up.
        self.p.config.wywo = False
        self.assertEqual(self.ask("any messages for me?"), prompt.UNSURE)
        self.p.config.wywo = True
        self.assertEqual(self.ask("what is for dinner"), prompt.UNSURE)
        self.assertEqual(self.asked, ["what is for dinner"])  # the one question the table could not place

    def test_every_service_answer_a_question_can_get_fits_one_reply(self):
        direct = Observation("direct", 0, 5.0, -90.0, None)
        for name, provider in self.p.question_answers().items():
            self.assertLessEqual(len(provider(A, direct).encode()), 120, name)


class Commissioning(unittest.TestCase):
    PROFILE = "sx1262:sf7:bw62500:cr5"

    def test_the_tool_prints_a_block_the_worker_accepts_and_the_grades_it_gives(self):
        import contextlib
        import io
        import json

        from tools.snr_reference import bands, limit, main, reference

        self.assertEqual([limit(sf) for sf in range(5, 13)], [-2.5, -5.0, -7.5, -10.0, -12.5, -15.0, -17.5, -20.0])
        block = reference(self.PROFILE)
        self.assertEqual({k: block[k] for k in ("profile", "reference_db", "uncertainty_db", "moderate_db",
                                                "comfortable_db")},
                         dict(profile=self.PROFILE, reference_db=-7.5, uncertainty_db=1.0, moderate_db=5.0,
                              comfortable_db=10.0))
        self.assertIn("SF7", block["source"])
        self.assertIn("not measured here", block["source"])
        Config(snr_reference=block)
        # The table of grades is read from the grader, so it cannot disagree with a reply.
        runs = bands(block)
        self.assertEqual([word for _, _, word in runs], ["weak", None, "fair", None, "strong"])
        self.assertEqual([(low, high) for low, high, _ in runs[1:-1]], [(-3.5, -1.75), (-1.5, 1.25), (1.5, 3.25)])
        for low, high, word in runs:
            for snr in (low, high):
                reply = assess("LINK", Observation("direct", 0, snr, None, self.PROFILE), block)
                self.assertEqual(f"{word} signal" in reply, word is not None, (snr, reply))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main([self.PROFILE])
        printed = out.getvalue()
        pasted = json.loads("{" + printed.split("\n\n")[1] + "}")
        self.assertEqual(pasted["snr_reference"], block)
        self.assertIn("I hear you directly: strong signal, SNR +12.0 dB", printed)
        self.assertIn("never graded", printed)

    def test_the_tool_refuses_what_the_worker_would_refuse(self):
        from tools.snr_reference import reference

        for bad in ("", "lora:sf7", "sx1262:sf13:bw62500:cr5", "sx1262:sf4:bw62500:cr5", "sx1262:sf7:bw62500:cr9",
                    "sx1262:sf7:bw62500:cr5 ", "SX1262:SF7:BW62500:CR5"):
            with self.assertRaises(ValueError, msg=bad):
                reference(bad)
        with self.assertRaises(ValueError):
            reference(self.PROFILE, fair=10, strong=5)
        with self.assertRaises(ValueError):
            reference(self.PROFILE, uncertainty=-1)
        # A figure of the operator's own must say where it comes from.
        with self.assertRaises(ValueError):
            reference(self.PROFILE, reference_db=-8.0)
        own = reference(self.PROFILE, reference_db=-8.0, source="bench, 2026-12")
        self.assertEqual((own["reference_db"], own["source"]), (-8.0, "bench, 2026-12"))


class Recorder:
    """Stands in for the page toolkit and keeps every text it is given."""

    def __init__(self):
        self.texts = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __getattr__(self, name):
        def element(*args, **kwargs):
            self.texts.extend(arg for arg in args if isinstance(arg, str))
            return self
        return element


class AdminPage(unittest.TestCase):
    PROFILE = "sx1262:sf7:bw62500:cr5"

    def texts(self, linkiq):
        from gui.edge_admin import linkiq_ui

        page = Recorder()
        linkiq_ui(page, {"linkiq": linkiq})
        return page.texts

    def test_it_says_how_to_switch_grades_on_only_when_that_is_what_is_missing(self):
        missing = self.texts({"rx_profile": self.PROFILE, "snr_reference": None})
        hint = [text for text in missing if "tools.snr_reference" in text]
        self.assertEqual(len(hint), 1)
        self.assertIn(f"python -m tools.snr_reference {self.PROFILE} ", hint[0])
        matching = self.texts({"rx_profile": self.PROFILE, "snr_reference": REFERENCE})
        self.assertFalse([text for text in matching if "tools.snr_reference" in text or "different profile" in text])
        other = self.texts({"rx_profile": "sx1262:sf8:bw62500:cr5", "snr_reference": REFERENCE})
        self.assertTrue([text for text in other if "different profile" in text])
        self.assertFalse([text for text in other if "tools.snr_reference" in text])
        # Before any request has reported a profile there is no label to name.
        self.assertFalse([text for text in self.texts({"snr_reference": None}) if "tools.snr_reference" in text])

    def test_the_replies_it_explains_are_the_ones_the_station_writes(self):
        shown = self.texts({"rx_profile": self.PROFILE, "snr_reference": None})
        for opening, obs in (("I hear you directly", Observation("direct", 0, 1.0, -90.0, self.PROFILE)),
                             ("I can't tell if I heard you or a repeater",
                              Observation("unknown", None, 1.0, -90.0, self.PROFILE))):
            self.assertIn(opening, shown)
            self.assertTrue(assess("LINK", obs, None).startswith(opening))
        self.assertIn("Your message came through N repeaters", shown)
        self.assertTrue(assess("LINK", Observation("relayed", 2, 1.0, -90.0, self.PROFILE), None)
                        .startswith("Your message came through 2 repeaters"))


if __name__ == "__main__":
    unittest.main()
