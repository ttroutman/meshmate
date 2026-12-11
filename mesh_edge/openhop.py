"""Offline decoder for openHop Core 1.1.4 companion server output. No socket operations."""

import hashlib
import math
import struct

from .transports import resolve_prefix


def airtime_ms(profile):
    """RadioLib LoRa symbol formula, using the supplied encoded on-air length."""
    if not isinstance(profile, dict):
        return None
    fields = ("encoded_bytes", "sf", "bw_hz", "cr_denominator", "preamble_symbols")
    if any(type(profile.get(k)) is not int for k in fields):
        return None
    length, sf, bw, cr, preamble = (profile[k] for k in fields)
    if not (
        1 <= length <= 255
        and 5 <= sf <= 12
        and 0 < bw <= 500000
        and 5 <= cr <= 8
        and 1 <= preamble <= 65535
    ):
        return None
    if any(type(profile.get(k)) is not bool for k in ("crc", "explicit_header", "ldro")):
        return None
    symbol_ms = 1000 * (2**sf) / bw
    bits = (
        8 * length
        + 16 * profile["crc"]
        - 4 * sf
        + (8 if sf > 6 else 0)
        + 20 * profile["explicit_header"]
    )
    payload = 8 + cr * math.ceil(max(0, bits) / (4 * (sf - 2 * profile["ldro"])))
    return (preamble + (4.25 if sf > 6 else 6.25) + payload) * symbol_ms


class ShadowFrames:
    """One verified fixture session. Discard the instance on disconnect."""

    def __init__(self, trusted_contacts):
        self.contacts = tuple(trusted_contacts)
        self.seen_tags = set()
        self.pending = None

    def decode(self, frame):
        if (
            len(frame) < 4
            or frame[0] != 0x3E
            or int.from_bytes(frame[1:3], "little") != len(frame) - 3
        ):
            return {"type": "rejected", "reason": "invalid server framing"}
        data = frame[3:]
        if data[0] == 0x10 and 17 <= len(data) <= 255 and data[11] == 0:
            key = resolve_prefix(data[4:10], self.contacts)
            if key is None:
                return {"type": "rejected", "reason": "unresolved contact"}
            try:
                command = data[16:].decode("utf-8")
            except UnicodeDecodeError:
                return {"type": "rejected", "reason": "invalid command encoding"}
            # The installed frame supplies neither a physical RX ID nor a reliable
            # origin-to-G3 route. Deliberately omit observation and packet_id.
            return {
                "type": "dm",
                "verified": False,
                "public_key": key,
                "text": command,
                "request_id": hashlib.sha256(key.encode() + data[10:]).hexdigest(),
            }
        if data[0] == 6 and len(data) == 10:
            tag, timeout = struct.unpack("<II", data[2:])
            if (
                data[1] != 0
                or not tag
                or len(self.seen_tags) >= 2048
                or tag in self.seen_tags
                or self.pending is not None
            ):
                self.pending = None
                return {
                    "type": "rejected",
                    "reason": "ambiguous, flood or overlapping send",
                }
            self.seen_tags.add(tag)
            self.pending = tag
            return {"type": "sent", "timeout_ms": timeout, "tag": tag}
        if data[0] == 0x82 and len(data) == 9:
            tag, trip = struct.unpack("<II", data[1:])
            if self.pending != tag:
                return {"type": "rejected", "reason": "unmatched ACK"}
            self.pending = None
            return {"type": "ack", "tag": tag, "trip_ms": trip}
        return {"type": "rejected", "reason": "unsupported frame"}
