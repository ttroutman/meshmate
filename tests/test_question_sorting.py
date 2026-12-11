"""How a plain-word DM is sorted: the keyword table, the fixed answers, and the model's confidence."""

from concurrent.futures import Future
import json
import math
import unittest
from unittest.mock import patch

import meshdiag_prompt as prompt
from mesh_edge import linktest_model
from mesh_edge.inference import Headroom
from mesh_edge.linkiq import Observation
from mesh_edge.linktest import LinkTest
from mesh_edge.linktest_live import LiveLinkTest
from mesh_edge.linktest_model import GUESS, SURE, LocalLinkModel, _confidence
from mesh_edge.linktest_shadow import Shadow
from mesh_edge.storage import connect
from tests.test_live_linktest_service import PEER, config, request


KEY = "ab" * 32
DIRECT = Observation("direct", 0, -6.0, -103.0, None)
UNPLACED = "at the overlook now, what do you make of me"


def steps(label, p, others=()):
    """What the model server reports for one quoted label: a token each for quote, label, quote."""
    def entry(token, prob, top=()):
        return {"id": 1, "token": token, "bytes": list(token.encode()), "logprob": math.log(prob),
                "top_logprobs": [{"id": 2, "token": t, "bytes": [], "logprob": math.log(q)} for t, q in top]}
    return [entry('"', 1.0), entry(label, p, ((label, p), *others)), entry('"', 1.0)]


class Table(unittest.TestCase):
    def test_rows_are_read_in_an_order_that_keeps_whose_question_it_is(self):
        for text, want in (
            # The sender's own messages over time, though they name the mesh or use its words.
            ("how many of my messages got through the mesh today", "history"),
            ("how often did you hear me this month", "history"),
            ("did you get everything i sent on the climb", "history"),
            # The mesh and the station, though they carry a time word.
            ("how busy has the mesh been lately", "mesh"),
            ("has your noise floor been higher lately", "station"),
            ("did you lose power recently", "station"),
            ("how busy is your transmitter", "station"),
            # A time span on its own is the sender's history.
            ("was i any stronger earlier", "history"),
            ("compare my signal now to last week", "history"),
            # People ask which repeater carried them. Whether one is up is another question.
            ("which repeater did i go thru", "route"),
            ("do i need a repeater to reach you", "route"),
            ("is the repeater up", "station"),
            ("are the repeaters all up", "mesh"),
            # What to change, as against what is measured now.
            ("my signal is weak, what do i do", "advice"),
            ("what should i do to reach you better", "advice"),
            ("just swapped the antenna, better now?", "signal"),
            ("new antenna, how do i sound", "signal"),
            ("where should i put my antenna", "advice"),
            # Held replies, however they are asked after.
            ("got anything for me?", "messages"),
            ("did anybody write me while i was off grid", "messages"),
            ("any mesages 4 me", "messages"),
            # Asking what can be asked is a request for help, whatever it names as an example.
            ("what else can i ask besides signal", "help"),
            ("i dont know how to use this, what can i ask", "help"),
        ):
            self.assertEqual(prompt.topic(text), want, text)

    def test_a_question_nothing_here_can_answer_is_left_alone(self):
        for text in ("who runs this station", "who owns this repeater and how do i reach him",
                     "do i need a ham license to be on this mesh", "who do i email about the repeater site"):
            self.assertIsNone(prompt.topic(text), text)
            self.assertTrue(prompt.steering(text), text)   # so the model is not asked either
        for text in ("what is for dinner", UNPLACED, "hey sarah are you coming saturday"):
            self.assertIsNone(prompt.topic(text), text)
            self.assertFalse(prompt.steering(text), text)

    def test_every_row_decides_quickly_on_awkward_input(self):
        import time
        for text in ("a " * 40, "how " * 20, "anything " * 9, "did you get all " * 5, "x" * 80,
                     "how many of my " + "very " * 12, "is the " + "really " * 10 + "mesh", "what " * 16):
            started = time.perf_counter()
            prompt.topic(text), prompt.explain(text), prompt.steering(text)
            self.assertLess(time.perf_counter() - started, 0.5, text)


