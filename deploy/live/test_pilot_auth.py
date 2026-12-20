"""RF-silent tests of the CherryPy capability used by the two pilot handlers."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cherrypy
from repeater.web.pilot_auth import require_pilot, check_reply
from repeater.web.pilot_requests import GRANT_SECONDS, SETTLE_MAX, RequestGrants


class PilotAuthTests(unittest.TestCase):
    def setUp(self):
        self.policy = dict(
            token="ab" * 32, name="G3", station="aa" * 32, peer="ff" * 32, reply="HELP info"
        )
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.policy_file = Path(directory) / "edge-policy"
        self.policy_file.write_text(json.dumps(self.policy))
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=directory))
        self.req = SimpleNamespace(
            method="GET",
            remote=SimpleNamespace(ip="127.0.0.1"),
            query_string="",
            headers={
                "X-API-Key": self.policy["token"],
                "X-Edge-Companion": "G3",
                "X-Edge-Peer": "ff" * 32,
                "X-Edge-Station": "aa" * 32,
            },
        )
        self.enterContext(patch.object(cherrypy, "request", self.req))

    def test_single_pair_only(self):
        @require_pilot
        def pilot_events():
            return True

        self.assertTrue(pilot_events())
        for key, value in (
            ("X-API-Key", ""),
            ("X-Edge-Peer", "ee" * 32),
            ("Origin", "https://example.invalid"),
        ):
            with patch.dict(self.req.headers, {key: value}), self.assertRaises(cherrypy.HTTPError):
                pilot_events()
        self.req.remote.ip = "192.0.2.1"
        with self.assertRaises(cherrypy.HTTPError):
            pilot_events()

    def test_stream_endpoint_asks_for_a_welcome_only_on_the_exact_header(self):
        from repeater.web import companion_endpoints, pilot_events

        api = SimpleNamespace(_get_bridge=lambda name=None: object(), _run_async=None,
                              daemon_instance=SimpleNamespace(dispatcher=None))
        seen = []

        def frames(*args, **options):
            seen.append(options)
            return iter(())

        with patch("repeater.directed_reply.active_bridge", return_value=True), \
                patch.object(pilot_events, "frames", frames), \
                patch.object(cherrypy, "response", SimpleNamespace(headers={})):
            for value, expected in ((None, False), ("1", True), ("0", False), ("true", False), ("11", False)):
                with patch.dict(self.req.headers, {} if value is None else {"X-Edge-Welcome": value}):
                    companion_endpoints.CompanionAPIEndpoints.pilot_events(api)
                self.assertIs(seen[-1]["welcome"], expected, value)
        self.assertEqual(len(seen), 5)

    def test_wywo_filter_update_requires_local_command_mode_post(self):
        @require_pilot
        def wywo_watches():
            return True

        self.req.method = "POST"
        with self.assertRaises(cherrypy.HTTPError):
            wywo_watches()
        self.policy_file.write_text(json.dumps(self.policy | {"mode":"commands-v1", "live_commands":True}))
        self.assertTrue(wywo_watches())
        self.req.method = "GET"
        with self.assertRaises(cherrypy.HTTPError):
            wywo_watches()
        self.req.method = "POST"
        with patch.dict(self.req.headers, {"Origin":"http://example.invalid"}), self.assertRaises(cherrypy.HTTPError):
            wywo_watches()

    def test_visitor_watch_filter_is_explicit_and_distinct_from_approved_filters(self):
        from repeater.web import pilot_events
        from repeater.web.pilot_auth import wywo_watches

        self.req.method = "POST"
        self.policy.update(mode="commands-v1", live_commands=True)
        key = "c1" * 32
        watches = {key: ["#testing"]}
        body = dict(companion="G3", station=self.policy["station"], peer=self.policy["peer"],
                    channels=["Public"], all_posts=[], session="session", visitor_watches=watches)
        api = SimpleNamespace(_get_json_body=lambda: body, _get_bridge=lambda name: "bridge",
                              _run_async=lambda result: result, _success=lambda result: result)
        seen = []
        with patch.object(pilot_events, "configure_watches", lambda *args: seen.append(args)):
            for change in ({}, {"visitors": "open"}, {"visitors": "open", "visitor_wywo": 1},
                           {"visitors": "shadow", "visitor_wywo": True}):
                self.policy_file.write_text(json.dumps(self.policy | change))
                with self.assertRaises(cherrypy.HTTPError):
                    wywo_watches(api)
            self.policy_file.write_text(json.dumps(self.policy | {"visitors": "open", "visitor_wywo": True}))
            for value in (False, [], None):
                with patch.dict(body, visitor_watches=value), self.assertRaises(cherrypy.HTTPError):
                    wywo_watches(api)
            wywo_watches(api)
        self.assertEqual(seen, [("bridge", self.policy["peer"], "session", ["Public"], [], watches)])

    def test_public_channel_reply_needs_scoped_loopback_and_native_commissioning(self):
        @require_pilot
        def bot_reply():
            return True

        self.req.method = "POST"
        self.policy.update(mode="commands-v1", live_commands=True)
        for scope in (None, True, "dm", "#other", "#bot"):
            self.policy_file.write_text(json.dumps(self.policy | {"linktest_live":scope}))
            if scope == "#bot":
                self.assertTrue(bot_reply())
            else:
                with self.assertRaises(cherrypy.HTTPError):
                    bot_reply()
        self.req.method = "GET"
        with self.assertRaises(cherrypy.HTTPError):
            bot_reply()

    def test_manual_discovery_requires_explicit_independent_policy(self):
        @require_pilot
        def manual_advert():
            return True

        self.req.method = "POST"
        self.policy.update(mode="commands-v1", live_commands=True)
        for value in (False, "true", True):
            self.policy_file.write_text(json.dumps(self.policy | {"allow_manual_advert": value}))
            if value is True:
                self.assertTrue(manual_advert())
            else:
                with self.assertRaises(cherrypy.HTTPError):
                    manual_advert()
        self.req.method = "GET"
        with self.assertRaises(cherrypy.HTTPError):
            manual_advert()

    def test_scoped_send(self):
        @require_pilot
        def directed_text(body):
            check_reply(body)
            return True

        self.req.method = "POST"
        body = dict(
            companion_name="G3", sender_public_key="aa" * 32, pub_key="ff" * 32, text="HELP info"
        )
        self.assertTrue(directed_text(body))
        for bad in ({"companion_name": "Rover"}, {"pub_key": "ff"}, {"text": "unsolicited"}):
            with self.assertRaises(cherrypy.HTTPError):
                directed_text(body | bad)
        self.req.query_string = "anything=1"
        with self.assertRaises(cherrypy.HTTPError):
            directed_text(body)

    def test_full_mode_requires_authenticated_request_id_and_both_keys(self):
        self.policy.pop("reply")
        self.policy.update(mode="commands-v1", live_commands=True)
        self.policy_file.write_text(json.dumps(self.policy))

        @require_pilot
        def directed_text(body):
            return check_reply(body)

        self.req.method = "POST"
        body = dict(
            companion_name="G3",
            sender_public_key="aa" * 32,
            pub_key="ff" * 32,
            text="variable radio measurements",
            request_id="ab" * 32,
        )
        self.assertTrue(directed_text(body))
        for change in ({"request_id": None}, {"request_id": "00"}, {"pub_key": "ac" * 32}):
            with self.assertRaises(cherrypy.HTTPError):
                directed_text(body | change)
        for change in ({"mode": "help"}, {"live_commands": False}):
            self.policy_file.write_text(json.dumps(self.policy | change))
            with self.assertRaises(cherrypy.HTTPError):
                directed_text(body)

    def test_a_visitors_reply_needs_an_answering_stage_and_somebody_elses_full_key(self):
        self.policy.pop("reply")
        self.policy.update(mode="commands-v1", live_commands=True)

        @require_pilot
        def directed_text(body):
            return check_reply(body)

        self.req.method = "POST"
        visitor, other = "c1" * 32, "c2" * 32
        body = dict(companion_name="G3", sender_public_key="aa" * 32, pub_key=visitor, text="reply",
                    request_id="ab" * 32, visitor=True)

        def allowed(policy, changes=None):
            self.policy_file.write_text(json.dumps(self.policy | policy))
            try:
                return directed_text(body | (changes or {})) is True
            except cherrypy.HTTPError as refused:
                self.assertEqual(refused.status, 403)
                return False

        # No stage, and the stages in which nobody new is answered.
        for stage in ({}, {"visitors": "off"}, {"visitors": "count"}, {"visitors": "shadow"},
                      {"visitors": "everyone"}, {"visitors": True}, {"visitors": None}):
            self.assertFalse(allowed(stage), stage)
        self.assertTrue(allowed({"visitors": "open"}))
        # The named stage answers the listed keys alone.
        named = {"visitors": "named", "visitor_keys": [visitor]}
        self.assertTrue(allowed(named))
        self.assertFalse(allowed(named, {"pub_key": other}))
        self.assertFalse(allowed({"visitors": "named"}))
        # Never the approved handset or the station itself, only a full key, only the exact
        # mark, and only for an authenticated message of this station's companion.
        for change in ({"pub_key": "ff" * 32}, {"pub_key": "aa" * 32}, {"pub_key": visitor[:12]},
                       {"pub_key": visitor.upper()}, {"pub_key": None}, {"visitor": 1}, {"visitor": "true"},
                       {"visitor": False}, {"visitor": None}, {"request_id": None}, {"request_id": "00"},
                       {"companion_name": "Rover"}, {"sender_public_key": "ab" * 32}):
            self.assertFalse(allowed({"visitors": "open"}, change), change)
        for change in ({"mode": "help"}, {"live_commands": False}):
            self.assertFalse(allowed({"visitors": "open"} | change), change)
        # Without the mark a reply goes to the approved handset or to nobody, as it always did.
        unmarked = {name: value for name, value in body.items() if name != "visitor"}
        self.policy_file.write_text(json.dumps(self.policy | {"visitors": "open"}))
        with self.assertRaises(cherrypy.HTTPError):
            directed_text(unmarked)
        self.assertTrue(directed_text(unmarked | {"pub_key": "ff" * 32}))
        # The mark does not widen what the approved handset's key may be sent.
        with self.assertRaises(cherrypy.HTTPError):
            directed_text(body | {"pub_key": "ff" * 32, "visitor": False})

    def test_stream_endpoint_passes_on_the_visitor_stage_the_worker_asked_for(self):
        from repeater.web import companion_endpoints, pilot_events

        api = SimpleNamespace(_get_bridge=lambda name=None: object(), _run_async=None,
                              daemon_instance=SimpleNamespace(dispatcher=None))
        seen = []

        def frames(*args, **options):
            seen.append(options)
            return iter(())

        with patch("repeater.directed_reply.active_bridge", return_value=True), \
                patch.object(pilot_events, "frames", frames), \
                patch.object(cherrypy, "response", SimpleNamespace(headers={})):
            for value, wywo in ((None, None), ("count", "true"), ("open", "1"), ("anything", "0")):
                headers = {} if value is None else {"X-Edge-Visitors": value, "X-Edge-Visitor-WYWO": wywo}
                with patch.dict(self.req.headers, headers):
                    companion_endpoints.CompanionAPIEndpoints.pilot_events(api)
                # The header is only a request. The stage in the policy file decides (pilot_events.py).
                self.assertEqual(seen[-1]["visitors"], value)
                self.assertIs(seen[-1]["visitor_wywo"], wywo == "1")
        self.assertEqual(len(seen), 4)

    def test_stats_endpoint_requires_scoped_full_mode_policy(self):
        @require_pilot
        def pilot_stats():
            return True

        with self.assertRaises(cherrypy.HTTPError):
            pilot_stats()
        self.policy.update(mode="commands-v1", live_commands=True)
        self.policy_file.write_text(json.dumps(self.policy))
        self.assertTrue(pilot_stats())
        self.req.method = "POST"
        with self.assertRaises(cherrypy.HTTPError):
            pilot_stats()

    def test_request_ledger_issues_once_and_expires(self):
        grants = RequestGrants()
        request = "ab" * 32
        self.assertFalse(grants.offer("invalid"))
        with patch("time.monotonic", return_value=100):
            self.assertIsNone(grants.claim(request))
            self.assertTrue(grants.offer(request))
            self.assertFalse(grants.offer(request))
            self.assertEqual(grants.claim(request), 100 + GRANT_SECONDS)
            self.assertIsNone(grants.claim(request))
            self.assertFalse(grants.offer(request))
            self.assertTrue(grants.offer("ba" * 32))
        # The worker holds a reply for up to 75 s, so the opportunity must outlast that.
        with patch("time.monotonic", return_value=100 + 80):
            self.assertEqual(grants.available("ba" * 32), 100 + GRANT_SECONDS)
        with patch("time.monotonic", return_value=100 + GRANT_SECONDS):
            self.assertIsNone(grants.claim("ba" * 32))

    def test_return_path_is_frozen_for_the_lifetime_of_its_grant(self):
        grants = RequestGrants()
        request = "ab" * 32
        observed = dict(route="relayed", hops=2, path_hashes=["ab01", "cd02"])
        expected = (bytes.fromhex("cd02"), bytes.fromhex("ab01"))
        with patch("time.monotonic", return_value=100):
            self.assertTrue(grants.offer(request, observed))
            observed["path_hashes"].reverse()
            self.assertFalse(grants.offer(request, observed))
            self.assertIsNotNone(grants.claim(request))
            self.assertEqual(grants.return_path(request), expected)
            self.assertTrue(grants.release(request))
            self.assertEqual(grants.return_path(request), expected)
        with patch("time.monotonic", return_value=100 + GRANT_SECONDS):
            self.assertEqual(grants.return_path(request), ())

    def test_copy_requires_a_live_matching_relay_observation_of_the_same_width(self):
        grants = RequestGrants()
        first, direct, weak, other = "ab"*32, "cd"*32, "0d"*32, "ef"*32
        shorter = dict(route="relayed", hops=1, path_hashes=["99"])
        with patch("time.monotonic", return_value=100):
            self.assertTrue(grants.offer(first, dict(route="relayed", hops=2, path_hashes=["10", "20"])))
            self.assertTrue(grants.offer(direct, dict(route="direct", hops=0, snr_db=12.5)))
            self.assertTrue(grants.offer(weak, dict(route="direct", hops=0, snr_db=0.0)))
            grants.observe_copy(first, shorter | {"path_hashes": ["aa99"]})
            grants.observe_copy(other, shorter)
            grants.observe_copy(direct, shorter)
            grants.observe_copy(weak, shorter)
            # Heard clearly with no relay between: later copies add no relay. Heard weakly: they do.
            self.assertEqual(grants.return_path(direct), ())
            self.assertEqual(grants.return_path(weak), (bytes([0x99]),))
            self.assertIsNone(grants.available(other))
        with patch("time.monotonic", return_value=100 + SETTLE_MAX):
            grants.observe_copy(first, shorter)
            self.assertEqual(grants.return_path(first), (bytes([32]), bytes([16])))

    def test_only_complete_relay_paths_can_guide_a_reply(self):
        from repeater.web.pilot_requests import reverse_path
        for route, hops, path in (
            ("unknown", 1, ["01"]), ("direct", 1, ["01"]), ("relayed", 0, []),
            ("relayed", 2, ["01"]), ("relayed", 2, ["01", "0203"]),
            ("relayed", 1, ["zz"]), ("relayed", 1, ["01  "]), ("relayed", 1, ["01020304"]),
            ("relayed", 64, ["01"] * 64), ("relayed", 22, ["010203"] * 22),
        ):
            with self.subTest(route=route, hops=hops, path=path):
                self.assertEqual(reverse_path(dict(route=route, hops=hops, path_hashes=path)), ())
        self.assertEqual(len(reverse_path(dict(route="relayed", hops=32, path_hashes=["abcd"] * 32))), 32)

    def test_grants_have_bounded_storage_on_command_burst(self):
        grants = RequestGrants()
        with patch("time.monotonic", return_value=100):
            for i in range(128):
                self.assertTrue(grants.offer(f"{i:064x}"))
            self.assertFalse(grants.offer("ff" * 32))
        with patch("time.monotonic", return_value=101 + GRANT_SECONDS):
            self.assertTrue(grants.offer("ff" * 32))
            self.assertEqual(len(grants.entries), 1)


if __name__ == "__main__":
    unittest.main()
