"""Single-use, operator-requested zero-hop discovery for the commissioned companion."""

import hmac
import re
import secrets
import time

import cherrypy
from openhop_core.protocol import PacketBuilder
from openhop_core.protocol.constants import (
    ADVERT_FLAG_HAS_NAME, ADVERT_FLAG_IS_CHAT_NODE, PAYLOAD_TYPE_ADVERT, ROUTE_TYPE_DIRECT,
)

from repeater.web.pilot_auth import require_pilot


def reservation_deadline(proof, signing_key, station, quote):
    """Validate the governor's authenticated, short-lived reservation for this exact quote."""
    if not isinstance(proof, dict) or set(proof) != {"statement", "signature"}:
        return None
    statement, signature = proof["statement"], proof["signature"]
    if (not isinstance(statement, str) or len(statement) > 200 or not statement.isascii()
            or not isinstance(signature, str) or not re.fullmatch("[0-9a-f]{64}", signature)):
        return None
    fields = statement.split("|")
    if (len(fields) != 5 or fields[:3] != ["mesh-edge/advert/v1", station, quote]
            or not re.fullmatch("[0-9a-f]{32}", fields[3]) or fields[3] == quote
            or not re.fullmatch("[0-9]{1,16}", fields[4])):
        return None
    expires = int(fields[4])
    if not 0 < expires - int(time.time() * 1000) <= 5000:
        return None
    expected = hmac.digest(bytes.fromhex(signing_key), statement.encode("ascii"), "sha256").hex()
    return expires if hmac.compare_digest(expected, signature) else None


class ManualAdvert:
    def __init__(self):
        self.pending = None

    async def process(self, daemon, bridge, name, sender, operation, token=None, *, signing_key=None, proof=None):
        from repeater.directed_reply import Refused

        try:
            return await self._process(daemon, bridge, name, sender, operation, token, signing_key, proof)
        except Refused as exc:
            return {"sent": False, "reason": str(exc)}

    async def _process(self, daemon, bridge, name, sender, operation, token, signing_key, proof):
        from repeater.directed_reply import Refused, active_bridge, radio_state

        if not isinstance(signing_key, str) or not re.fullmatch("[0-9a-f]{64}", signing_key):
            raise Refused("discovery signing capability missing")
        if not active_bridge(daemon, bridge, sender, name):
            raise Refused("companion identity mismatch")
        if not getattr(daemon.repeater_handler, "directed_single_attempt", False):
            raise Refused("single attempt unavailable")
        if operation == "quote":
            self.pending = None
            packet = PacketBuilder.create_advert(
                local_identity=bridge._identity, name=bridge.prefs.node_name,
                flags=ADVERT_FLAG_IS_CHAT_NODE | ADVERT_FLAG_HAS_NAME, route_type="direct",
            )
            bridge._apply_path_hash_mode(packet)
            wire = packet.write_to()
            if (packet.get_route_type() != ROUTE_TYPE_DIRECT or packet.get_payload_type() != PAYLOAD_TYPE_ADVERT
                    or packet.get_path_hash_count() != 0 or not 0 < len(wire) <= 255
                    or len(wire) != packet.get_raw_length()):
                raise Refused("invalid zero-hop advert")
            profile, cost, pct = radio_state(daemon, len(wire))
            token = secrets.token_hex(16)
            self.pending = (token, time.monotonic() + 5, bridge, packet, wire, profile, cost, pct)
            return {"sent": False, "quote_token": token, "estimated_ms": cost, "local_tx_pct": pct,
                    "sender_public_key": sender.hex(), "zero_hop": True, "queue_clear": True,
                    "observed_at": time.time()}
        if operation != "send" or not self.pending or not isinstance(token, str) or not token.isascii():
            raise Refused("invalid quote")
        quoted, deadline, owner, packet, wire, profile, cost, pct = self.pending
        if not hmac.compare_digest(quoted, token):
            raise Refused("invalid quote")
        approved_until = reservation_deadline(proof, signing_key, sender.hex(), quoted)
        if approved_until is None:
            raise Refused("invalid governor reservation")
        self.pending = None

        def admit(candidate, *, inside=True):
            if (time.monotonic() >= deadline or not 0 < approved_until - int(time.time() * 1000) <= 5000
                    or owner is not bridge or candidate is not packet
                    or candidate.write_to() != wire or not active_bridge(daemon, bridge, sender, name)):
                return False
            try:
                current, estimate, load = radio_state(daemon, len(wire), inside_inject=inside)
                return current == profile and estimate == cost and load <= pct
            except (Refused, ValueError, AttributeError):
                return False

        if not admit(packet, inside=False):
            raise Refused("quote changed")
        sent = await bridge._packet_injector(packet, wait_for_ack=False, directed_guard=admit)
        if sent:
            bridge.stats.record_tx(is_flood=False)
        else:
            bridge.stats.record_tx_error()
        return {"sent": bool(sent), "zero_hop": True, "sender_public_key": sender.hex()}


@cherrypy.expose
@cherrypy.tools.json_out()
@require_pilot
def manual_advert(self):
    self._require_post()
    body = self._get_json_body()
    policy = cherrypy.request.edge_help_policy
    if (not isinstance(body, dict) or set(body) - {"operation", "quote_token", "proof"}
            or body.get("operation") not in ("quote", "send")):
        raise cherrypy.HTTPError(400, "Invalid discovery request")
    name = policy["name"]
    bridge = self._get_bridge(name=name)
    if not hasattr(self, "_edge_advert"):
        self._edge_advert = ManualAdvert()
    signing_key = policy.get("manual_advert_key")
    if (not isinstance(signing_key, str) or not re.fullmatch("[0-9a-f]{64}", signing_key)
            or hmac.compare_digest(signing_key, policy["token"])):
        raise cherrypy.HTTPError(403, "Discovery signing capability unavailable")
    result = self._run_async(self._edge_advert.process(
        self.daemon_instance, bridge, name, bytes.fromhex(policy["station"]),
        body["operation"], body.get("quote_token"), signing_key=signing_key, proof=body.get("proof")))
    return self._success(result)
