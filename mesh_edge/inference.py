"""Optional local ranking of prevalidated operator checks; numerical evidence stays in code."""

import http.client
import json
import math
import threading
import time
from dataclasses import dataclass


@dataclass
class Headroom:
    available_mib: float | None = None
    traffic_calm: bool | None = None
    thermal_ok: bool | None = None
    memory_ok: bool | None = None
    power_ok: bool | None = None


class ResourceGuard:
    def __init__(self):
        self.paused = True

    def allows(self, state):
        threshold = 448 if self.paused else 384
        value = state.available_mib
        self.paused = (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or value < threshold
            or any(
                v is not True
                for v in (
                    state.traffic_calm,
                    state.thermal_ok,
                    state.memory_ok,
                    state.power_ok,
                )
            )
        )
        return not self.paused


CHECKS = {
    "noise": (
        "compare measured noise over comparable hours",
        "inspect nearby electronics",
    ),
    "signal": (
        "inspect feedline and antenna connections",
        "compare a reference transmitter",
    ),
    "queue": (
        "inspect forwarding queue measurements",
        "compare observed traffic rates",
    ),
    "router_queue": (
        "inspect the local receive queue and CPU load",
        "compare the arrival rate during the same period",
    ),
    "traffic": (
        "compare local reception and duplicate rates",
        "check whether observation coverage changed",
    ),
    "memory": ("check available memory and swap use", "inspect service memory usage"),
    "temperature": (
        "inspect cooling and airflow",
        "compare CPU load over the same window",
    ),
}


# Added to the path of every request that asks the model for something, except the one that
# has it loaded for CHAT ON (mesh_edge/chat.py). The station's server holds a model only while
# someone chats, and loads the model a request names. With this it answers "model is not
# loaded" (HTTP 400) at once in place of loading it. A server that keeps its one model for
# good takes no notice of it. The health check and the unload request name no model to load,
# so they go without.
NO_LOAD = "?autoload=false"


def absent(status, raw):
    """Whether the server answered a NO_LOAD request by saying that it holds no such model."""
    return status == 400 and isinstance(raw, bytes) and b"not loaded" in raw


def query_local(body, *, autoload=False):
    """Have the model rank the checks. A finding is no reason to load it: see NO_LOAD.

    AUTOLOAD is for a run by hand (tools/evaluate_ai.py), which may have the model loaded.
    """
    client = http.client.HTTPConnection("127.0.0.1", 8080, timeout=6)
    try:
        client.request(
            "POST",
            "/v1/chat/completions" + ("" if autoload else NO_LOAD),
            json.dumps(body),
            {"Content-Type": "application/json"},
        )
        response = client.getresponse()
        raw = response.read(16385)
        if response.status != 200 or len(raw) > 16384:
            raise ValueError("local model response unavailable")
        return json.loads(json.loads(raw)["choices"][0]["message"]["content"])
    finally:
        client.close()


class Interpreter:
    def __init__(self, enabled=False, query=query_local, model_id="qwen3-0.6b"):
        self.enabled, self.query, self.model_id = enabled, query, model_id
        self.guard = ResourceGuard()
        self.busy = threading.Lock()
        self.skipped = 0
        self.latency = None

    def explain(self, category, baseline, current, samples, headroom):
        if (
            category not in CHECKS
            or any(type(x) not in (int, float) or not math.isfinite(x) for x in (baseline, current))
            or type(samples) is not int
            or samples <= 0
        ):
            return {"source": "deterministic", "checks": []}
        checks = CHECKS[category]
        result = {"source": "deterministic", "checks": list(checks), "evidence": ["E1"]}
        if (
            not self.enabled
            or not self.guard.allows(headroom)
            or not self.busy.acquire(blocking=False)
        ):
            self.skipped += 1
            return result
        start = time.monotonic()
        try:
            evidence = {
                "id": "E1",
                "category": category,
                "baseline": baseline,
                "current": current,
                "samples": samples,
            }
            schema = {
                "type": "object",
                "properties": {
                    "first": {"type": "integer", "enum": [0, 1]},
                    "evidence": {"type": "string", "enum": ["E1"]},
                },
                "required": ["first", "evidence"],
                "additionalProperties": False,
            }
            data = self.query(
                {
                    "model": self.model_id,
                    "messages": [
                        {
                            "role": "system",
                            "content": "Choose the first operator check for the supplied local finding. Cite its evidence ID.",
                        },
                        {
                            "role": "user",
                            "content": json.dumps({"evidence": evidence, "checks": checks}),
                        },
                    ],
                    "temperature": 0,
                    "max_tokens": 48,
                    "chat_template_kwargs": {"enable_thinking": False},
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {"name": "check_order", "schema": schema},
                    },
                }
            )
            if (
                isinstance(data, dict)
                and set(data) == {"first", "evidence"}
                and data["evidence"] == "E1"
                and type(data["first"]) is int
                and data["first"] in (0, 1)
            ):
                first = data["first"]
                result.update(source="local model", checks=[checks[first], checks[1 - first]])
            return result
        except (
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            OSError,
            http.client.HTTPException,
        ):
            return result
        finally:
            self.latency = round(time.monotonic() - start, 3)
            self.busy.release()