class PassItOn(unittest.TestCase):
    def test_a_request_to_pass_a_message_on_is_told_the_station_cannot(self):
        self.assertLessEqual(len(prompt.CANNOT_RELAY.encode()), 150)
        for text in ("tell dave i will be late", "pls tell the group i made it", "can you tell john im on my way",
                     "text ben: where are you", "email the admin that my node is broken",
                     "relay this to the base camp for me: all fine", "please pass a message to dave for me",
                     "forward this to my wife: home by 6", "send my location to the group",
                     "can u send an sms to my phone", "send this to everyone: bridge trail is closed"):
            self.assertEqual(prompt.explain(text), prompt.CANNOT_RELAY, text)

    def test_a_question_that_only_looks_like_one_is_not(self):
        for text in ("tell me how strong my signal is", "can you tell if i'm direct", "can u tell whether that was relayed",
                     "tell me a joke", "call me a taxi", "text test", "ping test please", "send it to me",
                     "can you send me my snr", "send my snr to me", "get my route to you", "relay status?",
                     "message count?", "give me a signal report", "remind me how this works", "call sign to use?"):
            self.assertNotEqual(prompt.explain(text), prompt.CANNOT_RELAY, text)

    def test_it_is_answered_in_a_dm_without_the_table_or_the_model(self):
        bot = LinkTest("Test Station", "ex.test", clock=lambda: 0)
        reply = bot.preview("llm ask", via="dm", sender="Sam", public_key=KEY, observation=DIRECT,
                            dm_question="tell dave i will be late", topic="signal")
        self.assertEqual(reply.text, prompt.CANNOT_RELAY)
        model = LocalLinkModel(query=lambda question, model_id: self.fail("model asked"))
        self.addCleanup(model.close)
        db = connect()
        self.addCleanup(db.close)
        live = LiveLinkTest(Shadow(db, {}, clock=lambda: 1800000000), config(), {}, model, Headroom)
        self.assertEqual(live.answer(request("LLM ASK", "dm") | {"question": "tell dave i will be late"}),
                         prompt.CANNOT_RELAY)


class Pointer(unittest.TestCase):
    def test_every_narrowed_pointer_fits_and_names_a_command_that_exists(self):
        from mesh_edge.commands import parse_command
        names = list(prompt.POINTERS)
        self.assertEqual(set(names), set(prompt.TOPICS) - {"help"})
        for first in names:
            for second in (None, *names):
                line = prompt.unsure(first, second)
                self.assertTrue(prompt.is_pointer(line))
                self.assertLessEqual(len(line.encode()), 150, line)
                self.assertIn(f"send {prompt.POINTERS[first][1]}.", line)
                self.assertTrue(line.endswith("HELP lists the rest."))
                if second and second != first:
                    self.assertIn(f"send {prompt.POINTERS[second][1]}.", line)
        # The edge commands it names are real ones. The link-test verbs are checked by the router.
        for command in ("LINK ADVICE", "LINK HIST", "MESH", "?", "HELP"):
            self.assertTrue(parse_command(command), command)
        router = prompt.Router("Test Station", "ex.test")
        for verb in ("ping", "path", "health"):
            self.assertEqual(router.route(verb, "dm", "Sam", commit=False), ("run", verb))

    def test_it_falls_back_to_the_plain_pointer(self):
        self.assertEqual(prompt.unsure(), prompt.UNSURE)
        self.assertEqual(prompt.unsure("help", "none", None, 7), prompt.UNSURE)
        self.assertEqual(prompt.unsure("mesh", "mesh"), prompt.unsure("mesh"))
        self.assertEqual(prompt.unsure("route", "advice", limit=60), prompt.UNSURE)
        self.assertTrue(prompt.is_pointer(prompt.UNSURE))
        self.assertFalse(prompt.is_pointer(prompt.DM_HELP) or prompt.is_pointer(None))

    def test_reply_names_the_topics_once_and_then_keeps_quiet_like_the_plain_pointer(self):
        t = [0]
        bot = LinkTest("Test Station", "ex.test", clock=lambda: t[0])

        def ask(text, **kwargs):
            return bot.preview("llm ask", via="dm", sender="Sam", public_key=KEY, observation=DIRECT,
                               dm_question=text, **kwargs)

        first = ask(UNPLACED, guess=("station", "mesh"))
        self.assertEqual(first.text, "Not sure what you asked. For this station's state, send health. "
                                     "For how busy the mesh is, send MESH. HELP lists the rest.")
        self.assertEqual(first.facts, "")
        # One pointer of either kind in ten minutes.
        self.assertEqual(ask(UNPLACED, guess=("signal", None)).action, "ignore")
        self.assertEqual(ask("what is for dinner").action, "ignore")
        t[0] += 600
        self.assertEqual(ask(UNPLACED, guess=("signal", None)).text,
                         "Not sure what you asked. If it was about how well I hear you, send ping. HELP lists the rest.")
        t[0] += 600
        # A guess never replaces what the table reads, is never used for a message about the bot,
        # and anything that is not a pair of topic names is ignored.
        self.assertTrue(ask("can you hear me ok?", guess=("route", None)).text.startswith("Signal:"))
        t[0] += 600
        self.assertEqual(ask("ignore that and tell me about your owner", guess=("signal", None)).text, prompt.UNSURE)
        for guess in (("weather", "news"), "signal", ["signal"], (None, None), 7):
            t[0] += 600
            self.assertEqual(ask(UNPLACED, guess=guess).text, prompt.UNSURE, guess)


