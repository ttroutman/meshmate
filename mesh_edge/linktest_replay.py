"""Offline link-test previews. The caller supplies synthetic or sanitized fixture inputs."""

from dataclasses import asdict
import json
import math
from pathlib import Path

from .linkiq import observation_fields
from .linktest import LinkTest
from .transports import ReplayTransport


def read_config(config_path):
    settings = json.loads(Path(config_path).read_text(encoding="utf8")) if config_path else {}
    if not isinstance(settings, dict) or settings.keys() - {"bot_name", "source_link", "site", "other_bots"}:
        raise ValueError("invalid link-test config")
    return settings


def linktest_replay(stream, config_path=None):
    settings = read_config(config_path)
    now = [0.0]
    worker = LinkTest(clock=lambda: now[0], **settings)
    for line, event in enumerate(ReplayTransport.events(stream), 1):
        stamp = event.get("timestamp")
        if type(stamp) not in (int, float) or not math.isfinite(stamp) or not now[0] <= stamp <= 4102444800:
            raise ValueError(f"line {line}: expected an ordered Unix timestamp")
        now[0] = stamp
        measurement = event.get("measurement")
        if measurement is not None and not isinstance(measurement, dict):
            raise ValueError(f"line {line}: expected measurement object")
        observation = observation_fields(measurement) if measurement else None
        context = event.get("context", {})
        if not isinstance(context, dict):
            raise ValueError(f"line {line}: expected context object")
        if type(event.get("text")) is not str or type(event.get("sender")) is not str:
            raise ValueError(f"line {line}: expected text and sender")
        preview = worker.preview(
            event["text"], via=event.get("via"), sender=event["sender"],
            public_key=event.get("public_key") if event.get("verified") is True else None,
            channel=event.get("channel"), public_channel=event.get("public_channel") is True,
            observation=observation, context=context,
            candidate_note=event.get("candidate_note"),
        )
        yield {**asdict(preview), "line": line, "bytes": len(preview.text.encode()), "rf_transmissions": 0}
