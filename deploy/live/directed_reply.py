"""Single-use DM quotes. A reply is directed, or flooded as a companion floods it: without a
route, to a radio six or more relays away (and to that radio once more), or after a missed receipt."""

import asyncio
import math
import secrets
import time
from dataclasses import dataclass
from functools import partial
from weakref import ref

from openhop_core.protocol import PacketBuilder, PathUtils
from openhop_core.protocol.constants import PAYLOAD_TYPE_TXT_MSG, ROUTE_TYPE_DIRECT
from openhop_core.companion.timing import calc_direct_timeout_ms_for_hops, calc_flood_timeout_ms

from .web.pilot_requests import FLOOD_WINDOW, FLOODS_ALL, FLOODS_PER_PEER, REPATH_REPLY, reply_digest, valid_request


# Count all local transmissions in the last minute, including the proposed reply.
# A visitor's DM may be answered up to the repeater's whole limit, like the approved
# handset's: a reply that waits for airtime is dropped when the person writes again. Leave
# half of the limit for forwarding when sending any automatic welcome or tour follow-up.
VISITOR_REPLY_SHARE = 1.0
FOLLOW_UP_SHARE = 0.5
BUSY = "queue busy or unsupported radio mode"
MAX_RECENT_ACKS = 256


class Refused(Exception):
    pass


