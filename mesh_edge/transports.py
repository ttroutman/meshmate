"""Replay transports have no network or hardware dependencies."""

import json


class FakeTransport:
    simulated = True

    def __init__(self, outcome="ack"):
        self.outcome = outcome
        self.sent = []

    def simulate(self, token, text, on_ack):
        self.sent.append((token, text))
        if self.outcome == "ack":
            on_ack(token)
        elif self.outcome == "error":
            raise OSError("simulated transport failure")


class ReplayTransport(FakeTransport):
    @staticmethod
    def events(stream):
        line_no = 0
        while raw := stream.readline(16385):
            line_no += 1
            if len(raw) > 16384 or len(raw.encode("utf8")) > 16384:
                raise ValueError(f"line {line_no} too long")
            try:
                event = json.loads(raw)
            except ValueError:
                raise ValueError(f"invalid JSON at line {line_no}") from None
            if not isinstance(event, dict):
                raise ValueError(f"expected object at line {line_no}")
            yield event

    def simulate(self, token, text, on_ack):
        super().simulate(token, text, on_ack)
        self.sent.clear()


def resolve_prefix(prefix, keys):
    """Resolve an abbreviated transport key only against a complete, trusted roster."""
    if not isinstance(prefix, bytes) or not 1 <= len(prefix) <= 32:
        return None
    matches = {
        key for key in keys if isinstance(key, bytes) and len(key) == 32 and key.startswith(prefix)
    }
    return matches.pop().hex() if len(matches) == 1 else None
