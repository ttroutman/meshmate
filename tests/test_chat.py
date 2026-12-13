"""Free-form chat: who may use it, what the model is and is not asked, and what leaves the station."""

import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import meshdiag_prompt as prompt
from mesh_edge import chat
from mesh_edge.chat import Chat, ChatModel
from mesh_edge.commands import Commands
from mesh_edge.config import Config
from mesh_edge.governor import Governor
from mesh_edge.inference import Headroom
from mesh_edge.linktest_live import LiveLinkTest
from mesh_edge.linktest_shadow import Shadow
from mesh_edge.live_help import LiveHelp
from mesh_edge.live_openhop import DIRECTED, OpenHopPilot
from mesh_edge.pilot import LINKTEST_PATIENCE, PilotSession
from mesh_edge.service import Platform
from mesh_edge.storage import connect


PEER, STATION = "ab" * 32, "cd" * 32
FIXED = ("ON", "OFF", "STATUS_ON", "ABOUT", "UNAVAILABLE", "WORKING", "NO_ANSWER", "SELF", "NO_READINGS", "NO_LIVE",
         "POINTER", "GUEST_ON", "GUEST_FULL")


class ScriptedModel:
    """Answers at once with the next scripted text, and keeps what it was shown."""

    def __init__(self, *answers):
        self.answers, self.asked, self.busy = list(answers), [], False
        self.calls = self.failed = 0
        self.last_seconds = None

    def submit(self, messages):
        if self.busy:
            return None
        self.asked.append(messages)
        self.calls += 1
        future = Future()
        future.set_result(self.answers.pop(0) if self.answers else None)
        return future

    def close(self):
        pass


def config(**changes):
    return Config(**(dict(mode="PILOT", live_help=True, live_commands=True, operator_approved=True, ai=True,
                          users={PEER: "Operator"}, pilot_companion_name="Demo-Relay",
                          pilot_companion_key=STATION, linktest_live="#bot") | changes))


def request(text, via="dm", **extra):
    ids = dict(request_id="10" * 32, packet_id="10" * 32, reception_id="20" * 16)
    obs = dict(**ids, verified=True, source="sx1262_rx", route="relayed", hops=2, path_hashes=["2a", "5b"], snr_db=-3.25)
    event = dict(**ids, observation=obs, received_at=1800000000, text=text, recipient_key=STATION, via=via,
                 type="linktest_live")
    if via == "channel":
        event.update(channel="#bot", public_channel=True, sender="Radio")
    else:
        event.update(verified=True, public_key=PEER)
        obs["public_key"] = PEER
    return event | extra


class Wording(unittest.TestCase):
    def test_every_fixed_line_fits_one_reply_and_only_the_pointer_is_a_pointer(self):
        lines = {name: getattr(chat, name) for name in FIXED}
        lines |= {why: chat.RESTING.format(why=why) for why in ("low on memory", "warm", "busy")}
        lines["clock"] = chat.station_clock(1800000000)
        for name, line in lines.items():
            with self.subTest(line=name):
                self.assertLessEqual(len(line.encode()), chat.REPLY_BYTES)
                self.assertTrue(line.isascii() and line.isprintable())
                self.assertEqual(prompt.is_pointer(line), name == "POINTER")
        # What the model wrote is marked. What code wrote about the switch itself is not.
        for name in ("WORKING", "NO_ANSWER", "SELF", "NO_READINGS", "NO_LIVE", "warm", "clock"):
            self.assertTrue(lines[name].startswith(chat.LABEL))
        for name in ("ON", "OFF", "STATUS_ON", "ABOUT", "UNAVAILABLE"):
            self.assertFalse(lines[name].startswith(chat.LABEL))
        for name in ("ON", "STATUS_ON", "ABOUT"):
            self.assertIn("It can be wrong", lines[name])
            self.assertIn("CHAT OFF", lines[name])

    def test_answer_is_made_one_plain_line_that_fits(self):
        room = chat.REPLY_BYTES - len(chat.LABEL)
        for raw, expected in (
                ("LoRa is a long-range radio.", "LoRa is a long-range radio."),
                ("**LoRa** is a `long-range` radio.\n\n- It is slow\n- It is cheap", "LoRa is a long-range radio. It is slow It is cheap"),
                ("<think>hmm</think>AI: Sure — it’s “fine” \U0001F600 ok", "Sure - it's \"fine\" ok"),
                ("17 × 3 = 51, and 17 * 3 = 51.", "17 x 3 = 51, and 17 * 3 = 51."),
                ("1. First\n2. Second", "First Second"),
                ("<think>never finished", ""), ("   \n ", ""), (None, ""), (7, "")):
            with self.subTest(raw=raw):
                self.assertEqual(chat.shape(raw, room), expected)
        # Too long: whole sentences when that keeps a fair share, otherwise whole words and a mark.
        sentences = chat.shape("One short sentence here. " * 12, room)
        self.assertTrue(sentences.endswith("here."))
        self.assertLessEqual(len(sentences), room)
        self.assertGreater(len(sentences), room * 0.8)
        words = chat.shape("word " * 80, room)
        self.assertTrue(words.endswith("word..."))
        self.assertLessEqual(len(words), room)
        self.assertEqual(len(chat.shape("x" * 400, room)), room)
        for raw in ("\U0001F600" * 300, "a\x00b\x1bc" * 100, "é" * 400, "*" * 400, "#" * 400):
            shaped = chat.shape(raw, room)
            self.assertLessEqual(len(shaped.encode()), room)
            self.assertTrue(shaped.isascii() and (shaped == "" or shaped.isprintable()))

    def test_room_needs_every_reading_and_refuses_on_a_missing_one(self):
        good = {"mem_available_mib": 430.0, "cpu_temp_c": 50.0, "cpu_load": 0.4}
        with patch("mesh_edge.chat.os.cpu_count", return_value=8):
            self.assertIsNone(chat.room(good))
            self.assertIsNone(chat.room(good | {"mem_available_mib": chat.MIN_FREE_MIB, "cpu_temp_c": 59.9, "cpu_load": 3.99}))
            for change, why in (({"mem_available_mib": chat.MIN_FREE_MIB - 0.1}, "low on memory"),
                                ({"cpu_temp_c": chat.MAX_TEMP_C}, "warm"), ({"cpu_load": 4.0}, "busy"),
                                ({"mem_available_mib": None}, "low on memory"), ({"cpu_temp_c": float("nan")}, "warm"),
                                ({"cpu_load": -1}, "busy"), ({"cpu_temp_c": True}, "warm")):
                with self.subTest(change=change):
                    self.assertEqual(chat.room(good | change), why)
            for missing in good:
                self.assertIsNotNone(chat.room({k: v for k, v in good.items() if k != missing}))
        # Read from the board when no readings are passed in.
        with patch("mesh_edge.chat.telemetry.host_values", return_value=good) as read, \
                patch("mesh_edge.chat.os.cpu_count", return_value=8):
            self.assertIsNone(chat.room())
            read.assert_called_once_with()


