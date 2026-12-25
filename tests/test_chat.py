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
         "POINTER", "GUEST_ON", "GUEST_FULL", "ON_STARTING", "GUEST_ON_STARTING", "STATUS_ASLEEP", "STARTING",
         "ASLEEP", "NO_START")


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


class Sleeper(ScriptedModel):
    """A model that is loaded on demand: it says where it stands, and keeps each CHAT ON that reached it."""

    def __init__(self, where="asleep"):
        super().__init__()
        self.where, self.woken, self.rooms = where, [], []

    def state(self):
        return self.where

    def wake(self, system, room=None):
        """As ChatModel.wake: False when loaded, True when being loaded, or ROOM's reason against a load."""
        self.rooms.append(room)
        if self.where in ("asleep", "failed"):
            why = room() if room is not None else None
            if why:
                return why
            self.where = "waking"
        self.woken.append(system)
        return self.where != "awake"


class Server:
    """Stands in for the station's model server, and for the threads that wait for it.

    LOADS is its answer to the request that may load the model. HOLDS is its answer to the
    one that may not ("keep"): True while it has the model, False once it says "not loaded".
    """

    def __init__(self):
        self.asked, self.jobs, self.loads, self.holds = [], [], True, True

    def wake(self, model_id, system, timeout, load=True):
        self.asked.append(("load" if load else "keep", model_id, system, timeout))
        answer = self.loads if load else self.holds
        if isinstance(answer, Exception):
            raise answer
        return answer

    def rest(self, model_id):
        self.asked.append(("unload", model_id))
        return True

    def spawn(self, run, name):
        self.jobs.append(run)

    def run(self):
        """Let every request that was started reach the server, in the order they were started."""
        while self.jobs:
            self.jobs.pop(0)()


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
        lines |= {"no room, " + why: chat.NO_ROOM.format(why=why) for why in ("low on memory", "warm", "busy")}
        lines["clock"] = chat.station_clock(1800000000)
        for name, line in lines.items():
            with self.subTest(line=name):
                self.assertLessEqual(len(line.encode()), chat.REPLY_BYTES)
                self.assertTrue(line.isascii() and line.isprintable())
                self.assertEqual(prompt.is_pointer(line), name == "POINTER")
        # What the model wrote is marked. What code wrote about the switch itself is not.
        for name in ("WORKING", "NO_ANSWER", "SELF", "NO_READINGS", "NO_LIVE", "warm", "clock", "STARTING", "ASLEEP",
                     "NO_START"):
            self.assertTrue(lines[name].startswith(chat.LABEL))
        for name in ("ON", "OFF", "STATUS_ON", "ABOUT", "UNAVAILABLE", "ON_STARTING", "GUEST_ON_STARTING",
                     "STATUS_ASLEEP", "no room, warm"):
            self.assertFalse(lines[name].startswith(chat.LABEL))
        for name in ("ON", "STATUS_ON", "ABOUT", "ON_STARTING", "STATUS_ASLEEP"):
            self.assertIn("It can be wrong", lines[name])
            self.assertIn("CHAT OFF", lines[name])
        for name in ("GUEST_ON", "GUEST_ON_STARTING"):
            self.assertIn("AI can be wrong", lines[name])
            self.assertIn("CHAT OFF", lines[name])
        # A person who finds the model out of memory is told the one word that brings it back.
        for name in ("ASLEEP", "NO_START", "STATUS_ASLEEP", "no room, low on memory"):
            self.assertIn("CHAT ON", lines[name])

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
        good = {"mem_available_mib": 620.0, "cpu_temp_c": 50.0, "cpu_load": 0.4}
        with patch("mesh_edge.chat.os.cpu_count", return_value=8):
            self.assertIsNone(chat.room(good))
            # To load the model the board needs what the model takes on top of that.
            enough = chat.MIN_FREE_MIB + chat.LOAD_MIB
            self.assertEqual(chat.load_room(good), "low on memory")
            self.assertIsNone(chat.load_room(good | {"mem_available_mib": enough}))
            self.assertIsNone(chat.room(good | {"mem_available_mib": enough}, loading=True))
            for change, why in (({"mem_available_mib": enough - 0.1}, "low on memory"), ({"mem_available_mib": None}, "low on memory"),
                                ({"mem_available_mib": enough, "cpu_temp_c": chat.MAX_TEMP_C}, "warm"),
                                ({"mem_available_mib": enough, "cpu_load": 4.0}, "busy")):
                with self.subTest(loading=change):
                    self.assertEqual(chat.load_room(good | change), why)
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
            self.assertEqual(chat.load_room(), "low on memory")
            self.assertEqual(read.call_count, 2)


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
            # The path tells the server to load nothing: a question is no reason to.
            self.assertEqual((sent["host"], sent["port"], sent["timeout"], sent["path"]),
                             ("127.0.0.1", 8080, 11, "/v1/chat/completions?autoload=false"))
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
            # What the station's server answers when it holds no model. Any other refusal is
            # only a failed request.
            answer = Response.read
            Response.status = 400
            Response.read = lambda self, limit: b'{"error":{"code":400,"message":"model is not loaded"}}'
            with self.assertRaises(chat.NotLoaded):
                chat._query([], "qwen3-0.6b", 11)
            Response.read = lambda self, limit: b'{"error":{"code":400,"message":"the request exceeds the context"}}'
            self.assertIsNone(chat._query([], "qwen3-0.6b", 11))
            Response.status, Response.read = 503, lambda self, limit: b'{"error":{"message":"model is not loaded"}}'
            self.assertIsNone(chat._query([], "qwen3-0.6b", 11))
            Response.status, Response.read = 200, answer
            self.assertEqual(chat._query([], "qwen3-0.6b", 11), "Hello.")
            Response.status, Response.read = 200, lambda self, limit: b"x" * limit
            self.assertIsNone(chat._query([], "qwen3-0.6b", 11))