class Untransmitted(Refused):
    """A send that was turned away before the packet reached the radio.

    The request's reply opportunity is reopened, so the worker may quote again
    before the request expires. Still at most one transmission per opportunity.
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
        raise Refused(BUSY)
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
    wire_path: tuple
    ack: int
    local_tx_pct: float
    bridge_ref: ref
    request_id: str | None
    grant_source: object
    # The receipt wait this quote gave the worker, in ms.
    timeout: float
    # The quoted flood is the reply's first transmission to a radio six or more relays away,
    # so one more may follow it (pilot_requests.py, far). The quote says so (flood_again).
    far: bool

    def abandon(self):
        # Only while this is still the outstanding quote. A send takes the
        # quote out of that slot before it can enter the asynchronous injector.
        if self.grant_source is not None:
            self.grant_source.release(self.request_id)


class DirectedReplies:
    """All calls execute on the daemon loop. Only one short-lived quote is retained."""

    def __init__(self):
        self.quote = None
        self.floods = []        # (monotonic time, peer key) of each flooded reply in the last ten minutes
        self.recent_acks = set()

    def flood_room(self, peer):
        """True while one more flooded reply to this key fits both rolling limits."""
        now = time.monotonic()
        self.floods = [(at, key) for at, key in self.floods if 0 <= now - at < FLOOD_WINDOW]
        return (len(self.floods) < FLOODS_ALL
                and sum(key == peer for _, key in self.floods) < FLOODS_PER_PEER)

    async def process(self, daemon, bridge, body, sender, peer, *, request_bound=True):
        try:
            return await self._process(daemon, bridge, body, sender, peer, request_bound)
        except Untransmitted as exc:
            return {"sent": False, "reason": str(exc), "untransmitted": True}
        except Refused as exc:
            return {"sent": False, "reason": str(exc)}

    async def _process(self, daemon, bridge, body, sender, peer, request_bound):
        from .web.pilot_events import ACK_SECONDS, activate_ack, release_ack, request_grants, track_quote, visitor_grants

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
        if op == "quote" and quote and quote.deadline <= time.monotonic():
            quote.abandon()
            self.quote = quote = None
        if op == "send":
            token = body.get("quote_token")
            if (not quote or not isinstance(token, str)
                    or not token.isascii() or not secrets.compare_digest(quote.token, token)):
                raise Refused("invalid quote")
            self.quote = None     # consume before any possible handoff, including failed ones
            if quote.bridge_ref() is not bridge or (quote.peer, quote.sender) != (peer, sender):
                raise Refused("quote changed")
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
                if quote and quote.grant_source is grants:
                    # A missing-route fallback also reserves the still-unsent
                    # original PING until its token expires or is submitted.
                    if (quote.request_id == request_id
                            or (grants.recoverable(request_id) and grants.recovery.ack is None
                                and grants.is_flood_fallback(quote.request_id))):
                        raise Refused(BUSY)
                if grants.is_flood_fallback(request_id) and time.monotonic() < grants.flood_ready(request_id):
                    # When it is the second flood that the worker asks for, a later attempt's
                    # repeaters are holding it back. It is asked for, and still to come.
                    grants.retry_asked(request_id)
                    raise Refused("receipt pending")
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
        if op == "send" and quote.deadline <= time.monotonic():
            quote.abandon()
            raise Untransmitted("quote expired")
        # The station's grant identifies follow-ups even for a visitor's first DM.
        airtime_share = None
        if request_bound and not linktest:
            if grants.is_follow_up(request_id):
                airtime_share = FOLLOW_UP_SHARE
            elif visitor:
                airtime_share = VISITOR_REPLY_SHARE
        # Only the station's grant can make a packet a flood. The request body
        # cannot select flood routing or a different peer, and a resend cannot
        # carry different words from the transmission it follows.
        repath = request_bound and grants.is_repath(request_id)
        ping = request_bound and grants.recoverable(request_id)
        fallback = request_bound and grants.is_flood_fallback(request_id)
        # The second flood: it follows a flood that was the reply's first transmission and
        # got no receipt.
        again = fallback and grants.is_flood_retry(request_id)
        if again and op == "quote":
            # The worker wants it now. A busy transmitter may still put it off.
            grants.retry_asked(request_id)
        resend = fallback and grants.recovery.sent is not None
        flood = repath or fallback
        if flood and (grants.is_follow_up(request_id)
                      or not getattr(daemon.repeater_handler, "repath_single_attempt", False)):
            raise Refused("invalid route check")
        if repath and (not linktest or text != REPATH_REPLY):
            raise Refused("invalid route check")
        if fallback and (not self.flood_room(peer)
                         or (resend and grants.recovery.sent != reply_digest(text, stamp))):
            raise Refused("flood fallback unavailable")
        # The person's radio flooded this DM, so it holds no working route to the station. Its
        # own reply waits until the repeaters have finished with the DM and with the station's
        # PATH return (pilot_requests.py, SETTLE_MIN). Nothing is spent while it waits.
        first = bool(ping and op == "quote" and grants.mirrors_flood(request_id))
        if first and grants.settle_wait(request_id) > 0:
            raise Refused(BUSY)
        # Either handset may arrive through relays before openHop has learned
        # a return route. Only the station's grant can supply that missing path.
        relays = grants.return_path(request_id) if request_bound and not flood else ()
        allow_unknown = flood or ping or bool(relays) or (op == "send" and request_bound)
        proxy, n, path = contact_route(bridge, peer, allow_unknown=allow_unknown)
        # The radio's own PATH taught the saved route after this DM arrived, along the station's
        # PATH return. That route is followed, even when it has no relay: nothing is borrowed.
        taught = bool(request_bound and not flood and grants.taught(request_id, n, path))
        if taught:
            relays = ()
        if (first and self.flood_room(peer)
                and getattr(daemon.repeater_handler, "repath_single_attempt", False)
                and not grants.directed_first(request_id, n, path)):
            # The DM showed no way to send a directed reply, the way it showed is six or more
            # relays long, or the last directed reply to this radio got no receipt. Answer by
            # flood, as the DM came. The worker asks again under the flood's own id.
            grants.offer_flood_fallback(request_id, mirror=True)
            if grants.flood_first(request_id):
                raise Refused("unknown route")
            # No flood could be offered: the table of opportunities is full. The reply is
            # quoted as a directed packet, as it is when the flood limits have no room.
        alternate = request_bound and not flood and not taught and grants.alternate(request_id, n, path)
        # A flooded DM's reply goes back the way that DM came, and not along a relay route
        # that was saved before it arrived. The saved contact is not changed.
        fresh = bool(request_bound and not flood and not taught and not alternate
                     and grants.fresh_path(request_id, n, path))
        borrowed = (not path and relays) or alternate or fresh
        track_saved = (request_bound and path and not (flood or borrowed or grants.is_follow_up(request_id))
                       and not grants.entries[request_id].route.leaving)
        missing = not flood and n in (-1, 255) and not relays
        if missing and op == "quote":
            if ping:
                grants.offer_flood_fallback(request_id)
            raise Refused("unknown route")
        learned = (fallback and not again and grants.recovery.ack is None and not grants.recovery.mirror
                   and (n not in (-1, 255) or grants.return_path(request_id)))
        if learned and op == "quote":
            raise Refused("direct route available")
        pkt, ack = PacketBuilder.create_text_message(
            contact=proxy, local_identity=bridge._identity, message=text,
            # A resend keeps the timestamp and counts the attempt, as the phone app does,
            # so its packet and its receipt differ from those of the transmission before it.
            attempt=1 if resend else 0,
            message_type="flood" if flood else "direct", out_path=[] if flood else None,
            txt_type=0, timestamp=stamp,
        )
        # A moving handset can still have a zero-hop contact after leaving range.
        # Keep that contact for revalidation. Only the quoted wire uses the return
        # path from this request, never a route supplied by the worker.
        reply_n, reply_path = (0 if missing else n), path
        if flood:
            # Resolve the companion's configured region before quoting the wire.
            bridge._apply_flood_scope(pkt)
            reply_n, reply_path = 0, b""
        elif borrowed:
            reply_n = PathUtils.encode_path_len(len(relays[0]), len(relays))
            reply_path = b"".join(relays)
            pkt.set_path(reply_path, reply_n)
        bridge._apply_path_hash_mode(pkt)
        wire = pkt.write_to()
        # The ACK hash doesn't include the recipient. Equal text in the same
        # second can reuse even an already settled tag across two radios.
        # Leave the grant open for a fresh timestamp before charging either role.
        if op == "quote" and (ack in self.recent_acks or len(self.recent_acks) >= MAX_RECENT_ACKS):
            raise Refused(BUSY)
        route_ok = pkt.is_route_flood() if flood else pkt.get_route_type() == ROUTE_TYPE_DIRECT
        if (not route_ok or pkt.get_payload_type() != PAYLOAD_TYPE_TXT_MSG
                or getattr(pkt, "_dest_pubkey", None) != peer
                or bytes(pkt.payload[:2]) != peer[:1] + sender[:1] or bytes(pkt.path) != reply_path
                or pkt.get_path_hash_count() != PathUtils.get_path_hash_count(reply_n)
                or (reply_path and pkt.path_len != reply_n) or len(wire) != pkt.get_raw_length()
                or not 0 < len(wire) <= 255 or not ack or ack in bridge._pending_ack_crcs):
            raise Refused("packet or ACK ambiguity")
        reservation = None

        def reopen(reason):
            if reservation is not None:
                release_ack(reservation)
            quote.abandon()
            return Untransmitted(reason)

        wire_path = bytes(pkt.path), pkt.path_len
        if op == "send":
            route_changed = (n, path) != quote.path or wire_path != quote.wire_path
            if route_changed:
                # Restore only the route to verify every other quoted byte.
                # Never submit this packet, even if the two paths were identical.
                pkt.set_path(*quote.wire_path)
            if quote.ack != ack or pkt.write_to() != quote.wire:
                raise Refused("quote changed")

        try:
            profile, cost, pct = radio_state(daemon, len(wire), airtime_share=airtime_share)
        except Refused as exc:
            if op == "send":
                raise reopen(str(exc)) from None
            raise
        hops = pkt.get_path_hash_count()
        if op == "quote":
            if request_bound and grants.claim(request_id) is None:
                raise Refused("authenticated command consumed or expired")
            if quote:
                quote.abandon()  # Replacing a never-submitted token invalidates it.
            if flood:
                # A flood's receipt has every relay between the two radios to cross, and so had
                # the flood. The firmware's flood timeout does not count them. A flood that
                # follows another transmission has a bound as well (pilot_requests.py).
                timeout = grants.flood_wait(request_id, calc_flood_timeout_ms(cost), cost, n, path)
            else:
                timeout = calc_direct_timeout_ms_for_hops(cost, hops)
            quote = Quote(secrets.token_hex(16), deadline, peer, sender,
                          wire, profile, (n, path), wire_path, ack, pct, ref(bridge), request_id, grants,
                          timeout, bool(fallback and grants.far(request_id, n, path)))
            self.quote = quote
        elif quote.profile != profile:
            raise Refused("quote changed")
        elif learned:
            raise reopen("direct route available")
        elif route_changed or missing:
            raise reopen("quote changed")
        elif pct > quote.local_tx_pct:
            raise reopen("local airtime changed")
        # The send keeps to what the quote told the worker: it waits that long for the receipt
        # (mesh_edge.live_help.ack_wait), also where a flood's bound has moved with the clock
        # since, and it keeps a second flood only when the quote offered one.
        timeout, far = quote.timeout, quote.far
        data = dict(sent=False, quote_token=quote.token, expected_ack=ack,
                    estimated_ms=cost, encoded_bytes=len(wire), is_flood=flood,
                    recipient_public_key=peer.hex(), sender_public_key=sender.hex(),
                    route_hops=hops, timeout_ms=timeout,
                    queue_clear=True, local_tx_pct=pct, observed_at=time.time())
        if repath:
            data["repath"] = True
        if fallback:
            data["flood_fallback"] = True
        if far:
            data["flood_again"] = True
        if op == "quote":
            return data

        # Reserve the scoped worker's place before injection. A quote alone
        # never occupies a slot. A definitive pre-radio rejection returns it.
        reservation = track_quote(bridge, peer.hex(), ack, visitor=visitor)
        if reservation is None:
            raise reopen(BUSY)
        admitted = []

        def admit(candidate):
            # The repeater calls this again after its normal local TX jitter,
            # immediately before locking and handing one packet to its dispatcher.
            if (candidate is not pkt or candidate.write_to() != quote.wire
                    or time.monotonic() >= quote.deadline
                    or (request_bound and opportunities() is not grants)
                    or (request_bound and not grants.claimed(request_id))
                    or (repath and not grants.is_repath(request_id))
                    or (fallback and (not grants.is_flood_fallback(request_id) or not self.flood_room(peer)))
                    or not active_bridge(daemon, bridge, sender, name)):
                return False
            try:
                _, current_n, current_path = contact_route(bridge, peer, allow_unknown=allow_unknown)
                if borrowed and grants.return_path(request_id) != relays:
                    return False
                if alternate and not grants.alternate(request_id, n, path):
                    return False
                if fresh and not grants.fresh_path(request_id, n, path):
                    return False
                current_profile, current_cost, current_pct = radio_state(
                    daemon, len(wire), inside_inject=True, airtime_share=airtime_share)
                ok = ((current_n, current_path) == quote.path and current_profile == profile
                      and current_cost == cost and current_pct <= pct)
            except (Refused, AttributeError, ValueError):
                return False
            if ok:
                # Register with the native bridge only at final admission,
                # before the driver can receive even an immediate ACK.
                if (ack in self.recent_acks or len(self.recent_acks) >= MAX_RECENT_ACKS
                        or not activate_ack(reservation)):
                    return False
                self.recent_acks.add(ack)
                asyncio.get_running_loop().call_later(ACK_SECONDS, self.recent_acks.discard, ack)
                if alternate:
                    # A trial replaces one normal send. Even an uncertain
                    # handoff consumes it. Never update the stored contact.
                    grants.routes.clear()
                if fallback:
                    # Count it against both limits before the single physical attempt.
                    self.floods.append((time.monotonic(), peer))
                    # A fast ACK may arrive while the injector is still awaiting TX.
                    grants.flood_handed(request_id, ack, reply_digest(text, stamp), far)
                    # Until the receipt wait of a flood to a far radio is over, a later attempt
                    # of the message is the same request and is not answered again.
                    grants.awaiting(request_id, ack, timeout, cost)
                elif ping and grants.recoverable(request_id):
                    # A fast ACK may arrive while the injector is still awaiting TX.
                    grants.recovery.ack = ack
                    grants.recovery.sent = reply_digest(text, stamp)
                    grants.recovery.handed = time.monotonic()
                admitted.append(True)
            return ok

        try:
            guard = {"repath_guard": admit} if flood else {"directed_guard": admit}
            sent = await bridge._packet_injector(pkt, wait_for_ack=False, **guard)
        except Exception:
            bridge.stats.record_tx_error()
            if grants is not None:
                grants.not_awaited(ack)
            raise
        if not sent:
            if not admitted:
                # The guard never passed, so the engine returned before any radio call.
                raise reopen("declined before transmit")
            bridge.stats.record_tx_error()
            if grants is not None:
                # The worker repeats nothing after this answer, so nothing is waited for.
                grants.not_awaited(ack)
            raise Refused("handoff unconfirmed")
        if ping and admitted:
            grants.offer_flood_fallback(request_id, timeout_ms=timeout)
        elif again and admitted:
            grants.flooded_twice(request_id)
        elif fallback and admitted:
            # A flood is sent once as well. One that went out in place of the directed reply
            # to a far radio may go out once more if its receipt does not come.
            grants.offer_flood_retry(request_id, timeout_ms=timeout)
        if admitted and track_saved:
            grants.routes.sent(n, path, reservation[-1], timeout)
        bridge.stats.record_tx(is_flood=flood)
        data["sent"] = True
        return data