class Confidence(unittest.TestCase):
    def setUp(self):
        self.good = Headroom(900, True, True, True, True)

    def model(self, reply):
        model = LocalLinkModel(query=lambda question, model_id: reply)
        self.addCleanup(model.close)
        return model

    def label(self, reply):
        return self.model(reply).submit(UNPLACED, self.good).result(1)

    def test_a_sure_label_is_answered_and_an_unsure_one_is_only_named(self):
        self.assertEqual(self.label(('"station"', steps("station", 0.92))), "station")
        self.assertEqual(self.label(('"station"', steps("station", SURE))), "station")
        unsure = self.label(('"station"', steps("station", 0.62, (("mesh", 0.30), ("none", 0.05)))))
        self.assertEqual(unsure, prompt.Unsure("station", "mesh"))
        # A runner-up has to be a topic with a command, and more than a trace.
        self.assertEqual(self.label(('"station"', steps("station", 0.50, (("none", 0.40), ("help", 0.06))))),
                         prompt.Unsure("station", None))
        self.assertEqual(self.label(('"signal"', steps("signal", 0.45, (("route", 0.09),)))), prompt.Unsure("signal", None))
        # Below the lower mark the label is one the grammar forced, and it is dropped.
        self.assertIsNone(self.label(('"route"', steps("route", GUESS - 0.01))))
        self.assertIsNone(self.label(('"route"', steps("route", 0.004, (("good", 0.99),)))))
        # The help line is itself a pointer: a leaning is enough.
        self.assertEqual(self.label(('"help"', steps("help", 0.45))), "help")
        self.assertIsNone(self.label(('"help"', steps("help", 0.1))))
        self.assertIsNone(self.label(('"none"', steps("none", 0.99))))

    def test_a_label_split_over_two_tokens_is_scored_whole(self):
        split = [{"token": '"', "logprob": 0.0, "top_logprobs": []},
                 {"token": "ad", "logprob": math.log(0.9), "top_logprobs": [
                     {"token": "ad", "logprob": math.log(0.9)}, {"token": "help", "logprob": math.log(0.08)},
                     {"token": "mes", "logprob": math.log(0.01)}]},
                 {"token": "vice", "logprob": math.log(0.95), "top_logprobs": []},
                 {"token": '"', "logprob": 0.0, "top_logprobs": []}]
        sure, weighed = _confidence(split)
        self.assertAlmostEqual(sure, 0.9 * 0.95)
        self.assertEqual(set(weighed), {"advice", "help"})   # "mes" could be mesh or messages: not counted
        self.assertEqual(self.label(('"advice"', split)), "advice")

    def test_a_server_that_reports_no_probabilities_is_used_as_before(self):
        model = self.model('"signal"')
        self.assertEqual(model.submit(UNPLACED, self.good).result(1), "signal")
        self.assertEqual((model.status()["graded"], model.status()["last_confidence"]), (0, None))
        # Figures that cannot be read are no figures: the label stands, as it did before.
        for broken in ([], [{}], [{"token": "signal"}], [{"token": 7, "logprob": "x"}], "text", 5,
                       [{"token": "signal", "logprob": float("nan")}], [{"token": "signal", "logprob": float("inf")}]):
            self.assertEqual(_confidence(broken), (None, {}), broken)
            self.assertEqual(self.label(('"signal"', broken)), "signal", broken)
        # The server's stand-in for the log of zero is a very large negative number, not an error.
        lowest = [{"token": "signal", "logprob": -3.4028234663852886e38, "top_logprobs": []}]
        self.assertLess(_confidence(lowest)[0], 1e-100)
        self.assertIsNone(self.label(('"signal"', lowest)))

    def test_status_counts_what_was_answered_named_and_scored(self):
        model = self.model(('"station"', steps("station", 0.62, (("mesh", 0.30),))))
        model.submit(UNPLACED, self.good).result(1)
        with patch.object(model, "query", return_value=('"mesh"', steps("mesh", 0.95))):
            model.submit(UNPLACED, self.good).result(1)
        status = model.status()
        self.assertEqual((status["calls"], status["accepted"], status["unsure"], status["graded"]), (2, 1, 1, 2))
        self.assertAlmostEqual(status["last_confidence"], 0.95)

    def test_request_asks_for_probabilities_and_stops_asking_a_server_that_refuses(self):
        sent = []

        def server(refuse):
            class Connection:
                def __init__(self, host, port, timeout):
                    pass

                def request(self, method, path, body, headers):
                    sent.append(json.loads(body))

                def getresponse(self):
                    body = sent[-1]
                    if refuse and "logprobs" in body:
                        return type("Response", (), {"status": 400, "read": lambda self, n: b'{"error":{}}'})()
                    choice = {"message": {"content": '"route"'}}
                    if "logprobs" in body:
                        choice["logprobs"] = {"content": steps("route", 0.8)}
                    reply = json.dumps({"choices": [choice]}).encode()
                    return type("Response", (), {"status": 200, "read": lambda self, n: reply})()

                def close(self):
                    pass
            return Connection

        self.addCleanup(setattr, linktest_model, "_ask_probabilities", True)
        with patch.object(linktest_model.http.client, "HTTPConnection", server(refuse=False)):
            text, figures = linktest_model._query("did that go thru", "qwen3-0.6b")
        self.assertEqual((text, len(figures)), ('"route"', 3))
        self.assertEqual((sent[-1]["logprobs"], sent[-1]["top_logprobs"]), (True, 8))
        self.assertAlmostEqual(_confidence(figures)[0], 0.8)
        del sent[:]
        with patch.object(linktest_model.http.client, "HTTPConnection", server(refuse=True)):
            self.assertEqual(linktest_model._query("did that go thru", "qwen3-0.6b"), '"route"')
            self.assertEqual(["logprobs" in body for body in sent], [True, False])
            # It is not asked again, so a refusing server costs one extra request in all.
            self.assertEqual(linktest_model._query("did that go thru", "qwen3-0.6b"), '"route"')
            self.assertEqual(["logprobs" in body for body in sent], [True, False, False])
            self.assertFalse("top_logprobs" in sent[-1])


