import contextlib
import io
import json
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from mesh_edge.cli import main
from mesh_edge.linktest_replay import linktest_replay


ROOT = Path(__file__).resolve().parents[1]


class LinkTestReplayTests(unittest.TestCase):
    def test_prompt_pack_matches_brief_word_for_word(self):
        import meshdiag_prompt

        blocks = re.findall(r"~~~text\n(.*?)\n~~~", (ROOT / "llm-linktest-brief.md").read_text(), re.S)
        system, examples = blocks
        turns = [turn.split("\n--- assistant\n") for turn in examples.removeprefix("--- user\n").split("\n\n--- user\n")]
        self.assertEqual(meshdiag_prompt.SYSTEM, system)
        self.assertEqual(meshdiag_prompt.SHOTS, [tuple(turn) for turn in turns])

    def test_packaged_entry_point_needs_no_socket_model_or_radio(self):
        output = io.StringIO()
        with patch("socket.socket", side_effect=AssertionError("unexpected socket")), \
                patch("meshdiag_prompt.ask_model", side_effect=AssertionError("unexpected inference")), \
                contextlib.redirect_stdout(output):
            main(["linktest-replay", str(ROOT / "fixtures/linktest.jsonl"),
                  "--config", str(ROOT / "deploy/linktest.json")])
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[0]["action"], "claimed")
        self.assertEqual(rows[1]["action"], "ignore")
        self.assertIn("Pong, direct. I hear you at SNR", rows[2]["text"])
        self.assertTrue(rows[3]["text"].startswith("@[Sample Node] "))
        self.assertIn("PING = how well I hear you", rows[4]["text"])
        self.assertIn("can you hear me?", rows[4]["text"])
        self.assertNotIn("999", rows[-1]["text"])
        self.assertTrue(all(row["bytes"] == len(row["text"].encode()) and
                            row["rf_transmissions"] == 0 for row in rows))

    def test_fixture_trust_and_order(self):
        event = {"via":"dm", "text":"ping", "sender":"Fixture", "public_key":"17"*32, "timestamp":2}
        rows = list(linktest_replay(io.StringIO(json.dumps(event))))
        self.assertEqual(rows[0]["action"], "ignore")
        with self.assertRaises(ValueError):
            list(linktest_replay(io.StringIO(json.dumps(event)+"\n"+json.dumps(event | {"timestamp":1}))))
