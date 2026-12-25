"""One optional, bounded localhost model job: naming the topic of a plain-word question.

Here the model writes nothing a user reads. Notes on a measured line are sentences code
has judged true of the measurements, taken in a fixed order (safe_options). The one place
where it does write for a person is the chat that person turns on (mesh_edge/chat.py).
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import http.client
import json
import math
import os
from pathlib import Path
import re
import threading
import time

import meshdiag_prompt as prompt

from .inference import NO_LOAD, ResourceGuard, absent


def _valid(value):
    return type(value) in (int, float) and math.isfinite(value)


def _vmstat():
    try:
        fields = dict(line.split() for line in Path("/proc/vmstat").read_text().splitlines())
        return tuple(int(fields[k]) for k in ("pswpin", "pswpout", "pgmajfault", "pgscan_direct"))
    except (OSError, ValueError, KeyError):
        return None


def _supply(values):
    if type(values.get("power_ok")) is bool:
        return "verified" if values["power_ok"] else "limited"
    # A USB *source* port and its advertised 0 V when idle are not G3 input rail readings.
    for battery in Path("/sys/class/power_supply").glob("*"):
        try:
            if (battery / "type").read_text().strip() not in ("Battery", "UPS"):
                continue
            scope = battery / "scope"
            if scope.is_file() and scope.read_text().strip() == "Device":
                continue
            capacity = int((battery / "capacity").read_text().strip())
            if capacity <= 20:
                return "limited"
            if not 0 <= capacity <= 100:
                return "unknown"
        except (OSError, ValueError):
            return "unknown"
    return "unmetered"


@dataclass(frozen=True)
class DemandHeadroom:
    available_mib: float | None
    traffic_calm: bool
    thermal_ok: bool
    memory_ok: bool
    supply: str
    pressure_source: str
    stamp: float


class DemandGuard:
    """Observe the regular sampling tick; only an addressed request may submit inference."""

    def __init__(self, *, counters=_vmstat, supply=_supply, clock=time.monotonic):
        self.counters, self.supply, self.clock = counters, supply, clock
        self.previous = self.latest = None

    def sample(self, values, *, tx_pct, rx_rate, burst, busy_pct):
        stamp = self.clock()
        counters = self.counters()
        psi = values.get("memory_psi_some_pct")
        source, memory_ok = "unavailable", False
        if _valid(psi):
            source, memory_ok = "kernel PSI", 0 <= psi < 1
        elif self.previous and counters:
            last, previous = self.previous
            dt = stamp - last
            if 5 <= dt <= 65:
                delta = tuple(v - p for v, p in zip(counters, previous))
                source = "vmstat swap, major faults and direct reclaim"
                memory_ok = (all(v >= 0 for v in delta) and delta[0] == delta[1] == delta[3] == 0
                             and delta[2] <= dt * 2)
        self.previous = (stamp, counters) if counters else None
        temp, load = values.get("cpu_temp_c"), values.get("cpu_load")
        cooling = values.get("cpu_cooling_state")
        throttled = values.get("thermal_throttled")
        thermal_ok = (_valid(temp) and 0 <= temp < 55 and (cooling == 0 or throttled == 0)
                      and cooling in (None, 0) and throttled in (None, 0))
        queue = values.get("router_queue_depth")
        traffic_ok = (_valid(tx_pct) and _valid(busy_pct) and 0 <= tx_pct < busy_pct
                      and _valid(rx_rate) and rx_rate >= 0 and burst is False and queue == 0
                      and _valid(load) and 0 <= load < (os.cpu_count() or 1) / 2)
        self.latest = DemandHeadroom(values.get("mem_available_mib"), traffic_ok, thermal_ok, memory_ok,
                                     self.supply(values), source, stamp)
        return self.latest


def safe_options(facts, room):
    """Notes that are true of FACTS, the most useful first. No numbers are generated.

    The measured line already says whose signal a last-hop reading is, so no note
    repeats it. The caller sends the first note, so the order here is the choice.
    """
    if not isinstance(facts, str) or type(room) is not int or not 30 <= room <= 110:
        return ()
    lines = {}
    for line in facts.splitlines():
        key, sep, value = line.partition(": ")
        if sep and key not in lines:
            lines[key] = value
    if lines.get("cmd") == "ask" and prompt.steering(lines.get("q", "")):
        return ()
    snr = lines.get("snr", "none")
    usual, here, shown = lines.get("usual", ""), lines.get("here", ""), lines.get("shown", "")
    direct = lines.get("link", "").startswith("direct;")
    weak = direct and snr.endswith((" EDGE", " MARGINAL"))
    notes = [note for applies, note in (
        (weak, "Try the antenna higher or with a clearer view."),
        (direct and usual.endswith(" WORSE"), "This reading is weaker than your usual on this route."),
        (lines.get("acks", "").endswith(" NOACK"), "Some of my recent replies to you were not confirmed."),
        # The health line already says how far the noise is above its usual level.
        (here.endswith((" NOISY", " NOISY BUSY")) and "7-day median" not in shown,
         "Noise is raised here, so weak signals are harder to hear."),
        (here.endswith(" BUSY"), "This station has been busy transmitting on the mesh lately."),
        (lines.get("repeaters", "").endswith(" STALE"), "A repeater on this route has been quiet for longer than usual."),
        (lines.get("hops", "").endswith(" AMBIG"), "More than one repeater ID starts that way, so I can't tell which."),
        (direct and usual.endswith(" BETTER"), "This reading is stronger than your usual on this route."),
        (lines.get("asym", "").endswith(" ASYM"), "The two directions of this link measured differently."),
        (direct and snr != "none", "How you hear me may differ."),
    ) if applies]
    return tuple(note for note in notes if not prompt.problem(note, facts, room))


# How sure the model must be of a label. The figure is the probability it gave the label
# before the grammar narrowed its choice, so a label the grammar forced on it scores near 0.
SURE = 0.70     # at or above: the topic is answered
GUESS = 0.30    # from here to SURE: the topic is named in the pointer, not answered
RUNNER_UP = 0.10
Unsure = prompt.Unsure

_ask_probabilities = True   # cleared if the server refuses the option, and the label is then taken as is


def _query(question, model_id):
    """Ask the local server for one topic label. The grammar allows nothing else.

    Returns the reply text, or (text, per-token probabilities) when the server reports them.
    """
    global _ask_probabilities
    # Local HTTPConnection never follows redirections or honors environment proxies.
    # Temperature 0: the same question gets the same label every time.
    body = {"model": model_id, "messages": prompt.topic_messages(question), "grammar": prompt.topic_grammar(),
            "max_tokens": 8, "temperature": 0, "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": False}}
    for _ in range(2):
        asked = _ask_probabilities
        if asked:
            body.update(logprobs=True, top_logprobs=8)
        else:
            body.pop("logprobs", None), body.pop("top_logprobs", None)
        conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=6)
        try:
            # A topic label is no reason to have the model loaded (mesh_edge/inference.py).
            conn.request("POST", "/v1/chat/completions" + NO_LOAD, json.dumps(body),
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            raw = response.read(16385)
        finally:
            conn.close()
        if absent(response.status, raw):
            return None
        if response.status == 400 and asked:
            _ask_probabilities = False
            continue
        if response.status != 200 or len(raw) > 16384:
            return None
        choice = json.loads(raw)["choices"][0]
        steps = (choice.get("logprobs") or {}).get("content") if isinstance(choice.get("logprobs"), dict) else None
        text = choice["message"]["content"]
        return (text, steps) if isinstance(steps, list) and steps else text
    return None


def _spelled(token):
    """The label a token spells or starts, when exactly one fits."""
    piece = token.strip().strip('"').strip() if isinstance(token, str) else ""
    fits = [label for label in (*prompt.TOPICS, "none") if label.startswith(piece)] if len(piece) > 1 else []
    return fits[0] if len(fits) == 1 else None


def _confidence(steps):
    """(probability of the whole reply, {label: probability} weighed at the label) or (None, {})."""
    try:
        if not isinstance(steps, list) or not steps:
            return None, {}
        total = sum(step["logprob"] for step in steps)
        if not _valid(total):
            return None, {}
        weighed = {}
        for step in steps:
            if _spelled(step["token"]):
                for other in step.get("top_logprobs") or ():
                    label = _spelled(other.get("token"))
                    if label and _valid(other.get("logprob")):
                        weighed[label] = weighed.get(label, 0.0) + math.exp(min(0.0, other["logprob"]))
                break
        return math.exp(min(0.0, max(total, -700.0))), weighed
    except (TypeError, KeyError, AttributeError, ValueError, OverflowError):
        return None, {}


class LocalLinkModel:
    """Place a plain-word question the keyword table could not: one label, or nothing.

    The future gives a topic to answer, an Unsure pair to name in the pointer, or None.

    The model writes no text for users. It returns an optional Future. SQLite, radio
    and command state stay on the caller thread.
    """

    def __init__(self, model_id="qwen3-0.6b", *, enabled=True, model_lock=None, query=_query):
        self.model_id, self.enabled, self.query = model_id, enabled, query
        self.guard = ResourceGuard()
        self.lock = model_lock if model_lock is not None else threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="link-topic")
        self.skipped = 0
        self.calls = 0
        self.accepted = 0
        self.unsure = 0
        self.graded = 0
        self.last_seconds = self.last_confidence = None
        self.supply = self.pressure_source = None

    def submit(self, question, headroom):
        wanted = (self.enabled and isinstance(question, str) and bool(question.strip())
                  and not prompt.steering(question) and not prompt.small_talk(question))
        if isinstance(headroom, DemandHeadroom):
            self.supply, self.pressure_source = headroom.supply, headroom.pressure_source
            cutoff = 448 if self.guard.paused else 384
            allowed = (0 <= time.monotonic() - headroom.stamp <= 35 and _valid(headroom.available_mib)
                       and headroom.available_mib >= cutoff and headroom.traffic_calm and headroom.thermal_ok
                       and headroom.memory_ok and headroom.supply in ("verified", "unmetered"))
            self.guard.paused = not allowed
        else:
            allowed = headroom is not None and self.guard.allows(headroom)
        if not wanted or not allowed or not self.lock.acquire(blocking=False):
            self.skipped += 1
            return None
        try:
            result = self.pool.submit(self._label, question)
        except RuntimeError:
            self.lock.release()
            return None
        self.calls += 1
        result.add_done_callback(lambda future: self.lock.release())
        return result

    def _label(self, question):
        start = time.monotonic()
        try:
            raw = self.query(question, self.model_id)
        except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, IndexError):
            return None
        finally:
            self.last_seconds = time.monotonic() - start
        steps = None
        if isinstance(raw, tuple) and len(raw) == 2:
            raw, steps = raw
        try:
            label = json.loads(raw) if isinstance(raw, str) else None
        except ValueError:
            return None
        if not isinstance(label, str) or label not in prompt.TOPICS:
            return None
        sure, weighed = _confidence(steps) if steps is not None else (None, {})
        self.last_confidence = sure
        if sure is not None:
            self.graded += 1
        # The help line is itself a pointer, so a leaning towards it is enough to send it.
        if sure is None or sure >= SURE or (label == "help" and sure >= GUESS):
            self.accepted += 1
            return label
        if sure < GUESS:
            return None
        self.unsure += 1
        others = sorted(((p, name) for name, p in weighed.items()
                         if name != label and name in prompt.POINTERS and p >= RUNNER_UP), reverse=True)
        return Unsure(label, others[0][1] if others else None)

    def status(self):
        return {"enabled": self.enabled, "model": self.model_id, "paused": self.guard.paused,
                "calls": self.calls, "accepted": self.accepted, "unsure": self.unsure, "graded": self.graded,
                "skipped": self.skipped, "last_seconds": self.last_seconds, "last_confidence": self.last_confidence, "supply": self.supply, "pressure_source": self.pressure_source}

    def close(self):
        self.enabled = False
        self.pool.shutdown(wait=False, cancel_futures=True)