class OnDemand(unittest.TestCase):
    """The running service has the model loaded for CHAT ON and unloaded after fifteen idle minutes."""

    def setUp(self):
        self.now, self.running, self.server = 5000.0, True, Server()

    def model(self, **changes):
        settings = {"live": lambda: self.running, "wake": self.server.wake, "rest": self.server.rest,
                    "spawn": self.server.spawn, "clock": lambda: self.now,
                    "query": lambda messages, model_id, timeout: "Hello."}
        model = ChatModel("qwen3-0.6b", **(settings | changes))
        self.addCleanup(model.close)
        return model

    def settle(self, model):
        """Wait until a finished request has given the model lock back."""
        for _ in range(500):
            if not model.lock.locked():
                break
            time.sleep(0.01)
        self.assertFalse(model.lock.locked())

    def ask(self, model):
        answer = model.submit([{"role": "user", "content": "hi"}]).result(5)
        self.settle(model)
        return answer

    def loaded(self, **changes):
        """A model the service has had loaded for a CHAT ON."""
        model = self.model(**changes)
        model.idle()
        self.server.run()
        model.wake(chat.SYSTEM)
        self.server.run()
        self.assertEqual((model.state(), [what[0] for what in self.server.asked]), ("awake", ["unload", "load"]))
        return model, self.server

    def kinds(self, since=0):
        return [what[0] for what in self.server.asked[since:]]

    def test_the_times_and_levels_are_the_ones_the_documents_and_the_server_settings_give(self):
        self.assertEqual((chat.REST_SECONDS, chat.LATE_SECONDS, chat.WAKE_SECONDS, chat.MIN_FREE_MIB, chat.LOAD_MIB),
                         (900, 60, 90, 576, 320))
        guide = (Path(__file__).resolve().parent.parent / "DEPLOYMENT.md").read_text(encoding="utf-8")
        for figure in (f"{chat.MIN_FREE_MIB} MiB", f"{chat.MIN_FREE_MIB + chat.LOAD_MIB} MiB", "15 minutes"):
            self.assertTrue(figure in guide, figure)
        # The server's own idle time is the longer one, so that the worker is the one that unloads.
        # The worker's last request for a model it counts as loaded can come REST_SECONDS and
        # LATE_SECONDS after the model last answered it, and that answer can have taken
        # WAKE_SECONDS. The server must still hold the model then, with half a minute to spare.
        own = [int(line.split("=")[1]) for line in guide.splitlines() if line.startswith("sleep-idle-seconds")]
        least = chat.REST_SECONDS + chat.LATE_SECONDS + chat.WAKE_SECONDS + 30
        self.assertTrue(own and all(seconds >= least for seconds in own), (own, least))
        self.assertTrue("at 18 minutes or more" in guide)
        self.assertEqual(least, 18 * 60)

    def test_a_worker_that_is_not_the_running_service_asks_the_server_for_nothing(self):
        self.running = False
        for model in (self.model(), self.model(live=None)):
            self.assertEqual(model.state(), "awake")
            self.assertIs(model.wake(chat.SYSTEM, lambda: "low on memory"), False)
            model.idle()
            self.assertEqual(self.ask(model), "Hello.")
            self.now += chat.REST_SECONDS * 2
            model.idle()
            self.assertEqual(model.state(), "awake")
            self.assertEqual(model.loading(), {"model": None, "loads": 0, "load_failed": 0, "unloads": 0, "lost": 0,
                                               "load_seconds": None})

            def gone(messages, model_id, timeout):
                raise chat.NotLoaded

            model.query = gone      # nor does a refusal change what it counts
            self.assertIsNone(self.ask(model))
            self.assertEqual((model.state(), model.loading()["lost"]), ("awake", 0))
        self.assertEqual((self.server.jobs, self.server.asked), ([], []))

    def test_chat_on_loads_it_and_fifteen_minutes_after_the_last_request_it_is_unloaded(self):
        model, server = self.model(), self.server
        self.assertEqual(model.state(), "asleep")
        # The service has just started. What an earlier worker left loaded is unloaded, once.
        model.idle()
        model.idle()
        server.run()
        self.assertEqual(server.asked, [("unload", "qwen3-0.6b")])
        self.assertIs(model.wake(chat.SYSTEM), True)
        self.assertEqual(model.state(), "waking")
        self.assertIs(model.wake(chat.SYSTEM), True)    # a second CHAT ON and a tick start nothing more
        model.idle()
        self.assertEqual(len(server.jobs), 1)
        self.now += 6
        server.run()
        self.assertEqual(server.asked[1:], [("load", "qwen3-0.6b", chat.SYSTEM, chat.WAKE_SECONDS)])
        self.assertEqual(model.loading(), {"model": "awake", "loads": 1, "load_failed": 0, "unloads": 1, "lost": 0,
                                           "load_seconds": 6.0})
        # The fifteen minutes run from the model's last answer, and from a CHAT ON that finds
        # the model loaded.
        self.now += chat.REST_SECONDS - 1
        go = threading.Event()

        def slow(messages, model_id, timeout):
            go.wait(5)
            self.now += 5
            return "Hello."

        model.query = slow
        answer = model.submit([{"role": "user", "content": "hi"}])
        self.now += 2
        model.idle()                    # the time is up while the model is answering: nothing is unloaded
        self.assertEqual(server.jobs, [])
        go.set()
        self.assertEqual(answer.result(5), "Hello.")
        self.settle(model)
        self.assertEqual(model.state(), "awake")
        self.now += chat.REST_SECONDS - 1
        self.assertEqual(model.state(), "awake")        # counted from the end of that answer
        self.assertIs(model.wake(chat.SYSTEM), False)
        server.run()
        self.now += chat.REST_SECONDS - 1
        model.idle()
        self.assertEqual((model.state(), server.jobs, self.kinds()), ("awake", [], ["unload", "load", "keep"]))
        self.now += 1
        self.assertEqual(model.state(), "asleep")
        model.idle()
        model.idle()
        server.run()
        self.assertEqual(server.asked[3:], [("unload", "qwen3-0.6b")])
        self.assertEqual(model.loading()["unloads"], 2)
        # It is loaded again the same way.
        model.wake(chat.SYSTEM)
        server.run()
        self.assertEqual((model.state(), server.asked[-1][0], model.loading()["loads"]), ("awake", "load", 2))

    def test_a_question_the_model_did_not_answer_does_not_start_the_fifteen_minutes_again(self):
        # The server counts its own idle time from the last request its model worked on. If a
        # question that never got that far started this worker's time again, the worker would
        # count on a model the server has meanwhile put to sleep, and its next request would
        # have the model loaded with nobody asking for the memory.
        model, server = self.loaded()
        self.now += chat.REST_SECONDS - 1
        for failure in (TimeoutError("still reading"), ValueError("bad answer"), None):
            def unanswered(messages, model_id, timeout, failure=failure):
                if failure is None:
                    return None         # an answer, but not the model's: "Loading model", say
                raise failure

            with self.subTest(failure=failure):
                model.query = unanswered
                self.assertIsNone(self.ask(model))
                self.assertEqual(model.state(), "awake")
        self.now += 1
        self.assertEqual(model.state(), "asleep")
        model.idle()
        server.run()
        self.assertEqual((self.kinds(2), model.calls), (["unload"], 3))

    def test_nothing_is_unloaded_under_a_request(self):
        lock = threading.Lock()
        model, server = self.model(model_lock=lock), self.server
        model.idle()
        server.run()
        model.wake(chat.SYSTEM)
        server.run()
        self.now += chat.REST_SECONDS
        with lock:          # an answer, or another model job, is running
            model.idle()
            self.assertEqual(server.jobs, [])
        model.idle()
        server.run()
        self.assertEqual([what[0] for what in server.asked], ["unload", "load", "unload"])

    def test_chat_on_that_comes_before_an_unload_reached_the_server_keeps_the_model(self):
        model, server = self.model(), self.server
        model.idle()                    # the unload at the start is on its way...
        model.wake(chat.SYSTEM)         # ...when CHAT ON comes
        server.run()
        self.assertEqual([what[0] for what in server.asked], ["load"])
        self.assertEqual(model.state(), "awake")
        # The same when the thread of the load is the first of the two to run.
        late = self.model()
        late.idle()
        late.wake(chat.SYSTEM)
        server.jobs.reverse()
        server.run()
        self.assertEqual(([what[0] for what in server.asked], late.state()), (["load", "load"], "awake"))
        del server.asked[1:]
        # The same when the fifteen minutes are over at the moment CHAT ON arrives.
        self.now += chat.REST_SECONDS
        model.idle()
        model.wake(chat.SYSTEM)
        server.run()
        self.assertEqual([what[0] for what in server.asked], ["load", "load"])
        self.assertEqual(model.state(), "awake")
        # And when CHAT ON comes before the first tick of a service that has just started: the
        # tick starts nothing while the model is being loaded, and nothing once it is.
        early = self.model()
        early.wake(chat.SYSTEM)
        early.idle()
        self.assertEqual(len(server.jobs), 1)
        server.run()
        early.idle()
        self.assertEqual((early.state(), server.jobs, early.loading()["unloads"]), ("awake", [], 0))
        self.assertEqual([what[0] for what in server.asked], ["load", "load", "load"])

    def test_a_load_that_fails_is_known_and_the_server_is_told_to_drop_what_it_may_still_load(self):
        model, server = self.model(), self.server
        model.idle()
        server.run()
        for failure in (False, None, OSError("refused"), TimeoutError(), ValueError("bad answer")):
            with self.subTest(failure=failure):
                server.loads = failure
                model.wake(chat.SYSTEM)
                server.run()
                self.assertEqual(model.state(), "failed")
                model.idle()
                model.idle()
                server.run()
                self.assertEqual(server.asked[-2:], [("load", "qwen3-0.6b", chat.SYSTEM, chat.WAKE_SECONDS),
                                                     ("unload", "qwen3-0.6b")])
        self.assertEqual(model.loading()["load_failed"], 5)

        def no_thread(run, name):
            raise RuntimeError("can't start new thread")

        model.spawn = no_thread
        model.wake(chat.SYSTEM)
        self.assertEqual((model.state(), model.loading()["load_failed"]), ("failed", 6))
        model.idle()                    # nor for the unload: nothing breaks, and nothing is asked twice
        model.spawn = server.spawn
        model.idle()
        self.assertEqual(server.jobs, [])
        # A failure is news for fifteen minutes. CHAT ON tries again at any time.
        self.now += chat.REST_SECONDS
        self.assertEqual(model.state(), "asleep")
        server.loads = True
        model.wake(chat.SYSTEM)
        server.run()
        self.assertEqual(model.state(), "awake")

    def test_a_server_that_is_down_or_cannot_unload_changes_nothing_for_the_worker(self):
        for error in (OSError("refused"), TimeoutError(), ValueError("bad answer")):
            def refusing(model_id, error=error):
                raise error
            with self.subTest(error=error):
                model = self.model(rest=refusing)
                model.idle()
                self.server.run()
                self.assertEqual((model.state(), model.loading()["unloads"]), ("asleep", 1))

    def test_a_load_waits_on_a_thread_of_its_own(self):
        release, seen = threading.Event(), []

        def slow(model_id, system, timeout):
            seen.append(threading.current_thread().name)
            release.wait(5)
            return True

        model = self.model(wake=slow, spawn=chat._spawn)
        self.addCleanup(release.set)
        model.wake(chat.SYSTEM)                 # returns at once: the session never waits for a load
        self.assertEqual(model.state(), "waking")
        release.set()
        for _ in range(500):
            if model.state() == "awake":
                break
            time.sleep(0.01)
        self.assertEqual((model.state(), seen), ("awake", ["chat-wake"]))

    def test_a_load_never_reaches_the_server_while_it_is_answering_an_unload(self):
        entered, release, order = threading.Event(), threading.Event(), []

        def rest(model_id):
            order.append("unload starts")
            entered.set()
            release.wait(5)
            order.append("unload ends")
            return True

        def wake(model_id, system, timeout, load=True):
            order.append("load")
            return True

        model = self.model(rest=rest, wake=wake, spawn=chat._spawn)
        self.addCleanup(release.set)
        model.idle()                            # the unload at the start...
        self.assertTrue(entered.wait(5))
        model.wake(chat.SYSTEM)                 # ...is being answered when CHAT ON comes
        time.sleep(0.05)
        self.assertEqual((model.state(), order), ("waking", ["unload starts"]))
        release.set()
        for _ in range(500):
            if model.state() == "awake":
                break
            time.sleep(0.01)
        self.assertEqual((model.state(), order), ("awake", ["unload starts", "unload ends", "load"]))

    def test_chat_on_for_a_loaded_model_tells_the_server_too_and_loads_nothing(self):
        # The server counts its own idle time from its last request. A CHAT ON that only this
        # worker knew of would leave the server to drop the model while the worker counts on it.
        model, server = self.loaded()
        self.now += chat.REST_SECONDS - 1

        def room():
            raise AssertionError("no load, so no question of room")

        self.assertIs(model.wake(chat.SYSTEM, room), False)
        # This worker's fifteen minutes start again as CHAT ON arrives, before the server has
        # answered: a tick in between unloads nothing.
        self.now += 2
        model.idle()
        self.assertEqual((model.state(), len(server.jobs)), ("awake", 1))
        self.assertIs(model.wake(chat.SYSTEM, room), False)     # a second one while that request is on its way adds none
        self.assertEqual((model.state(), len(server.jobs)), ("awake", 1))
        self.now += 3
        server.run()
        self.assertEqual(server.asked[2:], [("keep", "qwen3-0.6b", chat.SYSTEM, chat.WAKE_SECONDS)])
        self.assertEqual(model.loading(), {"model": "awake", "loads": 1, "load_failed": 0, "unloads": 1, "lost": 0,
                                           "load_seconds": 0.0})
        # The fifteen minutes run from that request.
        self.now += chat.REST_SECONDS - 1
        self.assertEqual(model.state(), "awake")
        self.now += 1
        self.assertEqual(model.state(), "asleep")
        model.idle()
        server.run()
        # Each further CHAT ON sends its own.
        model.wake(chat.SYSTEM)
        server.run()
        model.wake(chat.SYSTEM, room)
        server.run()
        self.assertEqual(self.kinds(3), ["unload", "load", "keep"])

    def test_chat_on_just_after_the_fifteen_minutes_finds_the_model_still_counted_as_loaded(self):
        # The tick that unloads comes a little after the fifteen minutes. Until it has come the
        # server holds the model, and the board's free memory, read with the model in it, can be
        # below what a load needs. A CHAT ON in that moment is no load, so it is not refused.
        model, server = self.loaded()
        self.now += chat.REST_SECONDS + chat.LATE_SECONDS - 1
        self.assertEqual(model.state(), "asleep")

        def room():
            raise AssertionError("the server still holds it: no load, so no question of room")

        self.assertIs(model.wake(chat.SYSTEM, room), False)
        self.assertEqual(model.state(), "awake")
        model.idle()                    # the tick finds a model that is wanted again
        server.run()
        self.assertEqual((self.kinds(2), model.loading()["loads"], model.loading()["unloads"]), (["keep"], 1, 1))
        # Later than that the count is over, whatever the tick did: CHAT ON is a load, which takes room.
        self.now += chat.REST_SECONDS + chat.LATE_SECONDS
        self.assertEqual(model.wake(chat.SYSTEM, lambda: "low on memory"), "low on memory")
        self.assertEqual((model.state(), server.jobs, model.loading()["loads"]), ("asleep", [], 1))
        self.assertIs(model.wake(chat.SYSTEM, lambda: None), True)
        server.run()
        self.assertEqual((self.kinds(3), model.state(), model.loading()["loads"]), (["load"], "awake", 2))

    def test_the_board_is_asked_for_room_before_every_load_chat_on_starts(self):
        model, server = self.model(), self.server
        model.idle()
        server.run()
        asked = []

        def room(why=None):
            asked.append(model.guard.locked())
            return why

        # No room: nothing is started and nothing is counted, also after a load that failed.
        for where in ("asleep", "failed"):
            with self.subTest(where=where):
                self.assertEqual(model.wake(chat.SYSTEM, lambda: room("warm")), "warm")
                self.assertEqual((model.state(), server.jobs, model.loading()["loads"]), (where, [], where == "failed"))
                server.loads = False
                self.assertIs(model.wake(chat.SYSTEM, room), True)
                server.run()
                self.assertEqual(model.state(), "failed")
        # The readings are never taken with the lock on the count held.
        self.assertEqual(asked, [False] * 4)
        # While the board was being read, the request of an earlier CHAT ON has started the load
        # itself. This CHAT ON starts no second one.
        server.loads, jobs = True, len(server.jobs)

        def meanwhile():
            with model.guard:
                model.waking = True
            return None

        self.assertIs(model.wake(chat.SYSTEM, meanwhile), True)
        self.assertEqual((len(server.jobs), model.loading()["loads"]), (jobs, 2))

    def test_a_question_the_server_refuses_for_want_of_a_model_ends_the_count(self):
        model, server = self.loaded()

        def gone(messages, model_id, timeout):
            raise chat.NotLoaded

        def nobody(messages, model_id, timeout):
            raise ConnectionRefusedError("nothing listens")

        def slow(messages, model_id, timeout):
            raise TimeoutError("still reading")

        model.query = gone
        self.assertIsNone(self.ask(model))
        self.assertEqual((model.state(), model.loading()["lost"], model.failed), ("asleep", 1, 0))
        model.idle()                    # the server said what it holds: there is nothing to unload
        self.assertEqual(server.jobs, [])
        # Nothing listens where the server should be. That is worth saying for a while.
        model.wake(chat.SYSTEM)
        server.run()
        model.query = nobody
        self.assertIsNone(self.ask(model))
        self.assertEqual((model.state(), model.loading()["lost"], model.failed), ("failed", 2, 1))
        model.idle()
        self.assertEqual(server.jobs, [])
        self.now += chat.REST_SECONDS
        self.assertEqual(model.state(), "asleep")
        # A request that only fails says nothing about the model, which stays counted as loaded.
        model.wake(chat.SYSTEM)
        server.run()
        model.query = slow
        self.assertIsNone(self.ask(model))
        self.assertEqual((model.state(), model.loading()["lost"], model.failed), ("awake", 2, 2))
        self.assertEqual(self.kinds(2), ["load", "load"])

    def test_chat_on_that_finds_the_model_lost_has_it_loaded_again_only_with_room(self):
        model, server = self.loaded()
        server.holds, asked = False, []         # the kernel ended its process, say

        def room():
            asked.append(threading.current_thread().name)
            return None

        model.wake(chat.SYSTEM, room)
        self.assertEqual((model.state(), asked), ("awake", []))    # nothing is known until the server answers
        self.now += 7
        server.run()
        self.assertEqual(self.kinds(2), ["keep", "load"])
        self.assertEqual(model.loading(), {"model": "awake", "loads": 2, "load_failed": 0, "unloads": 1, "lost": 1,
                                           "load_seconds": 0.0})
        self.assertEqual(len(asked), 1)
        # Without room it is not loaded. It counts as unloaded, which the server has just said it is.
        model.wake(chat.SYSTEM, lambda: "low on memory")
        server.run()
        self.assertEqual((self.kinds(4), model.state(), model.loading()["loads"], model.loading()["lost"]),
                         (["keep"], "asleep", 2, 2))
        model.idle()
        self.assertEqual(server.jobs, [])
        # No clear answer: the count ends as after a load that failed, and the next tick has the
        # server drop whatever it holds.
        for unclear in (None, TimeoutError(), ValueError("bad answer")):
            with self.subTest(unclear=unclear):
                server.holds = True
                model.wake(chat.SYSTEM)
                server.run()
                self.assertEqual(model.state(), "awake")
                server.holds = unclear
                model.wake(chat.SYSTEM, room)
                server.run()
                self.assertEqual(model.state(), "failed")
                model.idle()
                server.run()
                self.assertEqual(self.kinds()[-3:], ["load", "keep", "unload"])
        # Only the two times the server said that it holds no model count as lost.
        self.assertEqual((model.loading()["lost"], model.loading()["load_failed"], len(asked)), (2, 0, 1))
        # Nothing listens: no server, so no model. The load is tried, and fails the same way.
        server.holds = True
        model.wake(chat.SYSTEM)
        server.run()
        server.holds = server.loads = ConnectionRefusedError("nothing listens")
        model.wake(chat.SYSTEM, room)
        server.run()
        self.assertEqual((self.kinds()[-2:], model.state(), model.loading()["load_failed"]), (["keep", "load"], "failed", 1))

    def test_a_question_and_a_chat_on_that_both_find_the_model_lost_load_it_once(self):
        model, server = self.loaded()
        server.holds = False

        def gone(messages, model_id, timeout):
            raise chat.NotLoaded

        model.query = gone
        model.wake(chat.SYSTEM, lambda: None)   # CHAT ON, its request not yet answered...
        self.assertIsNone(self.ask(model))      # ...when a question is refused
        self.assertEqual((model.state(), model.loading()["lost"]), ("asleep", 1))
        server.run()
        self.assertEqual((self.kinds(2), model.state()), (["keep", "load"], "awake"))
        self.assertEqual((model.loading()["loads"], model.loading()["lost"]), (2, 1))
        # A load that began in the meantime is left to decide.
        server.holds = False
        model.wake(chat.SYSTEM, lambda: None)
        with model.guard:
            model.waking = True
        server.run()
        self.assertEqual((self.kinds(4), model.state(), model.loading()["loads"]), (["keep"], "waking", 2))

    def test_no_thread_for_the_request_of_a_chat_on_leaves_the_count_as_it_is(self):
        model, server = self.loaded()
        began = model.used
        self.now += chat.REST_SECONDS - 1

        def no_thread(run, name):
            raise RuntimeError("can't start new thread")

        model.spawn = no_thread
        self.assertIs(model.wake(chat.SYSTEM), False)
        # Nothing was sent, so the fifteen minutes run on from where they were.
        self.assertEqual((model.state(), model.renewing, model.used), ("awake", False, began))
        self.now += 1
        self.assertEqual(model.state(), "asleep")
        model.spawn = server.spawn
        model.wake(chat.SYSTEM)
        self.assertEqual(len(server.jobs), 1)

    def test_the_reload_after_a_lost_model_shows_as_starting(self):
        # A plain message in those seconds is asked to wait. Counted as loaded, it would be sent
        # to a server that is loading, and the person would read that no answer came in time.
        model, server = self.loaded()
        seen, plain = [], server.wake

        def wake(model_id, system, timeout, load=True):
            seen.append(("load" if load else "keep", model.state()))
            return plain(model_id, system, timeout, load)

        model.wake_request = wake
        server.holds = False
        model.wake(chat.SYSTEM, lambda: None)
        server.run()
        self.assertEqual((seen, model.state()), ([("keep", "awake"), ("load", "waking")], "awake"))

    def test_a_check_of_the_board_that_breaks_leaves_no_chat_on_request_counted_as_under_way(self):
        # Were it left counted, every later CHAT ON would start this worker's time again and
        # send the server nothing.
        model, server = self.loaded()
        server.holds = False

        def broken():
            raise RuntimeError("no readings")

        model.wake(chat.SYSTEM, broken)
        with self.assertRaises(RuntimeError):
            server.run()
        self.assertEqual((model.renewing, model.state(), self.kinds(2), model.loading()["lost"]),
                         (False, "asleep", ["keep"], 1))
        model.wake(chat.SYSTEM, lambda: None)
        server.run()
        self.assertEqual((self.kinds(3), model.state()), (["load"], "awake"))

    def test_requests_to_load_and_to_unload_are_local_and_bounded(self):
        sent = {}

        class Response:
            status = 200

            def read(self, limit):
                return b"{}"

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
            self.assertIs(chat._wake("qwen3-0.6b", chat.SYSTEM, 90), True)
            self.assertEqual((sent["host"], sent["port"], sent["timeout"], sent["method"], sent["path"], sent["closed"]),
                             ("127.0.0.1", 8080, 90, "POST", "/v1/chat/completions", True))
            body = sent["body"]
            # It opens with the instruction every chat request opens with, so the server has read
            # that before the first question. One token: nothing is written for anyone.
            self.assertEqual(body["messages"][0], {"role": "system", "content": chat.SYSTEM})
            self.assertEqual((body["model"], body["max_tokens"], body["cache_prompt"]), ("qwen3-0.6b", 1, True))
            self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})
            sent.clear()
            self.assertIs(chat._rest("qwen3-0.6b"), True)
            self.assertEqual((sent["host"], sent["port"], sent["timeout"], sent["method"], sent["path"], sent["body"],
                              sent["closed"]),
                             ("127.0.0.1", 8080, 3, "POST", "/models/unload", {"model": "qwen3-0.6b"}, True))
            for status in (400, 404, 503):
                Response.status = status
                self.assertIsNone(chat._wake("qwen3-0.6b", chat.SYSTEM, 90))
                self.assertIs(chat._rest("qwen3-0.6b"), False)
            # The request for a CHAT ON that finds the model counted as loaded: the same one,
            # told to load nothing. Only "not loaded" says that the server has lost the model.
            Response.status = 200
            sent.clear()
            self.assertIs(chat._wake("qwen3-0.6b", chat.SYSTEM, 90, False), True)
            self.assertEqual((sent["timeout"], sent["method"], sent["path"], sent["closed"]),
                             (90, "POST", "/v1/chat/completions?autoload=false", True))
            self.assertEqual(sent["body"], body)
            Response.status = 400
            Response.read = lambda self, limit: b'{"error":{"code":400,"message":"model is not loaded"}}'
            self.assertIs(chat._wake("qwen3-0.6b", chat.SYSTEM, 90, False), False)
            self.assertIsNone(chat._wake("qwen3-0.6b", chat.SYSTEM, 90))     # a load cannot be told that
            Response.read = lambda self, limit: b'{"error":{"code":400,"message":"bad request"}}'
            self.assertIsNone(chat._wake("qwen3-0.6b", chat.SYSTEM, 90, False))
            Response.status = 503
            self.assertIsNone(chat._wake("qwen3-0.6b", chat.SYSTEM, 90, False))