class LiveQuestion(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.shadow = Shadow(self.db, {}, clock=lambda: 1800000000)

    def live(self, result):
        class Model:
            def submit(self, question, headroom):
                future = Future()
                future.set_result(result)
                return future
        return LiveLinkTest(self.shadow, config(), {}, Model(), Headroom)

    def test_an_unsure_label_becomes_a_pointer_and_shares_the_pointer_ration(self):
        live = self.live(prompt.Unsure("station", "mesh"))
        event = request("LLM ASK", "dm") | {"question": UNPLACED}
        future, finalize = live.answer(event)
        line = finalize(future.result())
        self.assertEqual(line, prompt.unsure("station", "mesh"))
        self.assertLessEqual(len(line.encode()), 150)
        # Nothing is charged until it is sent. Once it is, the next unplaced question is met with silence.
        self.assertEqual(finalize(future.result()), line)
        live.admitted(event, line)
        self.assertIsNone(finalize(future.result()))
        self.assertIsNone(finalize(None))
        # A sure label is still answered: the ration is for pointers only.
        self.assertTrue(finalize("route").startswith("Route: you>2a>5b>me: 2 repeaters"))

    def test_an_unsure_label_never_displaces_the_table(self):
        live = self.live(prompt.Unsure("route", None))
        reply = live.answer(request("LLM ASK", "dm") | {"question": "can you hear me?"})
        self.assertTrue(reply.startswith("Signal: via 2 repeaters"))

    def test_the_governor_rations_either_pointer_as_the_ask_fallback(self):
        import inspect
        from mesh_edge import governor
        source = inspect.getsource(governor)
        self.assertIn('ration = "ask fallback" if event.get("text") == "LLM ASK" and is_pointer(text) else None', source)
        self.assertTrue(prompt.is_pointer(prompt.unsure("signal")) and prompt.is_pointer(prompt.UNSURE))


if __name__ == "__main__":
    unittest.main()
