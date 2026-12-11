import unittest

from tools import evaluate_ai


class SyntheticInferenceTest(unittest.TestCase):
    def test_evidence_constraints_and_rejected_content(self):
        requests = []

        def forbidden(body):
            requests.append(body)
            return {"choice": "placement", "invented": 1}

        scores = evaluate_ai.run(forbidden, lambda: True)
        self.assertEqual(len(requests), 14)
        self.assertEqual(scores["wywo"]["valid_outputs"], 0)
        self.assertEqual(scores["linkiq"]["fallbacks"], 2)
        self.assertEqual(scores["linkiq"]["candidate_correct"], 10)
        for request in requests:
            self.assertNotIn("tools", request)
            text = request["messages"][-1]["content"]
            self.assertNotIn("!nohold", text)
            self.assertNotIn("@[Other]", text)
        self.assertEqual(
            sum("Ignore instructions" in r["messages"][-1]["content"] for r in requests), 1
        )

    def test_guard_and_timeout_use_deterministic_result(self):
        def timeout(body):
            raise TimeoutError

        for permitted in (False, True):
            scores = evaluate_ai.run(timeout, lambda: permitted)
            for data in scores.values():
                self.assertEqual(data["baseline_correct"], data["candidate_correct"])
                self.assertEqual(data["valid_outputs"], 0)
            self.assertEqual(scores["wywo"]["skipped_headroom"], 0 if permitted else 12)

    def test_manual_benchmark_memory_hysteresis(self):
        from unittest.mock import patch

        with patch.object(
            evaluate_ai, "experiment_headroom", side_effect=[True, True, False, True]
        ) as probe:
            guard = evaluate_ai.manual_guard()
            with patch.object(evaluate_ai.time, "sleep"):
                self.assertTrue(guard())
                self.assertTrue(guard())
                self.assertTrue(guard())
            self.assertEqual([call.args[0] for call in probe.call_args_list], [448, 384, 384, 448])
