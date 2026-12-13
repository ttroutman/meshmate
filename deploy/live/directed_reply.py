"""Single-use DM quotes with narrow exceptions for REPATH and PING recovery."""

import math
import secrets
import time
from dataclasses import dataclass
from functools import partial
from weakref import ref

from openhop_core.protocol import PacketBuilder, PathUtils
from openhop_core.protocol.constants import PAYLOAD_TYPE_TXT_MSG, ROUTE_TYPE_DIRECT
from openhop_core.companion.timing import calc_direct_timeout_ms_for_hops, calc_flood_timeout_ms

from .web.pilot_requests import PING_FALLBACK_REPLY, PING_FALLBACK_SECONDS, REPATH_REPLY, valid_request


# Count all local transmissions in the last minute, including the proposed reply.
# Leave a quarter of the repeater's limit for forwarding when answering a visitor's
# DM, and half when sending any automatic welcome or tour follow-up.
VISITOR_REPLY_SHARE = 0.75
FOLLOW_UP_SHARE = 0.5


class Refused(Exception):
    pass


class Untransmitted(Refused):
    """A send that was turned away before the packet reached the radio.

    The request's reply opportunity is reopened, so the worker may quote again
    before the request expires. Still at most one transmission per request.
    """


def active_bridge(daemon, bridge, sender, name):
    """Verify the host's registration, receiver loop and exact bound injector."""
    if not isinstance(sender, bytes) or len(sender) != 32 or not isinstance(name, str):
        return False
    if daemon._stop_requested or daemon._shutdown_started or bridge._retired:
        return False
    entry = daemon.identity_manager.get_identity_by_name(name)
    if (not entry or entry[2] != "companion" or entry[0].get_public_key() != sender
            or bridge.get_public_key() != sender or daemon.companion_bridges.get(sender[0]) is not bridge):
        return False
    # The repeater registers bridges directly. CompanionBridge.start() is a
    # standalone lifecycle method and is never called by this daemon.
    router = daemon.router
    dispatcher = daemon.dispatcher
    if (router is None or not router.running or router.router_task is None or router.router_task.done()
            or router.daemon is not daemon or dispatcher is None or daemon.repeater_handler is None
            or daemon.repeater_handler.dispatcher is not dispatcher
            or not dispatcher._run_forever_active or not dispatcher._rx_enabled):
        return False
    injector = bridge._packet_injector
    return (isinstance(injector, partial) and injector.func == router.inject_packet
            and not injector.args and injector.keywords == {"origin_hash": f"0x{sender[0]:02x}"})


def contact_route(bridge, key, *, allow_unknown=False):
    real = bridge.contacts.get_by_key(key)
    proxy = bridge.contacts.get_proxy_by_key(key)
    if real is None or proxy is None or real.public_key != key or proxy.public_key != key.hex():
        raise Refused("unknown contact")
    n = real.out_path_len
    unknown = allow_unknown and n in (-1, 255)
    if type(n) is not int or not (unknown or (0 <= n <= 255 and PathUtils.is_valid_path_len(n))):
        raise Refused("unknown route")
    path = bytes(real.out_path or b"")
    if (proxy.out_path_len != n or bytes(proxy.out_path) != path
            or len(path) != (0 if unknown else PathUtils.get_path_byte_len(n))):
        raise Refused("inconsistent contact route")
    return proxy, n, path


