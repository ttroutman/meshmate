"""Observe fallback topic choices in memory. No access to the radio or message store."""

import hashlib
import json
import math
import re
import time
from collections import Counter
from pathlib import Path

import meshdiag_prompt as prompt


# Frozen before the Dec 11 blind replay. The file includes the vocabulary, IDF,
# ridge coefficients, intercepts and minimum difference between the top scores.
WEIGHTS = Path(__file__).with_name("topic_tfidf.json")
SHA256 = "f8e4e15e0507229fba2bcd66393ddbf9a2b56107843803316d36b02f4347464c"


def _load():
    raw = WEIGHTS.read_bytes()
    if hashlib.sha256(raw).hexdigest() != SHA256:
        raise ValueError("Unexpected topic classifier weights")
    return json.loads(raw)


def _predict(model, text):
    words = re.findall("[a-z0-9]+", text.lower())
    line = " ".join(words)
    counts = Counter("w:" + word for word in words)
    counts.update("b:" + a + " " + b for a, b in zip(words, words[1:]))
    counts.update("c:" + line[i:i+3] for i in range(len(line) - 2))

    dot = [0.0] * len(model["labels"])
    square = 0.0
    for feature, count in counts.items():
        entry = model["lex"].get(feature)
        if entry is None:
            continue
        idf, weights = entry
        x = (1 + math.log(count)) * idf
        square += x * x
        for j, weight in enumerate(weights):
            dot[j] += weight * x
    norm = max(math.sqrt(square), 1e-10)
    scores = [value / norm + bias for value, bias in zip(dot, model["bias"])]
    best, second = sorted(range(len(scores)), key=scores.__getitem__, reverse=True)[:2]
    return model["labels"][best], scores[best] - scores[second]


class TopicShadow:
    """Session-thread counters only. No per-question history or saved predictions."""

    def __init__(self, available):
        self.available = available
        self.errors = 0
        self.total_us = self.max_us = 0
        self.counts = dict(skipped_pick=0, skipped_defer=0, same_topic=0, different_topic=0,
                           tfidf_only=0, qwen_only=0, both_deferred=0)
        try:
            self.model = _load()
        except (OSError, ValueError, MemoryError):
            self.model = None
            self.errors += 1

    def observe(self, question, label, *, submitted):
        if self.model is None or not self.available():
            return
        text = prompt.question(question)[3:]
        if not text:
            return
        start = time.perf_counter_ns()
        choice, gap = _predict(self.model, text)
        elapsed = (time.perf_counter_ns() - start) // 1000
        pick = choice in prompt.POINTERS and gap >= self.model["threshold"]
        answered = isinstance(label, str) and label in prompt.POINTERS
        if not submitted:
            outcome = "skipped_pick" if pick else "skipped_defer"
        elif pick and answered:
            outcome = "same_topic" if choice == label else "different_topic"
        elif pick:
            outcome = "tfidf_only"
        else:
            outcome = "qwen_only" if answered else "both_deferred"
        self.counts[outcome] += 1
        self.total_us += elapsed
        self.max_us = max(self.max_us, elapsed)

    def status(self):
        counts = self.counts.copy()
        total = sum(counts.values())
        picks = sum(counts[k] for k in ("skipped_pick", "same_topic", "different_topic", "tfidf_only"))
        return {"mode": "shadow", "ready": self.model is not None, "enabled": bool(self.available()),
                "observed": total, "would_pick": picks, "would_defer": total - picks,
                "outcomes": counts, "errors": self.errors,
                "mean_us": round(self.total_us / total) if total else None,
                "max_us": self.max_us if total else None}
