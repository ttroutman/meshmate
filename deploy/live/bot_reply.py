"""One addressed public #bot datagram per authenticated public-channel reception."""

from dataclasses import dataclass
import secrets
import time

import cherrypy
from openhop_core.protocol import PacketBuilder
from openhop_core.protocol.constants import PAYLOAD_TYPE_GRP_TXT, ROUTE_TYPE_FLOOD

from .bot_events import BOT_KEY
from .pilot_auth import check_reply, require_pilot
from .pilot_events import bot_channel_grants
from .pilot_requests import valid_request


@dataclass
class PublicQuote:
    token: str
    deadline: float
    request: str
    bridge: object
    subscription: object
    wire: bytes
    profile: tuple
    cost: float
    load: float


class BotReplies:
    def __init__(self):
        self.quote = None

    async def process(self, daemon, bridge, body, station, peer):
        from repeater.directed_reply import Refused

        try:
            return await self._process(daemon, bridge, body, station, peer)
        except Refused as exc:
            return {"sent": False, "reason": str(exc)}

    async def _process(self, daemon, bridge, body, station, peer):
        from repeater.directed_reply import Refused, active_bridge, radio_state

        op, request, text = body.get("operation"), body.get("request_id"), body.get("text")
        name, stamp = body.get("companion_name"), body.get("timestamp")
        if (op not in ("quote", "send") or not valid_request(request) or not isinstance(text, str)
                or not text.isprintable() or not isinstance(name, str)
                or len(f"{name}: {text}".encode()) > 150 or body.get("channel", "#bot") != "#bot"
                or type(stamp) is not int or not 0 < stamp <= 0xffffffff):
            raise Refused("invalid channel response")
        if (not getattr(daemon.repeater_handler, "bot_channel_single_attempt", False)
                or not active_bridge(daemon, bridge, station, name)):
            raise Refused("station unavailable")
        grants = bot_channel_grants(bridge, peer.hex())
        if not grants:
            raise Refused("live channel unavailable")
        now = time.monotonic()
        q = self.quote
        if op == "quote":
            if q and q.deadline > now:
                raise Refused("another channel quote pending")
            expires = grants.claim_channel(request, text)
            if expires is None:
                raise Refused("channel request expired or mismatched")
        else:
            token = body.get("quote_token")
            if not q or not isinstance(token, str) or not token.isascii() or not secrets.compare_digest(q.token, token):
                raise Refused("invalid channel quote")
            self.quote = None
            if q.deadline <= now or q.bridge is not bridge or q.subscription is not grants or q.request != request:
                raise Refused("channel quote expired or changed")

        pkt = PacketBuilder.create_group_datagram("#bot", bridge._identity, text, name,
                                                   [{"name": "#bot", "secret": BOT_KEY}], stamp)
        bridge._apply_path_hash_mode(pkt)
        wire = bytes(pkt.write_to())
        if (pkt.get_payload_type() != PAYLOAD_TYPE_GRP_TXT or pkt.get_route_type() != ROUTE_TYPE_FLOOD
                or pkt.get_path_hash_count() != 0 or bytes(pkt.path)
                or len(wire) != pkt.get_raw_length() or not 0 < len(wire) <= 255):
            raise Refused("invalid channel packet")
        profile, cost, load = radio_state(daemon, len(wire))
        if op == "quote":
            q = PublicQuote(secrets.token_hex(16), min(expires, now + 10), request,
                            bridge, grants, wire, profile, cost, load)
            self.quote = q
        elif wire != q.wire or profile != q.profile or cost != q.cost or load > q.load:
            raise Refused("radio or packet changed")
        data = dict(sent=False, channel="#bot", request_id=request, sender_public_key=station.hex(),
                    is_flood=True, queue_clear=True, observed_at=time.time(), quote_token=q.token,
                    wire_bytes=len(wire), estimated_ms=cost, local_tx_pct=load)
        if op == "quote":
            return data

        def admit(candidate):
            if (candidate is not pkt or bytes(candidate.write_to()) != wire or time.monotonic() >= q.deadline
                    or bot_channel_grants(bridge, peer.hex()) is not grants
                    or not active_bridge(daemon, bridge, station, name)):
                return False
            try:
                current, ms, pct = radio_state(daemon, len(wire), inside_inject=True)
                return current == profile and ms == cost and pct <= q.load
            except (Refused, ValueError, AttributeError):
                return False

        if not await bridge._packet_injector(pkt, wait_for_ack=False, bot_channel_guard=admit):
            bridge.stats.record_tx_error()
            raise Refused("channel handoff unconfirmed")
        bridge.stats.record_tx(is_flood=True)
        return data | {"sent": True}


@cherrypy.expose
@cherrypy.tools.json_out()
@require_pilot
def bot_reply(self, **kwargs):
    self._require_post()
    body = self._get_json_body()
    check_reply(body)
    bridge = self._get_bridge(name=body["companion_name"])
    sender, peer = self._pub_key_from_hex(body["sender_public_key"]), self._pub_key_from_hex(body["pub_key"])
    result = self._run_async(self._bot_replies.process(self.daemon_instance, bridge, body, sender, peer))
    return self._success(result)