def radio_state(daemon, wire_length, inside_inject=False, airtime_share=None):
    engine = daemon.repeater_handler
    router = daemon.router
    dispatcher = engine.dispatcher
    fabric, radios = engine._fabric_endpoints()
    if radios and len(radios) != 1:
        raise Refused("single radio required")
    radio = fabric.get_radio(radios[0]) if radios else dispatcher.radio
    if not radio._initialized or engine._radio_link_down():
        raise Refused("radio unavailable")
    if (not router.queue.empty() or engine._tx_lock.locked() or dispatcher._tx_lock.locked()
            or radio._tx_lock.locked() or (not inside_inject and router._inject_lock.locked())
            or dispatcher._client_repeat_enabled):
        raise Refused("queue busy or unsupported radio mode")
    profile = (radio.spreading_factor, radio.bandwidth, radio.coding_rate, radio.preamble_length)
    manager = engine.airtime_budgets.for_radio(radios[0] if radios else None)
    if profile != (manager.spreading_factor, manager.bandwidth, manager.coding_rate,
                   manager.preamble_length):
        raise Refused("radio and airtime profile differ")
    cost = manager.calculate_airtime(wire_length)
    if not math.isfinite(cost) or cost <= 0 or not manager.can_transmit(cost)[0]:
        raise Refused("airtime budget")
    # openHop 1.1.5's AirtimeManager.get_stats counts estimated local TX ms in 60 s.
    stats = manager.get_stats()
    pct = stats["current_airtime_ms"] / 600.0
    if not math.isfinite(pct) or not 0 <= pct <= 100:
        raise Refused("invalid local airtime")
    if airtime_share is not None:
        # The same answer as a used-up minute: the worker waits and asks again.
        limit = stats.get("max_airtime_ms")
        if (type(limit) not in (int, float) or not math.isfinite(limit) or limit <= 0
                or stats["current_airtime_ms"] + cost > limit * airtime_share):
            raise Refused("airtime budget")
    return profile, cost, pct


@dataclass
class Quote:
    token: str
    deadline: float
    peer: bytes
    sender: bytes
    wire: bytes
    profile: tuple
    path: tuple
    local_tx_pct: float
    bridge_ref: ref
    request_id: str | None
    grant_source: object