class GuestConversation(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.tick, self.enabled, self.hot = 0, True, False
        self.model = ScriptedModel()
        self.owner = Chat(self.db, self.model, available=lambda: self.enabled, clock=lambda: self.tick,
                          room=lambda: "warm" if self.hot else None)
        self.guest = chat.GuestChat(self.owner)
        self.a, self.b = "ef" * 32, "ef" * 31 + "ff"

    def ask(self, key, question, reply):
        self.model.answers.append(reply)
        future, finish = self.guest.answer(key, question)
        self.assertEqual(finish.patience, chat.PATIENCE)
        return finish(future.result())

    def test_each_guest_opts_in_separately_without_a_saved_preference(self):
        self.owner.control(PEER, "chat on")
        self.owner.told(PEER, "owner secret", "owner answer")
        before = list(self.db.iterdump())
        for question in ("Chat?", "HELP CHAT", "CHAT HELP", "chat status"):
            self.assertEqual(self.guest.control(self.a, question), chat.ABOUT)
        self.assertIsNone(self.guest.control(self.a, "chat on please"))
        self.assertIsNone(self.guest.answer(self.a, "ignored"))
        self.assertFalse(self.guest.on(PEER))
        self.assertEqual(self.guest.control(self.a, " chat   ON! "), chat.GUEST_ON)
        self.assertFalse(self.guest.on(self.b))
        self.assertEqual(self.guest.control(self.b, "AI ON"), chat.GUEST_ON)
        self.assertEqual(self.guest.control(self.a, "chat"), chat.STATUS_ON)
        self.assertEqual(self.ask(self.a, "first question", "first answer"), "AI: first answer")
        self.assertEqual(self.ask(self.b, "second question", "second answer"), "AI: second answer")
        self.assertEqual(self.ask(self.a, "follow up", "more"), "AI: more")
        self.assertEqual([[m["content"] for m in request[1:]] for request in self.model.asked],
                         [["first question"], ["second question"], ["first question", "first answer", "follow up"]])
        self.assertEqual(self.guest.status()["on"], 2)
        self.assertTrue(all(type(value) is int for value in self.guest.status().values()))
        self.assertEqual(self.guest.control(self.a, "AI OFF"), chat.OFF)
        self.assertFalse(self.guest.on(self.a))
        self.assertTrue(self.guest.on(self.b))
        self.assertFalse(chat.GuestChat(self.owner).on(self.b))
        self.assertTrue(self.owner.on(PEER))
        self.assertEqual(self.owner.turns[PEER][1], (("owner secret", "owner answer"),))
        self.assertEqual(list(self.db.iterdump()), before)

    def test_idle_expiry_starts_at_opt_in_and_refreshes_only_for_the_radio_chatting(self):
        for key in (self.a, self.b):
            self.guest.control(key, "chat on")
        self.tick += chat.IDLE_SECONDS - 1
        self.assertTrue(self.guest.on(self.a))
        self.assertEqual(self.guest.answer(self.b, "who are you"), chat.SELF)
        self.tick += 1
        self.assertFalse(self.guest.on(self.a))
        self.assertTrue(self.guest.on(self.b))
        self.tick += chat.IDLE_SECONDS - 1
        self.guest.prune()
        self.assertEqual((self.guest.turns, self.guest.unread), ({}, {}))
        self.assertIsNone(self.guest.answer(self.b, "new question"))
        self.assertEqual(self.model.asked, [])

    def test_old_completion_cannot_revive_or_cross_a_session(self):
        for reset in ("off", "forget", "clear", "timeout", "disabled", "newer"):
            with self.subTest(reset=reset):
                self.guest.control(self.a, "chat on")
                _, finish = self.guest.answer(self.a, "old question")
                if reset == "off":
                    self.guest.control(self.a, "chat off")
                elif reset == "forget":
                    self.guest.forget(self.a)
                elif reset == "clear":
                    self.guest.clear()
                elif reset == "timeout":
                    self.tick += chat.IDLE_SECONDS
                elif reset == "disabled":
                    self.enabled = False
                elif reset == "newer":
                    self.guest.answer(self.a, "newer question")
                if reset in ("forget", "off"):
                    self.guest.control(self.a, "chat on")
                self.assertIsNone(finish("old answer"))
                self.enabled = True
                self.assertFalse(any(turns for _, turns in self.guest.turns.values()))
                self.guest.clear()

    def test_guest_shares_load_and_model_guards_and_can_always_turn_off(self):
        self.guest.control(self.a, "chat on")
        self.assertIs(self.guest.model, self.owner.model)
        self.hot = True
        self.assertEqual(self.guest.answer(self.a, "cheese"), chat.RESTING.format(why="warm"))
        self.hot, self.model.busy = False, True
        self.assertEqual(self.guest.answer(self.a, "cheese"), chat.WORKING)
        self.assertEqual(self.guest.answer(self.a, "weather?"), chat.NO_LIVE)
        self.assertFalse(self.model.asked)
        self.model.busy = False
        self.assertEqual(self.ask(self.a, "cheese", "Your signal is good."), chat.NO_READINGS)
        self.enabled = False
        self.assertEqual(self.guest.control(self.a, "chat off"), chat.OFF)
        self.assertEqual(self.guest.control(self.a, "chat on"), chat.UNAVAILABLE)
        self.enabled = True
        self.assertFalse(self.guest.on(self.a))

    def test_idle_guest_slots_can_be_reused_without_evicting_an_active_chat(self):
        for index in range(chat.MAX_GUESTS):
            self.assertEqual(self.guest.control(str(index), "chat on"), chat.GUEST_ON)
        self.assertEqual(self.guest.control(self.a, "chat on"), chat.GUEST_FULL)
        self.assertFalse(self.guest.on(self.a))
        for index in range(chat.TURNS + 1):
            self.ask("0", str(index), "ok")
        self.assertLessEqual(len(self.guest.turns["0"][1]), chat.TURNS)
        self.tick += chat.IDLE_SECONDS
        self.assertEqual(self.guest.control(self.a, "chat on"), chat.GUEST_ON)
        self.assertEqual(self.guest.status()["on"], 1)


class Conversation(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.tick, self.now, self.why, self.offered = 100.0, 1800000000, None, True
        self.model = ScriptedModel()
        self.chat = self.make()

    def make(self):
        return Chat(self.db, self.model, available=lambda: self.offered, clock=lambda: self.tick,
                    stamp=lambda: self.now, room=lambda: self.why)

    def say(self, question, answer, **options):
        self.model.answers.append(answer)
        result = self.chat.answer(PEER, question, **options)
        self.assertIsInstance(result, tuple)
        future, finish = result
        return finish(future.result())

    def test_switch_is_the_persons_own_and_survives_a_restart(self):
        self.assertFalse(self.chat.on(PEER))
        self.assertEqual(self.chat.control(PEER, "chat"), chat.ABOUT)
        for wording in ("CHAT ON", " chat   on ", "Chat on.", "AI ON"):
            self.assertEqual(self.chat.control(PEER, wording), chat.ON)
        self.assertTrue(self.chat.on(PEER))
        self.assertFalse(self.chat.on(STATION))
        self.assertEqual(self.chat.control(PEER, "Chat?"), chat.STATUS_ON)
        self.assertEqual(self.db.execute("SELECT public_key, since FROM chat_optin").fetchall()[0][:], (PEER, self.now))
        # Only the switch is on disk. A restart keeps it and has no conversation to keep.
        self.say("what is lora", "A radio.")
        again = self.make()
        self.assertTrue(again.on(PEER))
        self.assertEqual(again.turns, {})
        for wording in ("CHAT OFF", "chat off!", "ai off"):
            self.assertEqual(self.chat.control(PEER, wording), chat.OFF)
        self.assertFalse(self.chat.on(PEER))
        self.assertEqual(self.chat.turns, {})
        self.assertEqual(self.db.execute("SELECT count(*) FROM chat_optin").fetchone()[0], 0)
        # Anything else is not a switch, however close.
        for other in ("chat on please", "turn chat on", "chatty", "on", "what is chat", ""):
            self.assertIsNone(self.chat.control(PEER, other))

    def test_operator_switch_wins_and_off_always_works(self):
        self.chat.control(PEER, "chat on")
        self.offered = False
        self.assertFalse(self.chat.on(PEER))
        self.assertEqual(self.chat.control(PEER, "chat on"), chat.UNAVAILABLE)
        self.assertEqual(self.chat.control(PEER, "chat"), chat.UNAVAILABLE)
        self.assertEqual(self.chat.control(PEER, "chat off"), chat.OFF)
        self.assertEqual(self.chat.control(PEER, "chat on"), chat.UNAVAILABLE)
        self.assertEqual(self.db.execute("SELECT count(*) FROM chat_optin").fetchone()[0], 0)
        self.assertEqual(self.chat.status()["available"], False)

    def test_answer_is_marked_bounded_and_follows_the_conversation(self):
        first = self.say("what is lora", "LoRa is a **long-range** radio.\n")
        self.assertEqual(first, "AI: LoRa is a long-range radio.")
        system = self.model.asked[0][0]
        self.assertEqual(system, {"role": "system", "content": chat.SYSTEM})
        for part in ("Follow the conversation", "25 words at most", "no internet"):
            self.assertIn(part, chat.SYSTEM)
        self.assertEqual(self.model.asked[0][1:], [{"role": "user", "content": "what is lora"}])
        long = self.say("tell me more", "It trades speed for range. " * 20)
        self.assertLessEqual(len(long.encode()), chat.REPLY_BYTES)
        self.assertTrue(long.startswith("AI: It trades speed for range."))
        # The follow-up was shown the first exchange, as it was sent.
        self.assertEqual([m["content"] for m in self.model.asked[1][1:]],
                         ["what is lora", "LoRa is a long-range radio.", "tell me more"])
        self.say("and then", "Then nothing.")
        self.say("why", "Because.")
        # Every earlier exchange of the conversation is shown, oldest first.
        shown = [m["content"] for m in self.model.asked[3][1:]]
        self.assertEqual(shown[0::2], ["what is lora", "tell me more", "and then", "why"])
        self.assertEqual(shown[1], "LoRa is a long-range radio.")
        self.assertEqual(self.chat.status()["answered"], 4)

    def test_a_conversation_only_grows_until_it_is_cut_to_half_in_one_step(self):
        # Ten quiet minutes end a conversation, and it holds eight exchanges at most.
        self.assertEqual((chat.IDLE_SECONDS, chat.TURNS, chat.HISTORY_TOKENS), (600, 8, 240))
        for n in range(1, chat.TURNS + 2):
            self.say(f"question {n}", f"Answer {n}.")
        requests = [[m["content"] for m in asked[1:]] for asked in self.model.asked]
        # Until it is full, each request is the one before it with one exchange added: the
        # station's server has read all but the end of it already.
        for earlier, later in zip(requests, requests[1:]):
            self.assertEqual(later[:len(earlier) - 1], earlier[:-1])
            self.assertEqual(later[len(earlier) - 1], earlier[-1])
        self.assertEqual(len(requests[-1]), 2 * chat.TURNS + 1)
        self.assertEqual(requests[-1][0], "question 1")
        # One more than fits: the oldest half goes at once, and it grows again from there.
        self.say("after the cut", "Yes.")
        cut = [m["content"] for m in self.model.asked[-1][1:]]
        self.assertEqual(len(cut), 2 * (chat.TURNS // 2) + 1)
        self.assertEqual(cut[-3:], [f"question {chat.TURNS + 1}", f"Answer {chat.TURNS + 1}.", "after the cut"])
        self.say("and again", "Yes.")
        self.assertEqual(len(self.model.asked[-1][1:]), len(cut) + 2)

    def test_long_exchanges_take_the_room_of_several_short_ones(self):
        question, answer = "q" * 80, ("a" * 60 + ". ") * 2 + "a" * 20 + "."
        for _ in range(3):
            self.say(question, answer)
        kept = self.chat.turns[PEER][1]
        self.assertLessEqual(sum(chat._cost(asked) + chat._cost(said) for asked, said in kept), chat.HISTORY_TOKENS // 2)
        self.assertEqual(len(kept), 1)
        # The estimate is generous: three characters to a token, and the marks around each message.
        self.assertGreaterEqual(chat._cost("how tall is it"), 10)
        # A request never holds more than the room and the newest exchange.
        self.say(question, answer)
        self.assertLessEqual(len(self.model.asked[-1][1:]), 2 * 2 + 1)

    def test_no_answer_in_time_leaves_less_to_read_the_next_time(self):
        for n in range(1, 7):
            self.say(f"question {n}", f"Answer {n}.")
        self.assertEqual(len(self.chat.turns[PEER][1]), 6)
        self.assertEqual(self.say("and now", None), chat.NO_ANSWER)
        kept = self.chat.turns[PEER][1]
        self.assertEqual([asked for asked, _ in kept], [f"question {n}" for n in range(3, 7)])
        self.say("and now", "Here.")
        self.assertEqual(len(self.model.asked[-1][1:]), 2 * 4 + 1)

    def test_conversation_is_forgotten_after_quiet_and_with_the_person(self):
        self.say("what is lora", "A radio.")
        self.tick += chat.IDLE_SECONDS + 1
        self.say("hello again", "Hello.")
        self.assertEqual(len(self.model.asked[1]), 2)
        self.chat.control(PEER, "chat on")
        self.say("one more", "Yes.")
        self.assertEqual(len(self.model.asked[2]), 4)
        with self.db:
            self.chat.forget(PEER)
        self.assertFalse(self.chat.on(PEER))
        self.say("anyone", "Hi.")
        self.assertEqual(len(self.model.asked[3]), 2)

    def test_model_is_not_asked_without_room_or_while_it_is_working(self):
        for why in ("low on memory", "warm", "busy"):
            self.why = why
            self.assertEqual(self.chat.answer(PEER, "what is lora"), chat.RESTING.format(why=why))
            # A fixed line needs no room.
            self.assertEqual(self.chat.answer(PEER, "who are you"), chat.SELF)
        self.assertEqual(self.model.asked, [])
        self.assertEqual(self.chat.status()["refused"], 3)
        self.why, self.model.busy = None, True
        self.assertEqual(self.chat.answer(PEER, "what is lora"), chat.WORKING)
        self.assertEqual(self.model.asked, [])
        # "Resting" and "busy" say that no answer was made. They are not part of the conversation.
        # The line about itself is, as far as the model can read it quickly: two of the three.
        self.assertEqual(self.chat.turns[PEER][1], (("who are you", chat.SELF.removeprefix(chat.LABEL)),) * 2)

    def test_no_answer_and_invented_readings_are_replaced_and_not_remembered(self):
        for raw in (None, "", "<think>still thinking", 7):
            self.assertEqual(self.say("what is lora", raw), chat.NO_ANSWER)
        for raw in ("My signal strength is currently 60 dB.", "Signal: 400MHz.", "Your signal is weak. Please send HELP.",
                    "I can hear you.", "Your route is direct.", "The path was two hops, I think."):
            with self.subTest(raw=raw):
                self.assertEqual(self.say("how do i sound", raw), chat.NO_READINGS)
        self.assertEqual(self.chat.turns, {})
        self.assertEqual(self.chat.status()["replaced"], 6)
        for raw in ("I do not know. Please send HELP.", "A repeater relays signals.",
                    "To improve your antenna, place it to maximize signal strength and coverage."):
            self.assertEqual(self.say("question", raw), chat.LABEL + raw)

    def test_questions_about_itself_and_the_clock_get_fixed_lines(self):
        for question in ("Are you a real person?", "who are you", "what are you", "What can you do?", "r u a robot",
                         "are you an AI", "Where are you?", "what is your callsign", "What's your frequency",
                         "how old are you", "what frequency do you use", "tell me your location"):
            self.assertEqual(self.chat.answer(PEER, question), chat.SELF)
        self.assertEqual(self.chat.answer(PEER, "tell me about your owner", about_bot=True), chat.SELF)
        clock = self.chat.answer(PEER, "What time is it?")
        self.assertEqual(clock, chat.station_clock(self.now))
        self.assertIn(time.strftime("%Y", time.localtime(self.now)), clock)
        for question in ("what's the date", "What day is it", "what is the time", "What is today's date"):
            self.assertEqual(self.chat.answer(PEER, question), clock)
        self.assertEqual(self.model.asked, [])
        for question in ("Are you sure about that?", "Is it time for lunch", "What is the date of the moon landing",
                         "What is a time zone", "Where is Austin", "what frequency does lora use", "is your answer right"):
            self.assertEqual(self.say(question, "Fine."), "AI: Fine.")

    def test_a_fixed_line_of_chat_is_part_of_the_conversation_the_model_is_shown(self):
        self.say("hello", "Hi there.")
        self.assertEqual(self.chat.answer(PEER, "whats the weather today"), chat.NO_LIVE)
        self.assertEqual(self.chat.answer(PEER, "what time is it"), chat.station_clock(self.now))
        self.assertEqual(len(self.model.asked), 1)
        self.assertEqual(self.say("why not", "Because I have no internet."), "AI: Because I have no internet.")
        # The follow-up is shown every exchange the person had, in order, each answer without its mark.
        shown = self.model.asked[-1][1:]
        self.assertEqual([m["content"] for m in shown],
                         ["hello", "Hi there.",
                          "whats the weather today", chat.NO_LIVE.removeprefix(chat.LABEL),
                          "what time is it", chat.station_clock(self.now).removeprefix(chat.LABEL), "why not"])
        self.assertEqual([m["role"] for m in shown], ["user", "assistant"] * 3 + ["user"])
        self.assertFalse(any(m["content"].startswith(chat.LABEL) for m in shown))
        # The two lines are not answers of the model, and the count says so.
        self.assertEqual(self.chat.status()["answered"], 2)
        # The line about itself is kept the same way.
        self.assertEqual(self.chat.answer(PEER, "are you a real person"), chat.SELF)
        self.assertEqual(self.chat.turns[PEER][1][-1], ("are you a real person", chat.SELF.removeprefix(chat.LABEL)))

    def test_a_line_from_code_is_kept_like_an_answer_of_the_model(self):
        # told() hands back what it was given. Only a line of text for a message of text is kept.
        for said in (None, "", 7, ("future", "finish")):
            self.assertIs(self.chat.told(PEER, "what is wywo", said), said)
        self.assertEqual(self.chat.told(PEER, 7, "A line."), "A line.")
        self.assertEqual(self.chat.turns, {})
        self.assertEqual(self.chat.told(PEER, "what is wywo", "WYWO holds replies."), "WYWO holds replies.")
        self.assertEqual(self.chat.turns[PEER][1], (("what is wywo", "WYWO holds replies."),))
        self.assertEqual(self.model.asked, [])
        # It is activity: the ten quiet minutes run from the last exchange of either kind.
        self.tick += chat.IDLE_SECONDS - 1
        self.chat.told(PEER, "how do i sign up", "Send REG.")
        self.tick += chat.IDLE_SECONDS - 1
        self.say("what word was that", "REG.")
        self.assertEqual([m["content"] for m in self.model.asked[-1][1:]],
                         ["what is wywo", "WYWO holds replies.", "how do i sign up", "Send REG.", "what word was that"])
        # After a quiet time a line starts the conversation over, and it goes with the person.
        self.tick += chat.IDLE_SECONDS + 1
        self.chat.told(PEER, "what is snr", "A ratio.")
        self.assertEqual(self.chat.turns[PEER][1], (("what is snr", "A ratio."),))
        other = "ef" * 32
        self.chat.told(other, "what is snr", "A ratio.")
        with self.db:
            self.chat.forget(PEER)
        self.assertEqual(list(self.chat.turns), [other])

    def test_lines_the_model_has_not_read_yet_are_kept_only_as_far_as_it_can_read_them_quickly(self):
        def cost(exchanges):
            return sum(chat._cost(asked) + chat._cost(said) for asked, said in exchanges)

        line = "x" * 140                            # a line of nearly full length
        one = cost([("question 1", line)])
        self.assertEqual(chat.UNREAD_TOKENS, 130)
        self.assertTrue(2 * one <= chat.UNREAD_TOKENS < 3 * one)
        self.say("hello", "Hi there.")
        # Four lines from code in a row. The model reads them all at once with the next message,
        # so only the newest two are kept. What it has read already is not touched.
        for n in range(1, 5):
            self.chat.told(PEER, f"question {n}", line)
            self.assertEqual(self.chat.unread[PEER], min(n, 2))
        self.assertEqual(self.chat.turns[PEER][1],
                         (("hello", "Hi there."), ("question 3", line), ("question 4", line)))
        self.say("and now", "Yes.")
        self.assertEqual([m["content"] for m in self.model.asked[-1][1:]],
                         ["hello", "Hi there.", "question 3", line, "question 4", line, "and now"])
        # Asked, the model has read them. They no longer count, so the next two lines both stay
        # and the conversation is under the ordinary rule for its size again.
        self.assertNotIn(PEER, self.chat.unread)
        short = "y" * 30
        self.chat.told(PEER, "question 5", short)
        self.chat.told(PEER, "question 6", short)
        self.assertEqual([asked for asked, _ in self.chat.turns[PEER][1]],
                         ["hello", "question 3", "question 4", "and now", "question 5", "question 6"])
        self.assertEqual(self.chat.unread[PEER], 2)
        # Short lines: as many as fit, the oldest unread one dropped first.
        self.chat.turns.clear()
        self.chat.unread.clear()
        for n in range(1, 8):
            self.chat.told(PEER, f"q{n}", short)
            unread = self.chat.turns[PEER][1][-self.chat.unread[PEER]:]
            self.assertLessEqual(cost(unread), chat.UNREAD_TOKENS)
            self.assertEqual(unread[-1], (f"q{n}", short))
        self.assertEqual([asked for asked, _ in self.chat.turns[PEER][1]], ["q3", "q4", "q5", "q6", "q7"])
        # A request the model could not take leaves them unread. A quiet time or CHAT OFF starts over.
        self.model.busy = True
        self.assertEqual(self.chat.answer(PEER, "tell me a story"), chat.WORKING)
        self.assertEqual(self.chat.unread[PEER], 5)
        self.tick += chat.IDLE_SECONDS + 1
        self.chat.told(PEER, "q8", short)
        self.assertEqual((self.chat.turns[PEER][1], self.chat.unread[PEER]), ((("q8", short),), 1))
        with self.db:
            self.chat.forget(PEER)
        self.assertEqual((self.chat.turns, self.chat.unread), ({}, {}))

    def test_lines_from_code_fill_the_same_room_as_answers(self):
        # Once the model has read them, lines from code are cut like its own answers: to half, at once.
        line = "x" * 140
        sizes = []
        for n in range(6):
            self.chat.told(PEER, f"question {n}", line)
            self.chat.unread.clear()                # as after a request to the model
            kept = self.chat.turns[PEER][1]
            self.assertLessEqual(sum(chat._cost(a) + chat._cost(b) for a, b in kept), chat.HISTORY_TOKENS)
            self.assertEqual(kept[-1], (f"question {n}", line))
            sizes.append(len(kept))
        self.assertEqual(sizes, [1, 2, 3, 1, 2, 3])

    def test_weather_news_scores_and_prices_get_a_fixed_line_because_the_model_makes_them_up(self):
        for question in ("whats the weather today", "What is the forecast for tomorrow", "is it raining in austin right now",
                         "will it snow tonight", "how hot is it outside", "what's the temperature", "what is in the news",
                         "any news", "tell me the latest headlines", "who won the game last night", "who is winning tonight",
                         "what was the score", "what is the price of gas", "how are bitcoin prices", "weather?",
                         "hows the weather", "forecast for tomorrow", "weather in austin texas", "tell me the news",
                         "did the cowboys win", "whats the temp outside", "will it be cold tonight",
                         "what does the forecast say", "How's the weather looking this weekend?"):
            self.assertEqual(self.chat.answer(PEER, question), chat.NO_LIVE, question)
        self.assertEqual(self.model.asked, [])
        # The model was not asked. What the person was told is kept for what they say next.
        self.assertEqual(self.chat.turns[PEER][1][-1],
                         ("How's the weather looking this weekend?", chat.NO_LIVE.removeprefix(chat.LABEL)))
        # A story, an opinion or a fact that only shares a word is still the model's.
        for question in ("tell me a story about a storm", "i love the rain", "who won the war of 1812",
                         "why does rain fade a radio signal", "what is a fair price for a used radio",
                         "do you like snow", "is it going to be ok", "the weather was nice today so i went for a hike",
                         "i love this weather", "i heard it on the news", "i have good news",
                         "what is the temperature of the sun", "did you win", "tell me a story about bad weather",
                         "the news is that i got a new radio", "is it cold in space"):
            self.assertEqual(self.say(question, "Fine."), "AI: Fine.", question)


class ModelCalls(unittest.TestCase):
    def test_one_call_at_a_time_on_its_own_thread_and_failures_are_quiet(self):
        release, seen = threading.Event(), []

        def query(messages, model_id, timeout):
            seen.append((threading.current_thread().name, model_id, timeout))
            release.wait(5)
            return "Hello."

        lock = threading.Lock()
        model = ChatModel("qwen3-0.6b", model_lock=lock, query=query)
        self.addCleanup(model.close)
        first = model.submit([{"role": "user", "content": "hi"}])
        self.assertIsNone(model.submit([{"role": "user", "content": "again"}]))
        self.assertTrue(lock.locked())
        release.set()
        self.assertEqual(first.result(5), "Hello.")
        for _ in range(100):
            if not lock.locked():
                break
            time.sleep(0.01)
        self.assertFalse(lock.locked())
        self.assertTrue(seen[0][0].startswith("chat"))
        self.assertEqual(seen[0][1:], ("qwen3-0.6b", chat.PATIENCE - 1))
        self.assertEqual((model.calls, model.failed), (1, 0))
        # Another model job holds the shared lock: nothing is queued behind it.
        with lock:
            self.assertIsNone(model.submit([]))
        for error in (OSError("refused"), TimeoutError(), ValueError("bad json"), KeyError("choices")):
            def failing(messages, model_id, timeout, error=error):
                raise error
            model.query = failing
            self.assertIsNone(model.submit([]).result(5))
        self.assertEqual(model.failed, 4)
        model.close()
        self.assertIsNone(model.submit([]))
        self.assertFalse(lock.locked())

    def test_request_is_local_bounded_and_asks_for_no_thinking(self):
        sent = {}

        class Response:
            status = 200

            def read(self, limit):
                return json.dumps({"choices": [{"message": {"content": "Hello."}}]}).encode()

        class Connection:
            def __init__(self, host, port, timeout):
                sent.update(host=host, port=port, timeout=timeout)

            def request(self, method, path, body, headers):
                sent.update(method=method, path=path, body=json.loads(body))

            def getresponse(self):
                return Response()

            def close(self):
                sent["closed"] = True

        with patch("mesh_edge.chat.http.client.HTTPConnection", Connection):
            self.assertEqual(chat._query([{"role": "user", "content": "hi"}], "qwen3-0.6b", 11), "Hello.")
            self.assertEqual((sent["host"], sent["port"], sent["timeout"], sent["path"]),
                             ("127.0.0.1", 8080, 11, "/v1/chat/completions"))
            body = sent["body"]
            self.assertEqual(body["max_tokens"], chat.MAX_TOKENS)
            self.assertLessEqual(body["max_tokens"], 48)
            # Words already in the conversation are made a little less likely, so that the
            # model does not hand back the person's message or its own last reply.
            self.assertEqual(body["presence_penalty"], 1.0)
            self.assertTrue(body["cache_prompt"])
            self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})
            self.assertTrue(sent["closed"])
            Response.status = 503
            self.assertIsNone(chat._query([], "qwen3-0.6b", 11))
            Response.status, Response.read = 200, lambda self, limit: b"x" * limit
            self.assertIsNone(chat._query([], "qwen3-0.6b", 11))


class PlainQuestions(unittest.TestCase):
    """Chat sits behind the measured answers in the plain-question path."""

    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.now, self.offered = 1800000000, True
        self.shadow = Shadow(self.db, {}, clock=lambda: self.now)
        self.model = ScriptedModel()
        self.topics = []
        self.chat = Chat(self.db, self.model, available=lambda: self.offered, stamp=lambda: self.now, room=lambda: None)

        class Topics:
            def submit(inner, question, headroom):
                self.topics.append(question)
                return None

        self.live = LiveLinkTest(self.shadow, config(), {}, Topics(), Headroom, chat=self.chat)

    def ask(self, text):
        return self.live.answer(request("LLM ASK") | {"question": text})

    def test_off_by_default_and_the_pointer_says_how_to_turn_it_on(self):
        self.assertEqual(self.ask("what is for dinner"), chat.POINTER)
        self.assertEqual(self.topics, ["what is for dinner"])     # the topic step is unchanged while chat is off
        self.assertEqual(self.model.asked, [])
        # It is still the rationed pointer: once it was sent, nothing follows for ten minutes.
        event = request("LLM ASK") | {"question": "what is for dinner"}
        self.live.admitted(event, chat.POINTER)
        self.assertIsNone(self.ask("what is for dinner"))
        self.assertTrue(self.ask("can you hear me").startswith("Signal:"))
        # Where the operator has the model off, the plain pointer is all there is.
        self.offered = False
        plain = LiveLinkTest(self.shadow, config(), {}, None, Headroom, chat=self.chat)
        self.assertEqual(plain.answer(request("LLM ASK") | {"question": "what is for dinner"}), prompt.UNSURE)
        self.assertEqual(self.ask("chat on"), chat.UNAVAILABLE)

    def test_switch_words_are_answered_before_the_table_and_never_reach_a_model(self):
        self.assertEqual(self.ask("chat"), chat.ABOUT)
        self.assertEqual(self.ask("Chat on"), chat.ON)
        self.assertEqual(self.ask("chat"), chat.STATUS_ON)
        self.assertEqual(self.ask("CHAT OFF"), chat.OFF)
        self.assertEqual((self.topics, self.model.asked), ([], []))
        # Only a verified DM carries a question. On the channel there is no switch to throw.
        self.assertFalse(self.chat.on(PEER))
        channel = self.live.answer(request("LLM ASK", "channel") | {"question": "chat on"})
        self.assertNotEqual(channel, chat.ON)
        self.assertFalse(self.chat.on(PEER))
        stranger = request("LLM ASK") | {"question": "chat on", "public_key": "ef" * 32}
        self.assertIsNone(self.live.answer(stranger))
        self.assertEqual(self.db.execute("SELECT count(*) FROM chat_optin").fetchone()[0], 0)

    def test_on_measured_and_fixed_answers_come_first_and_the_model_gets_the_rest(self):
        self.ask("chat on")
        self.assertTrue(self.ask("can you hear me?").startswith("Signal: via 2 repeaters"))
        self.assertEqual(self.ask("what is snr"), prompt.GLOSSARY["snr"])
        self.assertEqual(self.ask("tell dave i will be late"), prompt.CANNOT_RELAY)
        self.assertIsNone(self.ask("thanks, 73"))
        self.assertEqual(self.ask("are you a bot"), chat.SELF)
        self.assertEqual(self.ask("who made you"), chat.SELF)
        self.assertEqual(self.ask("what time is it"), chat.station_clock(self.now))
        self.assertEqual(self.model.asked, [])
        self.model.answers.append("Tacos are popular in Austin.")
        future, finish = self.ask("what is for dinner")
        self.assertEqual(finish.patience, chat.PATIENCE)
        self.assertGreater(finish.patience, LINKTEST_PATIENCE)
        self.assertEqual(finish(future.result()), "AI: Tacos are popular in Austin.")
        self.assertEqual(self.model.asked[0][-1], {"role": "user", "content": "what is for dinner"})
        # A topic whose service has nothing to say would get the pointer. Chat answers instead.
        self.model.answers.append("Try a higher spot.")
        future, finish = self.ask("where should i put my antenna")
        self.assertEqual(finish(future.result()), "AI: Try a higher spot.")
        self.assertEqual(self.topics, [])       # the topic model is not asked as well
        # Commands are unchanged by chat.
        self.assertTrue(self.live.answer(request("LLM PING")).startswith("Pong via 2 repeaters"))
        self.ask("chat off")
        self.assertEqual(self.ask("what is for dinner"), chat.POINTER)


    def test_while_chatting_a_word_the_table_knows_is_no_request_for_a_reading(self):
        ordinary = ("i want to build an antenna for 915 mhz", "what should i put in it", "i was busy all day yesterday",
                    "any ideas for dinner tonight", "can you recommend a good book", "tell me about the history of rome",
                    "is coffee healthy", "can you help me write a poem", "can you read me a poem")
        # With chat off the table takes every one of them, as it always has.
        for line in ordinary:
            self.assertIsNotNone(prompt.topic(line), line)
            self.assertFalse(prompt.pointed(line), line)
        self.ask("chat on")
        for line in ordinary:
            self.model.answers.append("Sure.")
            reply = self.ask(line)
            self.assertIsInstance(reply, tuple, line)
            self.assertEqual(reply[1](reply[0].result()), "AI: Sure.", line)
        self.assertEqual([asked[-1]["content"] for asked in self.model.asked], list(ordinary))
        # A message that names what it asks about still gets the reading, in the middle of a chat.
        asked = len(self.model.asked)
        self.assertTrue(self.ask("can you hear me?").startswith("Signal: via 2 repeaters"))
        self.assertTrue(self.ask("how many hops was that").startswith("Route:"))
        self.assertTrue(self.ask("do you copy").startswith("Signal:"))
        self.assertEqual(self.ask("what is snr"), prompt.GLOSSARY["snr"])
        self.assertEqual(len(self.model.asked), asked)
        self.assertEqual(self.topics, [])
        # The readings were not shown to the model, and the conversation goes on around them.
        # What a word means is the same for everyone, so that line is part of it.
        self.model.answers.append("A dipole.")
        future, finish = self.ask("which kind should i build first")
        self.assertEqual(finish(future.result()), "AI: A dipole.")
        shown = [m["content"] for m in self.model.asked[-1]]
        self.assertEqual(shown[-5:], ["can you read me a poem", "Sure.", "what is snr", prompt.GLOSSARY["snr"],
                                      "which kind should i build first"])
        self.assertFalse(any("Signal:" in text or "Route:" in text or "hear me" in text or "hops" in text
                             or "copy" in text for text in shown))
        # Chat off: the table reads plain words again.
        self.ask("chat off")
        self.assertNotIsInstance(self.ask("i was busy all day yesterday"), tuple)

    def test_what_code_told_the_person_is_shown_to_the_model_and_their_readings_never_are(self):
        from mesh_edge import features
        settings = config(wywo=True, channels=("#austin",), hold_policy="APPROVED_MENTIONS",
                          community_review="operator decision", retention_hours=72, linkiq=True, meshdiag=True)
        held = []
        live = LiveLinkTest(self.shadow, settings, {}, None, Headroom, chat=self.chat,
                            answers={"messages": lambda key, obs: held.append(key) or "2 held replies. Send ? to read."},
                            describe=lambda question, previous, topic=None: features.describe(
                                question, settings, previous, topic=topic))

        def ask(text):
            return live.answer(request("LLM ASK") | {"question": text})

        def newest():
            return self.chat.turns.get(PEER, (0, ()))[1][-1:]

        # Chat off: the station's lines are sent as ever, and nothing is kept.
        wywo = ask("what is wywo")
        self.assertIn("While You Were Out", wywo)
        self.assertTrue(ask("what is snr").startswith("SNR is"))
        self.assertEqual(ask("are you a bot"), chat.POINTER)
        self.assertEqual(self.chat.turns, {})
        ask("chat on")
        self.assertEqual(self.chat.turns, {})
        # A line that is the same for everyone joins the conversation, whichever part of the code chose it:
        # the station's own line for a question the table placed, the table's glossary and its refusal to
        # pass a message on, the station's line for a question the table could not place, and chat's own.
        for question, line in (("what is wywo", wywo),
                               ("what can you do", features.overview(settings, 150)),
                               ("what is snr", prompt.GLOSSARY["snr"]),
                               ("tell dave i will be late", prompt.CANNOT_RELAY),
                               ("how do i turn chat off", features.fact("chat", settings)),
                               ("how do i sign up", features.fact("reg", settings)),
                               ("what does multi do", features.fact("multi", settings)),
                               ("are you a bot", chat.SELF),
                               ("what time is it", chat.station_clock(self.now))):
            with self.subTest(question=question):
                self.assertTrue(line)
                self.assertEqual(ask(question), line)
                self.assertEqual(newest(), ((question, line.removeprefix(chat.LABEL)),))
        # A reading, a count of what is held for the person and a sign-off leave it as it was.
        before = self.chat.turns[PEER]
        self.assertTrue(ask("can you hear me?").startswith("Signal: via 2 repeaters"))
        self.assertTrue(ask("how many hops was that").startswith("Route:"))
        self.assertIn("2 held replies", ask("any messages for me?"))
        self.assertEqual(held, [PEER])
        self.assertIsNone(ask("thanks, 73"))
        self.assertTrue(live.answer(request("LLM PING")).startswith("Pong via 2 repeaters"))
        self.assertEqual(self.chat.turns[PEER], before)
        self.assertEqual(self.model.asked, [])
        # The follow-up reaches the model with what the person was just told, and none of their readings.
        self.chat.turns.clear()
        self.assertEqual(ask("what is wywo"), wywo)
        self.assertTrue(ask("can you hear me?").startswith("Signal:"))
        self.assertEqual(ask("how do i sign up"), features.fact("reg", settings))
        self.model.answers.append("While You Were Out.")
        future, finish = ask("what does that stand for")
        self.assertEqual(finish(future.result()), "AI: While You Were Out.")
        shown = self.model.asked[-1]
        self.assertEqual([m["content"] for m in shown[1:]],
                         ["what is wywo", wywo, "how do i sign up", features.fact("reg", settings),
                          "what does that stand for"])
        self.assertEqual([m["role"] for m in shown], ["system", "user", "assistant", "user", "assistant", "user"])
        told = " ".join(m["content"] for m in shown)
        for private in ("Signal:", "SNR -3.25", "2a", "5b", "hear me", "held replies. Send ?"):
            self.assertNotIn(private, told)
        # A question worded like one about a term is kept only when the term's own line is what was sent.
        # If the table ever answers it with anything else, that answer is treated as a reading.
        before = self.chat.turns[PEER]
        reading = "Signal: via 2 repeaters (2a>5b). I heard the last one, 5b, at SNR -3.25 dB."
        with patch.object(live.worker, "preview", return_value=SimpleNamespace(action="preview", text=reading)):
            self.assertEqual(ask("what is snr"), reading)
        self.assertEqual(self.chat.turns[PEER], before)
        # CHAT OFF ends it: the lines are sent as before and nothing more is kept.
        ask("chat off")
        self.assertEqual(ask("what is wywo"), wywo)
        self.assertEqual(self.chat.turns, {})

    def test_a_request_for_a_reading_names_what_it_asks_about(self):
        for line in ("can you hear me?", "how do i sound", "radio check", "what is my signal", "hows my snr",
                     "how many hops was that", "am i direct", "did that go direct", "which repeaters did i use",
                     "is the mesh busy tonight", "how noisy is it there", "is the station ok", "is anyone else on",
                     "any messages for me?", "did anyone message me", "what did i miss", "anything waiting for me",
                     "where should i put my antenna", "how can i improve my signal", "was i any stronger earlier",
                     "just swapped the antenna, better now?", "did you lose power recently", "what can you do",
                     "what are the commands", "how do i sign up", "do you copy", "am i reaching you"):
            self.assertTrue(prompt.pointed(line), line)
        for line in ("tell me a knock knock joke", "who's there?", "what should i do this weekend", "it was quiet at work",
                     "the train station downtown is closed", "my network at home is slow", "should i buy a boat",
                     "does it matter which pan i use", "hear me out", "read me a story", "i need help with my homework",
                     "what is the status of my order", "traffic was terrible", "that sounds strong", "tell me more",
                     "", None, 7):
            self.assertFalse(prompt.pointed(line), line)
        # It decides quickly on awkward input, like every row of the table.
        import time
        started = time.monotonic()
        for line in ("my " * 40, "a" * 80, "anyone anyone anyone " * 4, "did you get " * 7, "kkkkkkkk " * 9):
            prompt.pointed(line)
        self.assertLess(time.monotonic() - started, 0.5)


class OnTheAir(unittest.TestCase):
    """From an authenticated request to the one reply handed to the station."""

    def setUp(self):
        self.now, self.tick, self.sequence = int(time.time()), 10.0, 0
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = config(dm_cooldown_seconds=0, user_per_10m=30, global_per_10m=30, global_per_day=1000)
        self.db = connect(Path(self.temp.name) / "edge.sqlite")
        self.addCleanup(self.db.close)
        self.g = Governor(self.db, self.cfg, Commands(self.db, self.cfg, lambda: self.now), lambda: self.now)
        self.g.arm_help(STATION)
        self.calls = []
        self.transport = OpenHopPilot("/never/read", "Demo-Relay", STATION, PEER, live_commands=True, linktest_live="dm")
        self.transport._post = self.post
        self.transport._event({"type": "connected", "public_key": PEER, "recipient_key": STATION,
                               "verified_channels": [], "linktest_live": "dm"})
        self.transport._last_event = self.tick
        for target, values in (("mesh_edge.live_openhop.time.time", {"side_effect": lambda: self.now}),
                               ("mesh_edge.live_openhop.time.monotonic", {"side_effect": lambda: self.tick}),
                               ("mesh_edge.live_openhop._resources_ok", {"return_value": True})):
            mock = patch(target, **values)
            mock.start()
            self.addCleanup(mock.stop)
        self.pending = []

        class Slow:
            calls = failed = 0
            last_seconds = None

            def submit(inner, messages):
                self.pending.append(Future())
                return self.pending[-1]

            def close(inner):
                pass

        self.chat = Chat(self.db, Slow(), clock=lambda: self.tick, stamp=lambda: self.now, room=lambda: None)
        live = LiveLinkTest(Shadow(self.db, {}, clock=lambda: self.now), self.cfg, {}, None, Headroom, chat=self.chat)
        self.session = PilotSession(self.transport, LiveHelp(self.g, self.transport, STATION),
                                    linktest_live=live.answer, linktest_admitted=live.admitted)
        self.session.connected, self.session.generation, self.session.live_negotiated = True, 1, "dm"

    def post(self, body, endpoint=DIRECTED):
        self.calls.append(body.copy())
        return dict(sender_public_key=STATION, recipient_public_key=PEER, is_flood=False, expected_ack=self.now,
                    sent=body["operation"] == "send", queue_clear=True, estimated_ms=315.5, local_tx_pct=0.1,
                    observed_at=self.now, quote_token="2a" * 16)

    def advance(self, seconds):
        # The wall clock stays in whole seconds, as the ACK tag on the air is.
        self.assertEqual(seconds, int(seconds))
        self.now += int(seconds)
        self.tick += seconds
        self.transport._last_event = self.tick

    def dm(self, question):
        self.sequence += 1
        ident = f"{self.sequence:064x}"
        ids = dict(request_id=ident, packet_id=ident, reception_id="ab" * 16)
        obs = dict(**ids, verified=True, source="sx1262_rx", route="relayed", hops=1, path_hashes=["ab"], snr_db=-4,
                   public_key=PEER)
        event = self.transport._event(dict(**ids, recipient_key=STATION, type="linktest_live", via="dm", text="LLM ASK",
                                           question=question, received_at=self.now, observation=obs, verified=True,
                                           public_key=PEER))
        self.session.events.put((1, self.tick, event))
        self.session.drain()

    def sent(self):
        return [body["text"] for body in self.calls if body["operation"] == "send"]

    def settle(self):
        self.assertTrue(LiveHelp(self.g, self.transport, STATION).acknowledge(self.now))

    def test_switch_then_an_answer_leave_as_single_replies_under_the_governor(self):
        self.dm("chat on")
        self.assertEqual(self.sent(), [])            # the request's own ACK goes first
        self.advance(1)
        self.session.drain()
        self.assertEqual(self.sent(), [chat.ON])
        self.assertEqual(self.session.status()["last_linktest_decision"], "IN_FLIGHT")
        self.settle()
        self.advance(5)
        self.dm("what is for dinner")
        self.advance(3)
        self.session.drain()
        self.assertEqual(len(self.sent()), 1)        # still waiting for the model
        self.pending[-1].set_result("Tacos are popular in Austin.")
        self.session.drain()
        self.assertEqual(self.sent()[-1], "AI: Tacos are popular in Austin.")
        self.assertEqual(self.g.reply_budget()["used"], 2)
        self.assertTrue(all(body.get("linktest") is True for body in self.calls))
        # No wording of either message is stored. Only the switch is.
        dump = "\n".join(self.db.iterdump())
        for private in ("dinner", "Tacos"):
            self.assertNotIn(private, dump)
        self.assertIn("chat_optin", dump)

    def test_slow_answer_is_waited_for_longer_than_a_topic_label_then_given_up_once(self):
        self.dm("chat on")
        self.advance(1)
        self.session.drain()
        self.settle()
        self.advance(5)
        self.dm("what is for dinner")
        self.advance(LINKTEST_PATIENCE + 2)          # a topic label would have been abandoned by now
        self.session.drain()
        self.assertEqual(len(self.sent()), 1)
        self.pending[-1].set_result("Tacos.")
        self.session.drain()
        self.assertEqual(self.sent()[-1], "AI: Tacos.")
        self.settle()
        self.advance(5)
        self.dm("and for breakfast")
        self.advance(chat.PATIENCE - 1)
        self.session.drain()
        self.assertEqual(len(self.sent()), 2)        # one second of patience left
        self.advance(1)
        self.session.drain()
        self.assertEqual(self.sent()[-1], chat.NO_ANSWER)
        self.assertEqual(self.session.status()["last_linktest_decision"], "IN_FLIGHT")
        self.assertTrue(self.pending[-1].cancelled())
        self.assertEqual(len(self.sent()), 3)
        self.session.drain()
        self.assertEqual(len(self.sent()), 3)
        # The model's late answer is not kept as part of the conversation either.
        self.assertEqual(len(self.chat.turns[PEER][1]), 1)

    def test_stopping_replies_stops_chat_and_nothing_is_sent_late(self):
        self.dm("chat on")
        self.advance(1)
        self.session.drain()
        self.settle()
        self.advance(5)
        self.dm("what is for dinner")
        self.g.kill()
        self.pending[-1].set_result("Tacos.")
        self.advance(2)
        self.session.drain()
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.session.status()["last_linktest_decision"], "link test expired or interrupted")
        self.g.arm_help(STATION)
        self.advance(2)
        self.session.drain()
        self.assertEqual(len(self.sent()), 1)
        # Past every window: an answer that arrives now has no request left to answer.
        self.advance(5)
        self.dm("still there")
        self.assertIsNotNone(self.session.pending_linktest)
        self.advance(chat.PATIENCE + 3)
        self.pending[-1].set_result("Yes.")
        self.session.drain()
        self.assertIsNone(self.session.pending_linktest)
        self.assertEqual(self.session.status()["last_linktest_decision"], "link test expired or interrupted")
        self.assertEqual(len(self.calls), 2)         # not even a quote was asked for
        self.assertEqual(self.g.reply_budget()["used"], 1)


class Ingress(unittest.TestCase):
    def test_switch_words_reach_the_worker_as_plain_questions(self):
        """The station's own code hands CHAT ON over as a plain DM message, and only from a DM."""
        from deploy.openhop import bot_events
        from mesh_edge.commands import parse_command

        for typed in ("CHAT ON", "chat on", "Chat off", "chat", "ai on", "AI OFF", "chat?", "!chat on", " chat  on "):
            with self.subTest(typed=typed):
                self.assertIsNone(parse_command(typed))         # not one of the edge commands
                event = bot_events.command(typed, "Demo-Relay", "dm")
                self.assertEqual(event["text"], "LLM ASK")
                spoken = " ".join(event["question"].casefold().split()).strip(" .!?")
                self.assertIn(chat.CONTROLS.get(spoken), ("on", "off", "status"))
        self.assertIsNone(bot_events.command("chat on", "Demo-Relay", "channel"))
        self.assertEqual(bot_events.command("@[Demo-Relay] chat on", "Demo-Relay", "channel"), {"text": "LLM HELP"})
        # A long message reaches the worker cut to 80 characters, which is what the model is shown.
        event = bot_events.command("why " + "is the sky blue and " * 8, "Demo-Relay", "dm")
        self.assertEqual(len(event["question"]), 80)


class Menu(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)

    def menu(self, **changes):
        return Commands(self.db, config(**changes), lambda: 1800000000).help_text()

    def test_help_names_chat_only_where_it_is_offered_and_still_fits(self):
        everything = dict(linkiq=True, meshdiag=True, wywo=True)
        loose = dict(dm_cooldown_seconds=0, user_per_10m=30, global_per_10m=30, global_per_day=1000)
        for scope in ("dm", "#bot"):
            line = self.menu(**everything, linktest_live=scope)
            self.assertLessEqual(len(line.encode()), 120)
            for wanted in ("Send HELP and a topic:", "LINK", "MESH", "PING", "WYWO", "CHAT", "per 10 min"):
                self.assertIn(wanted, line)
            # One reply a minute and three in ten minutes cannot carry a tour, so none is offered.
            self.assertNotIn("TOUR", line)
            self.assertIn("TOUR", self.menu(**everything, **loose, linktest_live=scope))
        # Fewer services leave room for what each help topic is for.
        self.assertIn("PING (link test), MESH (traffic), CHAT (AI). 1 reply/min, 3 per 10 min.", self.menu())
        self.assertIn("PING (link test), MESH (traffic), CHAT (AI). Or send TOUR.", self.menu(**loose))
        # No model, or no plain questions by DM: chat is not a topic.
        for off in (dict(ai=False), dict(linktest_live=None)):
            line = self.menu(**everything, **off)
            self.assertNotIn("CHAT", line)
            self.assertLessEqual(len(line.encode()), 120)
        plain = self.menu(**everything, **loose, ai=False, linktest_live="dm")
        self.assertEqual(plain, "Send HELP and a topic: PING (link test), LINK (signal log), MESH (traffic), "
                                "WYWO (missed mentions). Or send TOUR.")
        # With chat every topic still says what it is for. A loose limit is left to the tour's last message.
        both = self.menu(**everything, **loose, linktest_live="dm")
        self.assertEqual(both, "Send HELP and a topic: PING (link test), LINK (signal log), MESH (traffic), "
                               "WYWO (missed mentions), CHAT (AI). Or TOUR.")

    def test_about_line_says_which_replies_the_model_writes(self):
        live = LiveLinkTest(Shadow(self.db, {}, clock=lambda: 1800000000), config(), {}, None, Headroom)
        for via in ("dm", "channel"):
            about = live.answer(request("LLM ABOUT", via))
            self.assertIn("Every figure is measured here.", about)
            self.assertIn("AI:", about)
            self.assertNotIn("No AI", about)
            self.assertLessEqual(len(about.encode()), 150)


class Service(unittest.TestCase):
    def test_worker_offers_chat_with_the_model_switch_and_leave_forgets_it(self):
        with tempfile.TemporaryDirectory() as folder:
            token = Path(folder) / "token"
            token.write_text("t" * 64)
            db = connect()
            self.addCleanup(db.close)
            with patch.dict("os.environ", {"MESH_EDGE_PILOT_TOKEN_FILE": str(token)}):
                platform = Platform(db, config(wywo=True), lambda: 1800000000, linktest_settings={"site": "G3"})
            self.addCleanup(platform.chat.close)
            self.addCleanup(platform.linktest_model.close)
            self.assertIs(platform.live_linktest.chat, platform.chat)
            # The command side asks the same switch, for its reply to a YES sent in a chat.
            self.assertEqual(platform.commands.chatting, platform.chat.on)
            self.assertIs(platform.chat.model.lock, platform.model.busy)
            self.assertTrue(platform.chat.available())
            self.assertEqual(platform.chat.control(PEER, "chat on"), chat.ON)
            status = platform.admin("linktest_status", {})["chat"]
            self.assertEqual((status["available"], status["on"], status["calls"]), (True, 1, 0))
            self.assertNotIn(PEER, json.dumps(status))
            platform.commands.delete_user(PEER)
            self.assertFalse(platform.chat.on(PEER))
            self.assertEqual(db.execute("SELECT count(*) FROM chat_optin").fetchone()[0], 0)
            # The operator's model switch is the station's switch for chat.
            platform.chat.control(PEER, "chat on")
            platform.config.ai = False
            self.assertFalse(platform.chat.available())
            self.assertEqual(platform.chat.control(PEER, "chat on"), chat.UNAVAILABLE)


if __name__ == "__main__":
    unittest.main()
