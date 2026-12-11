"""A local capability for exactly one station/handset pair and its requested replies.

Where the station's policy names a visitor stage that answers (deploy/openhop/visitor_events.py),
a reply may also go to a person the station has not approved: only when the request says so,
only to the key it names, and only against an opportunity that this key's own message opened.
"""

import hmac
import json
import os
import re
from functools import wraps
from pathlib import Path

import cherrypy

from .pilot_requests import valid_request


def command_mode(policy):
    return policy.get("live_commands") is True and policy.get("mode") == "commands-v1"


def require_pilot(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        req = cherrypy.request
        if (
            req.remote.ip != "127.0.0.1"
            or req.query_string
            or any(h in req.headers for h in ("Forwarded", "X-Forwarded-For", "Origin"))
        ):
            raise cherrypy.HTTPError(403, "Local pilot required")
        try:
            policy = json.loads(
                (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "edge-policy").read_bytes()
            )
        except (OSError, KeyError, ValueError):
            raise cherrypy.HTTPError(503, "Pilot unavailable")
        mode = policy.get("service_mode", "PILOT")
        review = policy.get("deployment_review")
        if mode != "PILOT" and not (
            mode == "ENABLED" and command_mode(policy) and isinstance(review, str) and review.strip()
        ):
            raise cherrypy.HTTPError(403, "Service commissioning unavailable")
        key = req.headers.get("X-API-Key", "")
        if not key.isascii() or not hmac.compare_digest(key, policy["token"]):
            raise cherrypy.HTTPError(403, "Pilot authentication required")
        req.edge_help_policy = policy
        if func.__name__ == "pilot_events":
            if req.method != "GET" or (
                req.headers.get("X-Edge-Companion"),
                req.headers.get("X-Edge-Station"),
                req.headers.get("X-Edge-Peer"),
            ) != (policy["name"], policy["station"], policy["peer"]):
                raise cherrypy.HTTPError(403, "Pilot identity mismatch")
        elif func.__name__ == "wywo_watches" and req.method == "POST" and command_mode(policy):
            pass
        elif func.__name__ == "pilot_stats" and req.method == "GET" and command_mode(policy):
            pass
        elif (func.__name__ == "manual_advert" and req.method == "POST" and command_mode(policy)
              and policy.get("allow_manual_advert") is True):
            pass
        elif (func.__name__ == "bot_reply" and req.method == "POST" and command_mode(policy)
              and policy.get("linktest_live") == "#bot"):
            pass
        elif func.__name__ == "directed_text" and req.method == "POST":
            pass
        else:
            raise cherrypy.HTTPError(403, "Pilot operation unavailable")
        return func(*args, **kwargs)

    # These endpoints replace the general API credential with the narrower capability.
    wrapper._cp_config = {"tools.require_auth.on": False}
    return wrapper


def check_reply(body):
    policy = cherrypy.request.edge_help_policy
    if isinstance(body, dict) and "visitor" in body:
        # A reply to a person the station has not approved. The stage must be one that
        # answers, the key must be somebody else's, in the named stage one of the listed
        # keys, and the request id must name an authenticated message.
        key, stage = body.get("pub_key"), policy.get("visitors")
        if (body["visitor"] is not True or not command_mode(policy) or stage not in ("named", "open")
                or (body.get("companion_name"), body.get("sender_public_key")) != (policy["name"], policy["station"])
                or not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key)
                or key in (policy["station"], policy["peer"])
                or (stage == "named" and key not in policy.get("visitor_keys", ()))
                or not valid_request(body.get("request_id"))):
            raise cherrypy.HTTPError(403, "Visitor reply unavailable")
        return True
    if not isinstance(body, dict) or (
        body.get("companion_name"),
        body.get("sender_public_key"),
        body.get("pub_key"),
    ) != (policy["name"], policy["station"], policy["peer"]):
        raise cherrypy.HTTPError(403, "Pilot identity mismatch")
    if command_mode(policy):
        if not valid_request(body.get("request_id")):
            raise cherrypy.HTTPError(403, "Authenticated command required")
        return True
    if not isinstance(policy.get("reply"), str) or body.get("text") != policy["reply"]:
        raise cherrypy.HTTPError(403, "Outside authorized HELP exchange")
    return False


@cherrypy.expose
@cherrypy.tools.json_out()
@require_pilot
def wywo_watches(self, **kwargs):
    """Set receive filters for this authenticated loopback SSE subscription."""
    from .pilot_events import configure_watches

    body = self._get_json_body()
    policy = cherrypy.request.edge_help_policy
    if not isinstance(body, dict) or (body.get("companion"), body.get("station"), body.get("peer")) != (
            policy["name"], policy["station"], policy["peer"]):
        raise cherrypy.HTTPError(403, "Pilot identity mismatch")
    if "visitor_watches" in body and (policy.get("visitor_wywo") is not True
                                      or policy.get("visitors") not in ("named", "open")
                                      or not isinstance(body["visitor_watches"], dict)):
        raise cherrypy.HTTPError(403, "Visitor watches unavailable")
    bridge = self._get_bridge(name=policy["name"])
    try:
        data = self._run_async(configure_watches(bridge, policy["peer"], body.get("session"), body.get("channels"),
                                                 body.get("all_posts"), body.get("visitor_watches")))
    except ValueError as exc:
        raise cherrypy.HTTPError(409, "WYWO subscription unavailable") from exc
    return self._success(data)