class DirectedReplies:
    """All calls execute on the daemon loop. Only one short-lived quote is retained."""

    def __init__(self):
        self.quote = None
        self.ping_flood_until = 0

    async def process(self, daemon, bridge, body, sender, peer, *, request_bound=True):
        try:
            return await self._process(daemon, bridge, body, sender, peer, request_bound)
        except Untransmitted as exc:
            return {"sent": False, "reason": str(exc), "untransmitted": True}
        except Refused as exc:
            return {"sent": False, "reason": str(exc)}

    async def _process(self, daemon, bridge, body, sender, peer, request_bound):
        from .web.pilot_events import request_grants, visitor_grants

        # A reply to a person the station has not approved (web/visitor_events.py). The
        # endpoint's check has already held the request to the station's visitor stage.
        visitor = request_bound and body.get("visitor") is True
        linktest = request_bound and not visitor and body.get("linktest") is True

        def opportunities():
            # Looked up by the key this reply is addressed to. A visitor's are the ones that
            # this key's own messages opened, so a reply can go to nobody else.
            if visitor:
                return visitor_grants(bridge, peer.hex())
            return request_grants(bridge, peer.hex(), linktest=True) if linktest else request_grants(bridge, peer.hex())

        op = body.get("operation")
        text = body.get("text")
        stamp = body.get("timestamp")
        if (op not in ("quote", "send") or not isinstance(text, str) or "\x00" in text
                or not 0 < len(text.encode("utf-8")) <= (150 if linktest or visitor else 120)
                or type(stamp) is not int or not 0 < stamp <= 0xffffffff):
            raise Refused("invalid request")
        name = body.get("companion_name")
        if sender == peer or not active_bridge(daemon, bridge, sender, name):
            raise Refused("companion identity mismatch")
        if not getattr(daemon.repeater_handler, "directed_single_attempt", False):
            raise Refused("single attempt unavailable")
        quote = self.quote
        if op == "send":
            token = body.get("quote_token")
            if (not quote or not isinstance(token, str)
                    or not token.isascii() or not secrets.compare_digest(quote.token, token)):
                raise Refused("invalid quote")
            self.quote = None     # consume before any possible handoff, including failed ones
            if quote.deadline <= time.monotonic():
                raise Refused("quote expired")
        request_id = body.get("request_id") if request_bound else None
        grants = None
        deadline = time.monotonic() + 10
        if request_bound:
            grants = opportunities()
            if not valid_request(request_id) or grants is None:
                raise Refused("authenticated command unavailable")
            if op == "quote":
                # Look only. The opportunity is spent below, on a usable quote, so
                # a radio that was busy for a moment can be asked again.
                if grants.is_ping_fallback(request_id) and time.monotonic() < grants.ping.ready:
                    raise Refused("PING ACK pending")
                request_deadline = grants.available(request_id)
                if request_deadline is None:
                    raise Refused("authenticated command consumed or expired")
                deadline = min(deadline, request_deadline)
            elif (request_id != quote.request_id or grants is not quote.grant_source
                  or not grants.claimed(request_id)):
                # The last case: a follow-up that was withdrawn after its quote, because
                # the person sent something new.
                raise Refused("command or subscription changed")
        elif op == "send" and quote.grant_source is not None:
            raise Refused("authorization mode changed")
        # The station's grant identifies follow-ups even for a visitor's first DM.
        airtime_share = None
        if request_bound and not linktest:
            if grants.is_follow_up(request_id):
                airtime_share = FOLLOW_UP_SHARE
            elif visitor:
                airtime_share = VISITOR_REPLY_SHARE
        # Only the station can grant an encrypted route check. The request body
        # cannot select flood routing, a different message or a different peer.
        repath = request_bound and grants.is_repath(request_id)
        ping = (visitor or linktest) and grants.is_ping(request_id)
        fallback = request_bound and grants.is_ping_fallback(request_id)
        flood = repath or fallback
        if flood and (grants.is_follow_up(request_id)
                      or not getattr(daemon.repeater_handler, "repath_single_attempt", False)):
            raise Refused("invalid route check")
        if repath and (not linktest or text != REPATH_REPLY):
            raise Refused("invalid route check")
        if fallback and (not (visitor or linktest) or text != PING_FALLBACK_REPLY
                         or time.monotonic() < self.ping_flood_until):
            raise Refused("PING fallback unavailable")
        # A new visitor may reach us through relays before openHop has learned
        # a return route. Only the station's grant can supply that missing path.
        relays = grants.return_path(request_id) if request_bound and not flood else ()
        allow_unknown = flood or ping or (visitor and bool(relays))
        proxy, n, path = contact_route(bridge, peer, allow_unknown=allow_unknown)
        if ping and n in (-1, 255) and not relays:
            if op == "quote":
                grants.offer_ping_fallback(request_id)
            raise Refused("unknown route")
        if fallback and grants.ping.ack is None and (n not in (-1, 255) or grants.return_path(request_id)):
            raise Refused("direct route available")
        pkt, ack = PacketBuilder.create_text_message(
            contact=proxy, local_identity=bridge._identity, message=text, attempt=0,
            message_type="flood" if flood else "direct", out_path=[] if flood else None,
            txt_type=0, timestamp=stamp,
        )
        # A moving handset can still have a zero-hop contact after leaving range.
        # Keep that contact for revalidation. Only the quoted wire uses the return
        # path from this request, never a route supplied by the worker.
        reply_n, reply_path = n, path
        if flood:
            # Resolve the companion's configured region before quoting the wire.
            bridge._apply_flood_scope(pkt)
            reply_n, reply_path = 0, b""
        elif not path and relays:
            reply_n = PathUtils.encode_path_len(len(relays[0]), len(relays))
            reply_path = b"".join(relays)
            pkt.set_path(reply_path, reply_n)
        bridge._apply_path_hash_mode(pkt)
        wire = pkt.write_to()
        route_ok = pkt.is_route_flood() if flood else pkt.get_route_type() == ROUTE_TYPE_DIRECT
        if (not route_ok or pkt.get_payload_type() != PAYLOAD_TYPE_TXT_MSG
                or getattr(pkt, "_dest_pubkey", None) != peer
                or bytes(pkt.payload[:2]) != peer[:1] + sender[:1] or bytes(pkt.path) != reply_path
                or pkt.get_path_hash_count() != PathUtils.get_path_hash_count(reply_n)
                or (reply_path and pkt.path_len != reply_n) or len(wire) != pkt.get_raw_length()
                or not 0 < len(wire) <= 255 or not ack or ack in bridge._pending_ack_crcs):
            raise Refused("packet or ACK ambiguity")
        def reopen(reason):
            # Nothing was handed to the radio for this request.
            bridge._pending_ack_crcs.pop(ack, None)
            if request_bound:
                grants.release(request_id)
            return Untransmitted(reason)

        try:
            profile, cost, pct = radio_state(daemon, len(wire), airtime_share=airtime_share)
        except Refused as exc:
            if op == "send":
                raise reopen(str(exc)) from None
            raise
        if op == "quote":
            if request_bound and grants.claim(request_id) is None:
                raise Refused("authenticated command consumed or expired")
            quote = Quote(secrets.token_hex(16), deadline, peer, sender,
                          wire, profile, (n, path), pct, ref(bridge), request_id, grants)
            self.quote = quote
        elif quote.bridge_ref() is not bridge or (quote.peer, quote.sender, quote.wire, quote.profile, quote.path) != (
                peer, sender, wire, profile, (n, path)):
            raise Refused("quote changed")
        elif pct > quote.local_tx_pct:
            raise reopen("local airtime changed")
        hops = pkt.get_path_hash_count()
        timeout = calc_flood_timeout_ms(cost) if flood else calc_direct_timeout_ms_for_hops(cost, hops)
        data = dict(sent=False, quote_token=quote.token, expected_ack=ack,
                    estimated_ms=cost, encoded_bytes=len(wire), is_flood=flood,
                    recipient_public_key=peer.hex(), sender_public_key=sender.hex(),
                    route_hops=hops, timeout_ms=timeout,
                    queue_clear=True, local_tx_pct=pct, observed_at=time.time())
        if repath:
            data["repath"] = True
        if fallback:
            data["ping_fallback"] = True
        if op == "quote":
            return data

        admitted = []

        def admit(candidate):
            # The repeater calls this again after its normal local TX jitter,
            # immediately before locking and handing one packet to its dispatcher.
            if (candidate is not pkt or candidate.write_to() != quote.wire
                    or time.monotonic() >= quote.deadline
                    or (request_bound and opportunities() is not grants)
                    or (request_bound and not grants.claimed(request_id))
                    or (repath and not grants.is_repath(request_id))
                    or (fallback and (not grants.is_ping_fallback(request_id)
                                      or time.monotonic() < self.ping_flood_until))
                    or not active_bridge(daemon, bridge, sender, name)):
                return False
            try:
                _, current_n, current_path = contact_route(bridge, peer, allow_unknown=allow_unknown)
                if not path and relays and grants.return_path(request_id) != relays:
                    return False
                current_profile, current_cost, current_pct = radio_state(
                    daemon, len(wire), inside_inject=True, airtime_share=airtime_share)
                ok = ((current_n, current_path) == quote.path and current_profile == profile
                      and current_cost == cost and current_pct <= pct)
            except (Refused, AttributeError, ValueError):
                return False
            if ok:
                if fallback:
                    # Reserve across all keys before the single physical attempt.
                    self.ping_flood_until = time.monotonic() + PING_FALLBACK_SECONDS
                elif ping and grants.is_ping(request_id):
                    # A fast ACK may arrive while the injector is still awaiting TX.
                    grants.ping.ack = ack
                admitted.append(True)
            return ok

        bridge._track_pending_ack(ack)
        try:
            guard = {"repath_guard": admit} if flood else {"directed_guard": admit}
            sent = await bridge._packet_injector(pkt, wait_for_ack=False, **guard)
        except Exception:
            bridge.stats.record_tx_error()
            raise
        if not sent:
            if not admitted:
                # The guard never passed, so the engine returned before any radio call.
                raise reopen("declined before transmit")
            bridge.stats.record_tx_error()
            raise Refused("handoff unconfirmed")
        if ping and admitted:
            grants.offer_ping_fallback(request_id, timeout_ms=timeout)
        bridge.stats.record_tx(is_flood=flood)
        data["sent"] = True
        return data