class AsleepUntilChatOn(unittest.TestCase):
    """What people are told while the model is out of memory, while it is being loaded, and after."""

    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.why = self.load_why = None
        self.offered = True
        self.model = Sleeper()
        self.chat = Chat(self.db, self.model, available=lambda: self.offered, clock=lambda: 100.0,
                         stamp=lambda: 1800000000, room=lambda: self.why, load_room=lambda: self.load_why)
        self.guest = chat.GuestChat(self.chat)
        self.visitor = "ef" * 32

    def test_chat_on_has_the_model_loaded_and_says_how_long_that_takes(self):
        self.assertEqual(self.chat.control(PEER, "chat"), chat.ABOUT)
        self.assertEqual(self.guest.control(self.visitor, "help chat"), chat.ABOUT)
        self.assertEqual(self.model.woken, [])          # asking about chat loads nothing
        self.assertEqual(self.chat.control(PEER, "CHAT ON"), chat.ON_STARTING)
        self.assertEqual(self.model.woken, [chat.SYSTEM])
        self.assertTrue(self.chat.on(PEER))
        # The model gets the check for a load along, for the case that it finds the server without one.
        self.assertEqual(self.model.rooms, [self.chat.load_room])
        # Still loading: CHAT ON from someone else is told the same, and a question is asked to wait.
        self.assertEqual(self.guest.control(self.visitor, "chat on"), chat.GUEST_ON_STARTING)
        self.assertEqual(self.chat.control(PEER, "chat"), chat.STATUS_ON)
        self.assertEqual(self.chat.answer(PEER, "tell me a joke"), chat.STARTING)
        self.assertEqual(self.guest.answer(self.visitor, "tell me a joke"), chat.STARTING)
        self.assertEqual(self.model.asked, [])
        self.model.where = "awake"
        # Loaded: the wording of before. CHAT ON still reaches the model, which keeps it loaded longer.
        self.assertEqual(self.chat.control(PEER, "chat on"), chat.ON)
        self.assertEqual(self.guest.control(self.visitor, "chat on"), chat.GUEST_ON)
        self.assertEqual(len(self.model.woken), 4)
        self.model.answers.append("Why did the radio blush? It saw the antenna.")
        future, finish = self.chat.answer(PEER, "tell me a joke")
        self.assertEqual(finish(future.result()), "AI: Why did the radio blush? It saw the antenna.")

    def test_a_plain_message_never_has_it_loaded(self):
        self.model.where = "awake"
        self.chat.control(PEER, "chat on")
        self.guest.control(self.visitor, "chat on")
        self.model.woken.clear()
        self.why = "warm"       # no host reading decides this: the model is not there to be asked
        for where, line in (("asleep", chat.ASLEEP), ("failed", chat.NO_START), ("waking", chat.STARTING)):
            self.model.where = where
            with self.subTest(where=where):
                self.assertEqual(self.chat.answer(PEER, "tell me a joke"), line)
                self.assertEqual(self.guest.answer(self.visitor, "tell me a joke"), line)
        for where in ("asleep", "failed"):
            self.model.where = where
            self.assertEqual(self.chat.control(PEER, "chat"), chat.STATUS_ASLEEP)
            self.assertEqual(self.guest.control(self.visitor, "chat status"), chat.STATUS_ASLEEP)
        self.assertEqual((self.model.asked, self.model.woken), ([], []))
        self.assertEqual((self.chat.refused, self.guest.refused), (0, 0))
        # None of it joined a conversation.
        self.assertNotIn(PEER, self.chat.turns)
        self.assertEqual(self.guest.turns[self.visitor][1], ())
        # What code answers needs no model, so it is answered as before.
        self.assertEqual(self.chat.answer(PEER, "are you a robot"), chat.SELF)
        self.assertEqual(self.chat.answer(PEER, "what time is it"), chat.station_clock(1800000000))
        self.assertEqual(self.guest.answer(self.visitor, "what is the weather"), chat.NO_LIVE)
        self.assertEqual((self.model.asked, self.model.woken), ([], []))

    def test_a_question_that_finds_the_model_gone_is_told_to_send_chat_on(self):
        self.model.where = "awake"
        self.chat.control(PEER, "chat on")
        # A conversation long enough that the cut after an answer that did not come would shorten it.
        for number in range(6):
            self.model.answers.append(f"Answer number {number}, a sentence of ordinary length.")
            future, finish = self.chat.answer(PEER, f"question number {number} about something")
            self.assertTrue(finish(future.result()).startswith("AI: "))
        kept = self.chat.turns[PEER]
        self.assertEqual(len(kept[1]), 6)
        self.assertLess(len(chat._fit(kept[1], chat.TURNS // 2, chat.HISTORY_TOKENS // 2)), 6)
        for where, line in (("asleep", chat.ASLEEP), ("failed", chat.NO_START), ("waking", chat.STARTING)):
            with self.subTest(where=where):
                self.model.where = "awake"
                future, finish = self.chat.answer(PEER, "third")
                self.model.where = where        # the server answered that it holds no model
                self.assertEqual(finish(future.result()), line)
                # It read nothing, so the conversation is not cut and the line is no part of it.
                self.assertEqual(self.chat.turns[PEER], kept)
        self.assertEqual(self.chat.answered, 6)
        # A model that is there and gave no answer in time: as before, and less is kept.
        self.model.where = "awake"
        future, finish = self.chat.answer(PEER, "third")
        self.assertEqual(finish(future.result()), chat.NO_ANSWER)
        self.assertLess(len(self.chat.turns[PEER][1]), 6)

    def test_ready_means_loaded_and_room_for_an_answer(self):
        self.assertFalse(self.chat.ready())
        self.model.where = "awake"
        self.assertTrue(self.chat.ready())
        self.why = "warm"
        self.assertFalse(self.chat.ready())
        self.why, self.model.where = None, "waking"
        self.assertFalse(self.chat.ready())

    def test_chat_on_without_room_to_load_the_model_leaves_everything_as_it_was(self):
        self.load_why = "low on memory"
        line = chat.NO_ROOM.format(why="low on memory")
        self.assertEqual(self.chat.control(PEER, "chat on"), line)
        self.assertEqual(self.guest.control(self.visitor, "chat on"), line)
        self.assertEqual((self.model.woken, self.chat.on(PEER), self.guest.on(self.visitor)), ([], False, False))
        self.assertEqual(self.db.execute("SELECT count(*) FROM chat_optin").fetchone()[0], 0)
        self.assertEqual((self.chat.refused, self.guest.refused), (1, 1))
        # The same after a load that did not work.
        self.model.where = "failed"
        self.assertEqual(self.chat.control(PEER, "chat on"), line)
        self.assertEqual(self.model.woken, [])
        # Chat that was on stays on, and can still be turned off.
        self.model.where, self.load_why = "awake", None
        self.chat.control(PEER, "chat on")
        self.model.where, self.load_why = "asleep", "warm"
        self.assertEqual(self.chat.control(PEER, "chat on"), chat.NO_ROOM.format(why="warm"))
        self.assertTrue(self.chat.on(PEER))
        self.assertEqual(self.chat.control(PEER, "chat off"), chat.OFF)
        # A loaded model needs no room to be loaded, and neither does one that is being loaded.
        self.model.where = "awake"
        self.assertEqual(self.chat.control(PEER, "chat on"), chat.ON)
        self.model.where = "waking"
        self.assertEqual(self.guest.control(self.visitor, "chat on"), chat.GUEST_ON_STARTING)

    def test_a_full_house_and_a_station_with_chat_off_load_nothing(self):
        self.model.where = "awake"
        for n in range(chat.MAX_GUESTS):
            self.assertEqual(self.guest.control(f"{n:064x}", "chat on"), chat.GUEST_ON)
        self.model.where = "asleep"
        self.model.woken.clear()
        self.assertEqual(self.guest.control(self.visitor, "chat on"), chat.GUEST_FULL)
        self.offered = False
        self.assertEqual(self.chat.control(PEER, "chat on"), chat.UNAVAILABLE)
        self.assertEqual(self.guest.control(self.visitor, "chat on"), chat.UNAVAILABLE)
        self.assertEqual(self.chat.control(PEER, "chat off"), chat.OFF)
        self.assertEqual(self.model.woken, [])

    def test_a_model_object_that_cannot_say_counts_as_loaded(self):
        # The stand-ins of the other tests, and any model object of before, keep working unchanged.
        for model in (ScriptedModel(),
                      SimpleNamespace(state=lambda: "elsewhere", wake="no", calls=0, failed=0, last_seconds=None),
                      SimpleNamespace(state=lambda: None, wake=lambda system, room=None: object(), calls=0, failed=0,
                                      last_seconds=None)):
            talk = Chat(self.db, model, room=lambda: None, load_room=lambda: "low on memory")
            self.assertEqual((talk.model_state(), talk.model_loaded()), ("awake", True))
            self.assertEqual(talk.control(PEER, "chat on"), chat.ON)
            talk.idle()
            self.assertNotIn("model", talk.status())
        self.model.where = "asleep"
        self.assertEqual((self.chat.model_state(), self.chat.model_loaded()), ("asleep", False))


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

    def test_while_the_model_is_out_of_memory_measured_answers_still_come_and_the_rest_is_told_so(self):
        self.chat.model = sleeper = Sleeper()
        self.chat.load_room = lambda: None
        self.assertEqual(self.ask("chat on"), chat.ON_STARTING)
        self.assertEqual(self.ask("what is for dinner"), chat.STARTING)
        sleeper.where = "asleep"
        self.assertEqual(self.ask("what is for dinner"), chat.ASLEEP)
        self.assertTrue(self.ask("can you hear me?").startswith("Signal: via 2 repeaters"))
        self.assertEqual(self.ask("what is snr"), prompt.GLOSSARY["snr"])
        self.assertEqual(self.ask("are you a bot"), chat.SELF)
        self.assertEqual(self.ask("chat"), chat.STATUS_ASLEEP)
        self.assertEqual((sleeper.asked, self.topics, len(sleeper.woken)), ([], [], 1))
        sleeper.where = "awake"
        sleeper.answers.append("Tacos are popular in Austin.")
        future, finish = self.ask("what is for dinner")
        self.assertEqual(finish(future.result()), "AI: Tacos are popular in Austin.")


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

    def platform(self, own_room=False, **changes):
        """A worker as the service builds it, with a stand-in for the model server and a clock to set."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        token = Path(folder.name) / "token"
        token.write_text("t" * 64)
        db = connect()
        self.addCleanup(db.close)
        # The tick would ask the station's archive for its link-test feed. No test reads a real one.
        feed = patch("mesh_edge.archive_export.read_linktest", side_effect=OSError("no archive in a test"))
        feed.start()
        self.addCleanup(feed.stop)
        with patch.dict("os.environ", {"MESH_EDGE_PILOT_TOKEN_FILE": str(token)}):
            platform = Platform(db, config(wywo=True, meshdiag=False, **changes), lambda: 1800000000,
                                linktest_settings={"site": "G3"})
        self.addCleanup(platform.chat.close)
        self.addCleanup(platform.linktest_model.close)
        self.addCleanup(platform.worker.shutdown)
        server, model = Server(), platform.chat.model
        model.wake_request, model.rest_request, model.spawn = server.wake, server.rest, server.spawn
        self.now = 7000.0
        model.clock = lambda: self.now
        if not own_room:
            platform.chat.load_room = lambda: None
        return platform, server

    def test_the_service_loop_is_what_makes_the_worker_load_and_unload(self):
        from mesh_edge.service import serve

        class Stop(BaseException):
            pass

        platform, server = self.platform()
        tick, seen = platform.tick, []

        def once():
            tick()
            server.run()
            seen.append((platform.serving, platform.chat.model.state(), list(server.asked)))
            raise Stop

        platform.tick = once
        self.assertEqual((platform.serving, platform.chat.status()["model"]), (False, None))
        with tempfile.TemporaryDirectory() as folder:
            private = Path(folder) / "ipc"
            private.mkdir(mode=0o700)
            with patch.object(platform, "pilot", None), self.assertRaises(Stop):
                serve(platform, private / "edge.sock")
        # Inside the loop this worker is the service: what an earlier one left loaded is unloaded.
        self.assertEqual(seen, [(True, "asleep", [("unload", "qwen3-0.6b")])])
        self.assertEqual((platform.serving, platform.chat.status()["model"]), (False, None))

    def test_chat_on_asks_the_board_for_the_memory_a_load_takes(self):
        # The service's own check, as it is wired: nothing here hands the chat a check of the test's.
        platform, server = self.platform(own_room=True, model_id="tiny-test")
        platform.serving = True
        platform.tick()
        server.run()
        self.assertEqual(server.asked, [("unload", "tiny-test")])
        readings = {"mem_available_mib": chat.MIN_FREE_MIB + chat.LOAD_MIB - 1, "cpu_temp_c": 45.0, "cpu_load": 0.2}
        with patch("mesh_edge.chat.telemetry.host_values", return_value=readings), \
                patch("mesh_edge.chat.os.cpu_count", return_value=8):
            self.assertEqual(platform.chat.control(PEER, "chat on"), chat.NO_ROOM.format(why="low on memory"))
            self.assertEqual((server.jobs, platform.chat.on(PEER)), ([], False))
            readings["mem_available_mib"] += 1
            self.assertEqual(platform.chat.control(PEER, "chat on"), chat.ON_STARTING)
            server.run()
            self.assertEqual(server.asked[1:], [("load", "tiny-test", chat.SYSTEM, chat.WAKE_SECONDS)])
            # Loaded: an answer needs less than a load, and a second CHAT ON loads nothing.
            readings["mem_available_mib"] = chat.MIN_FREE_MIB
            self.assertEqual(platform.chat.control(PEER, "chat on"), chat.ON)
            server.run()
            self.assertEqual(server.asked[2:], [("keep", "tiny-test", chat.SYSTEM, chat.WAKE_SECONDS)])
            # If the server turns out to have lost it, that request has it loaded only with room for a load.
            server.holds = False
            self.assertEqual(platform.chat.control(PEER, "chat on"), chat.ON)
            server.run()
            self.assertEqual(([what[0] for what in server.asked[3:]], platform.chat.model.state()), (["keep"], "asleep"))

    def test_the_tick_unloads_whatever_else_is_switched_off(self):
        platform, server = self.platform()
        platform.serving = True
        platform.tick()
        server.run()
        platform.chat.control(PEER, "chat on")
        server.run()
        self.assertEqual(platform.chat.model.state(), "awake")
        # The operator turns the model off and the session is gone. The model still leaves memory.
        platform.config.ai = False
        self.now += chat.REST_SECONDS
        with patch.object(platform, "pilot", None):
            platform.tick()
        server.run()
        self.assertEqual([what[0] for what in server.asked], ["unload", "load", "unload"])

    def test_only_the_running_service_loads_the_model_and_only_for_chat_on(self):
        platform, server = self.platform()
        # Any other worker (a test, a command run by hand) counts the model as loaded and asks the
        # server for nothing, whatever it does.
        platform.tick()
        self.assertEqual(platform.chat.control(PEER, "chat on"), chat.ON)
        self.assertIsNone(platform.admin("linktest_status", {})["chat"]["model"])
        self.assertEqual((server.jobs, server.asked), ([], []))
        # The service: what an earlier worker left loaded is unloaded at the first tick, once.
        platform.serving = True
        platform.tick()
        platform.tick()
        server.run()
        self.assertEqual(server.asked, [("unload", "qwen3-0.6b")])
        status = platform.admin("linktest_status", {})["chat"]
        self.assertEqual((status["model"], status["loads"], status["unloads"], status["on"]), ("asleep", 0, 1, 1))
        # Chat that was saved as on has nothing loaded by itself, and neither has a plain message.
        self.assertEqual(platform.chat.answer(PEER, "tell me a joke"), chat.ASLEEP)
        self.assertEqual(platform.chat.control(PEER, "chat"), chat.STATUS_ASLEEP)
        self.assertEqual(server.jobs, [])
        self.assertEqual(platform.chat.control(PEER, "chat on"), chat.ON_STARTING)
        server.run()
        self.assertEqual(server.asked[1:], [("load", "qwen3-0.6b", chat.SYSTEM, chat.WAKE_SECONDS)])
        self.assertEqual(platform.admin("linktest_status", {})["chat"]["model"], "awake")
        platform.tick()
        self.assertEqual(server.jobs, [])
        # Naming the topic of a plain question is no reason to have the model loaded: it is not asked.
        self.assertFalse(platform.linktest_model.enabled)
        self.assertIsNone(platform.linktest_model.submit("where should i put my antenna", Headroom(900, True, True, True, True)))
        self.assertEqual(platform.linktest_model.status()["calls"], 0)

    def test_a_finding_is_no_reason_to_have_the_model_loaded(self):
        platform, server = self.platform()
        asked = []
        platform.model.enabled = True
        platform.model.query = lambda body: asked.append(body) or {"first": 1, "evidence": "E1"}
        metrics = {name: {"age_seconds": 1, "value": 0.1} for name in ("tx_airtime_pct", "rx_packets_per_min")}
        sample = {"values": {"mem_available_mib": 900, "thermal_throttled": 0, "memory_psi_some_pct": 0,
                             "power_ok": True}}

        def finding(number):
            return {"metrics": metrics, "findings": [
                {"finding_id": number, "last_observed": 1, "metric": "noise_floor_dbm", "baseline": -115,
                 "current_measurement": -108, "sample_count": 10}]}

        platform.serving = True
        platform.tick()
        server.run()
        with patch.object(platform.diag, "summary", return_value=finding(1)):
            platform.analyze(sample)
        self.assertIsNone(platform.analysis)
        self.assertEqual(platform.interpretation["source"], "deterministic")
        self.assertTrue(platform.interpretation["checks"])
        self.assertEqual(asked, [])
        self.assertEqual([what[0] for what in server.asked], ["unload"])
        # While someone chats the model is there. It still ranks nothing at a moment when a
        # chat question would be refused: the board short of what an answer needs.
        platform.chat.control(PEER, "chat on")
        server.run()
        why = ["low on memory"]
        platform.chat.room = lambda: why[0]
        with patch.object(platform.diag, "summary", return_value=finding(2)):
            platform.analyze(sample)
        self.assertEqual((platform.analysis, platform.interpretation["source"], asked), (None, "deterministic", []))
        # With room for an answer the same guard as before decides.
        why[0] = None
        with patch.object(platform.diag, "summary", return_value=finding(3)):
            platform.analyze(sample)
            self.assertEqual(platform.analysis.result(5)["source"], "local model")
        self.assertEqual(len(asked), 1)

    def test_the_services_own_ranking_request_tells_the_server_to_load_nothing(self):
        # The request as the service's own ranking sends it, down to the path, against a stand-in
        # for the connection. The server answers as the station's does when it holds no model.
        from mesh_edge import inference

        platform, server = self.platform()
        paths = []

        class Response:
            status = 400

            def read(self, limit=None):
                return b'{"error":{"code":400,"message":"model is not loaded"}}'

        class Connection:
            def __init__(self, host, port, timeout):
                paths.append((host, port))

            def request(self, method, path, body, headers):
                paths.append(path)

            def getresponse(self):
                return Response()

            def close(self):
                pass

        platform.model.enabled = True
        with patch.object(inference.http.client, "HTTPConnection", Connection):
            result = platform.model.explain("noise", -115, -108, 10, Headroom(900, True, True, True, True))
        self.assertEqual(paths, [("127.0.0.1", 8080), "/v1/chat/completions?autoload=false"])
        self.assertEqual(result["source"], "deterministic")


if __name__ == "__main__":
    unittest.main()
