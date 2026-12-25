"""RF-silent tests of the CherryPy capability used by the two pilot handlers."""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cherrypy
from openhop_core.companion.timing import calc_flood_timeout_ms
from repeater.web.pilot_auth import require_pilot, check_reply
from repeater.web.pilot_requests import (
    ACK_CEILING, ACK_FLOOR, FAR_RELAYS, FLOOD_HOP_MS, FLOOD_WAIT_MAX_MS, GRANT_SECONDS, HOLD_SECONDS, MESSAGE_SECONDS,
    MIRROR_PATIENCE, RETRY_PATIENCE, ROUTE_GRACE, SETTLE_MAX, SETTLE_MIN, SETTLE_QUIET, WORKER_HOLD, Messages,
    RequestGrants, flood_fallback_id, flood_retry_id, flood_wait_ms, follow_up_id, reply_digest,
)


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


class FloodedReplies(unittest.TestCase):
    """The table's part in a reply that is flooded: how long its receipt is awaited, how far
    away its radio is, when it is flooded in place of the directed packet, and the one flood
    more it may then get (pilot_requests.py). No radio, and the clock stands where a test puts it."""

    WORDS = reply_digest("Pong, far.", 1900000000)

    def at(self, moment):
        return patch("time.monotonic", return_value=moment)

    @staticmethod
    def through(relays, width=1):
        """What the station saw of a flooded DM whose first copy crossed this many relays."""
        return dict(route="relayed", hops=relays, snr_db=9.5, rssi_dbm=-88,
                    path_hashes=[bytes([0x30 + n] * width).hex() for n in range(relays)])

    def flooded_first(self, *, arrived=100, handed=104, tag=41, timeout_ms=1000, opened=None, confirmed=None,
                      relays=7, grants=None, rid="ab" * 32):
        """The table after the confirmed handoff of a flood that was a reply's first transmission:
        the directed quote was refused, the flood was quoted in its place with this receipt wait,
        admitted to the radio and handed over (directed_reply.py). Returns the table and the ids
        of the request and of its two floods.

        relays: how many lie between the radios. Seven unless a test says otherwise: a far radio
        (FAR_RELAYS), whose flood one more may follow.
        opened: when the opportunity was opened, where that was later than the message arrived.
        An LLM MULTI's is opened when its copies are in, six seconds after it (bot_events.py).
        confirmed: when the handoff was confirmed, where the transmitter took its time over a
        packet it had admitted.
        grants, rid: the table that holds an older message of the radio, and the id of this
        newer one, where a test has more than one message."""
        grants = RequestGrants() if grants is None else grants
        first = flood_fallback_id(rid)
        with self.at(arrived if opened is None else opened):
            self.assertTrue(grants.offer(rid, self.through(relays), saved=(-1, b""), observed_at=arrived))
        with self.at(handed):
            grants.offer_flood_fallback(rid, mirror=True)
            self.assertIsNotNone(grants.claim(first))
            # Whether one more flood may follow is settled with the quote (directed_reply.py).
            grants.flood_handed(first, tag, self.WORDS, grants.far(first, -1, b""))
            grants.awaiting(first, tag, timeout_ms, 0)
        with self.at(handed if confirmed is None else confirmed):
            grants.offer_flood_retry(first, timeout_ms=timeout_ms)
        return grants, rid, first, flood_retry_id(rid)

    def no_route(self, *, arrived=100, asked=101):
        """The table after a DM that came as a directed packet from a radio the station holds no
        route to, once its reply has been asked for: the directed quote was refused, and the flood
        is on offer for the missing route (directed_reply.py). Returns the table and the ids of
        the request and of that flood."""
        grants, rid = RequestGrants(), "ab" * 32
        with self.at(arrived):
            # pilot_events.py names no route for a packet that was not itself a flood.
            self.assertTrue(grants.offer(rid, dict(route="unknown", hops=None), saved=(-1, b"")))
        with self.at(asked):
            grants.offer_flood_fallback(rid)
        return grants, rid, flood_fallback_id(rid)

    # ------------------------------------------------------------------ how long a flood's receipt is awaited

    def test_a_flooded_reply_waits_the_firmwares_own_time_when_no_relay_is_known_between_the_radios(self):
        for airtime in (82.176, 222, 508):
            base = calc_flood_timeout_ms(airtime)
            self.assertEqual(base, int(500 + 16 * airtime))
            # No relay, and everything that is no count of relays.
            for relays in (0, None, True, False, -1, -6, 6.0, "6"):
                with self.subTest(airtime=airtime, relays=relays):
                    self.assertEqual(flood_wait_ms(base, airtime, relays), base)

    def test_a_flooded_reply_waits_longer_for_every_relay_between_the_radios(self):
        # For each relay: six times the reply's own airtime, as the firmware allows a directed
        # hop, and FLOOD_HOP_MS for the PATH that carries the receipt back.
        self.assertEqual((FLOOD_HOP_MS, FLOOD_WAIT_MAX_MS), (1000, 45000))
        airtime = 222
        base = calc_flood_timeout_ms(airtime)
        waits = [flood_wait_ms(base, airtime, relays) for relays in range(21)]
        self.assertEqual(waits[:9], [4052, 4052, 5164, 7496, 9828, 12160, 14492, 16824, 19156])
        for relays in range(2, 19):
            self.assertEqual(waits[relays + 1] - waits[relays], 6 * airtime + FLOOD_HOP_MS, relays)
        self.assertEqual(waits, sorted(waits))
        # An airtime with a fraction: whole milliseconds, as the firmware counts its own.
        self.assertEqual(flood_wait_ms(calc_flood_timeout_ms(82.176), 82.176, 6), 9458)

    def test_a_flooded_reply_never_waits_less_than_the_firmware_would(self):
        # One or two relays add less than the firmware allows a long reply anyway.
        self.assertEqual(calc_flood_timeout_ms(508), 8628)
        self.assertEqual([flood_wait_ms(8628, 508, relays) for relays in (1, 2, 3)], [8628, 8628, 12644])
        for airtime in (20, 82.176, 222, 324, 410, 508, 2000, 6000):
            base = calc_flood_timeout_ms(airtime)
            for relays in range(70):
                self.assertGreaterEqual(flood_wait_ms(base, airtime, relays), base, (airtime, relays))

    def test_a_flooded_reply_waits_no_longer_than_the_cap_unless_the_firmware_itself_would(self):
        for airtime, relays, wait in ((508, 10, 40980), (508, 11, 45000), (508, 12, 45000), (222, 19, 44808),
                                      (222, 20, 45000), (222, 63, 45000), (222, 64, 45000), (222, 100000, 45000)):
            with self.subTest(airtime=airtime, relays=relays):
                self.assertEqual(flood_wait_ms(calc_flood_timeout_ms(airtime), airtime, relays), wait)
        # A radio so slow that the firmware waits longer than the cap for any flood: its time stands.
        base = calc_flood_timeout_ms(3000)
        self.assertEqual(base, 48500)
        for relays in (0, 1, 6, 12, 63):
            self.assertEqual(flood_wait_ms(base, 3000, relays), base, relays)

    # ------------------------------------------------------------------ how far away the radio is

    def test_distance_is_the_relay_count_of_the_first_copy_even_when_its_path_cannot_be_reversed(self):
        cases = (
            (self.through(6), 6, 6),
            (self.through(9, width=2), 9, 9),
            (dict(route="relayed", hops=7), 7, 0),                                            # the count alone
            (dict(route="relayed", hops=7, path_hashes=["31", "32", "33"]), 7, 0),            # fewer hashes than relays
            (dict(route="relayed", hops=8, path_hashes=["31", "3233"] + ["34"] * 6), 8, 0),   # hashes of two widths
            (dict(route="relayed", hops=40, path_hashes=["313233"] * 40), 40, 0),             # more than a path holds
        )
        for number, (observation, relays, reversible) in enumerate(cases):
            with self.subTest(observation=observation), self.at(100):
                grants, rid = RequestGrants(), "%02x" % (0xa0 + number) * 32
                self.assertTrue(grants.offer(rid, observation))
                self.assertEqual(len(grants.return_path(rid)), reversible)
                self.assertEqual(grants.distance(rid, -1, b""), relays)

    def test_distance_of_a_message_that_came_as_a_directed_packet_is_the_length_of_the_saved_route(self):
        grants, plain = RequestGrants(), "a1" * 32
        with self.at(100):
            self.assertTrue(grants.offer(plain))
            # A saved route is as long as its hop count says, whatever the width of its hashes (n & 63).
            for n, relays in ((0, 0), (1, 1), (5, 5), (6, 6), (63, 63), (0x42, 2), (0x47, 7), (0x86, 6), (0x8c, 12)):
                with self.subTest(saved_route=n):
                    self.assertEqual(grants.distance(plain, n, b"K" * (n & 63) * ((n >> 6) + 1)), relays)
            # With no saved route nothing is known, and the answer is 0.
            for n in (None, -1, 255):
                with self.subTest(saved_route=n):
                    self.assertEqual(grants.distance(plain, n, b""), 0)
            # A request the table does not hold has only the saved route to go by.
            self.assertEqual([grants.distance("a4" * 32, n, b"K" * max(n or 0, 0) if n != 255 else b"")
                              for n in (None, -1, 255, 0, 4)], [0, 0, 0, 0, 4])

    def test_distance_is_not_read_from_a_message_that_did_not_come_through_relays_by_flood(self):
        # Heard with no relay between, or sent as a directed packet: whatever count comes with
        # it is no count of the relays between the two radios. A flood then waits the firmware's time.
        for number, observation in enumerate((None, dict(route="direct", hops=0, snr_db=3.0),
                                              dict(route="unknown", hops=1), dict(route="unknown", hops=7))):
            with self.subTest(observation=observation), self.at(100):
                grants, rid = RequestGrants(), "%02x" % (0xb0 + number) * 32
                self.assertTrue(grants.offer(rid, observation))
                self.assertEqual((grants.distance(rid, -1, b""), grants.distance(rid, 255, b"")), (0, 0))

    def test_distance_counts_a_relay_path_that_a_later_copy_or_an_earlier_message_supplied(self):
        grants, weak, borrowed = RequestGrants(), "c1" * 32, "c2" * 32
        with self.at(100):
            # First heard weakly with no relay between, then through three relays.
            self.assertTrue(grants.offer(weak, dict(route="direct", hops=0, snr_db=0.0)))
            self.assertEqual(grants.distance(weak, -1, b""), 0)
            grants.observe_copy(weak, self.through(3))
            self.assertEqual((len(grants.return_path(weak)), grants.distance(weak, -1, b"")), (3, 3))
            # A directed DM whose reply borrows the relays of an earlier flood from that radio.
            self.assertTrue(grants.offer(borrowed, dict(route="unknown", hops=0),
                                         recent_path=(b"\x33", b"\x32", b"\x31", b"\x30")))
            # The most of that and of the saved route's length.
            self.assertEqual([grants.distance(borrowed, n, b"K" * max(n, 0)) for n in (-1, 2, 7)], [4, 4, 7])

    def test_distance_of_a_flooded_message_is_what_its_own_copies_showed_until_its_radio_teaches_a_route(self):
        # directed_reply.py names the contact's saved route as it is now. A route saved before a
        # flooded message is as old as the one its radio gave up when it flooded. A handset back
        # from a trip, heard with no relay between, still had a saved route of eight relays: its
        # flooded reply waited for its receipt as long as eight relays ask for, 32.9 s here and
        # not the firmware's 8.6 s, and it would count as a far radio, whose flood is repeated.
        airtime = 508
        base = calc_flood_timeout_ms(airtime)
        self.assertEqual((base, flood_wait_ms(base, airtime, 8)), (8628, 32884))
        stale, weak = (8, b"KLMNOPQR"), dict(route="direct", hops=0, snr_db=1.0, rssi_dbm=-101)
        directed = dict(route="unknown", hops=None)
        # (what the message showed, the saved route when it arrived, the saved route now, relays)
        cases = (
            (self.through(2), stale, stale, 2),         # a longer route from before the message does not count
            (self.through(2), (2, b"KL"), stale, 8),    # one that the radio's own PATH has taught since does
            (self.through(9), (2, b"KL"), (3, b"KLM"), 9),      # and never makes it nearer than its message showed
            (self.through(2), None, stale, 2),          # no route could be read on arrival: none counts as taught
            # A message that came as a directed packet showed nothing itself: the saved route is all there is.
            (directed, stale, stale, 8),
            (None, stale, stale, 8),
            (directed, (-1, b""), (-1, b""), 0),        # nothing is known: the firmware's own time
        )
        for number, (observation, saved, now, relays) in enumerate(cases):
            with self.subTest(observation=observation, saved_route=saved, route_now=now), self.at(100):
                grants, rid = RequestGrants(), "%02x" % (0xd0 + number) * 32
                self.assertTrue(grants.offer(rid, observation, saved=saved))
                self.assertEqual(grants.distance(rid, *now), relays)
                self.assertEqual(grants.flood_wait(rid, base, airtime, *now), flood_wait_ms(base, airtime, relays))
        with self.at(100):
            # That handset's reply, flooded in place of the directed packet: under the flood's id
            # too the distance is none and the wait is the firmware's. The old route does not
            # make it a far radio either.
            grants, rid = RequestGrants(), "ab" * 32
            first = flood_fallback_id(rid)
            self.assertTrue(grants.offer(rid, weak, saved=stale))
            grants.offer_flood_fallback(rid, mirror=True)
            for request_id in (rid, first):
                self.assertEqual((grants.distance(request_id, *stale),
                                  grants.flood_wait(request_id, base, airtime, *stale)), (0, base))
            self.assertFalse(grants.far(first, *stale))

    # ------------------------------------------------------------------ flooded in place of the directed packet

    def test_a_reply_that_would_cross_six_relays_or_more_does_not_go_out_as_a_directed_packet_first(self):
        # December 14 to 23: none of fifteen directed replies over six or more relays got its receipt.
        self.assertEqual(FAR_RELAYS, 6)
        with self.at(100):
            # The way the DM came, with no saved route beside it.
            for relays in (1, 2, 5, 6, 7, 12, 63):
                grants, rid = RequestGrants(), "d1" * 32
                self.assertTrue(grants.offer(rid, self.through(relays), saved=(-1, b"")))
                self.assertEqual(len(grants.return_path(rid)), relays)
                for unknown in (-1, 255):
                    self.assertEqual(grants.directed_first(rid, unknown, b""), relays < 6, relays)
            # A route the radio's own PATH taught after the DM arrived is followed while it is
            # shorter than that, however far the DM itself came, and not when it is as long.
            for came in (2, 9):
                grants, rid = RequestGrants(), "d2" * 32
                self.assertTrue(grants.offer(rid, self.through(came), saved=(-1, b"")))
                for n, path in ((0, b""), (2, b"KL"), (5, b"KLMNO"), (0x45, b"Kk" * 5), (0x85, b"Kkk" * 5)):
                    self.assertTrue(grants.taught(rid, n, path), (came, n))
                    self.assertTrue(grants.directed_first(rid, n, path), (came, n))
                for n, path in ((6, b"KLMNOP"), (7, b"KLMNOPQ"), (0x46, b"Kk" * 6), (0x86, b"Kkk" * 6),
                                (63, b"K" * 63)):
                    self.assertTrue(grants.taught(rid, n, path), (came, n))
                    self.assertFalse(grants.directed_first(rid, n, path), (came, n))
            # A route saved before the DM, with relays or with none, decides nothing: the way the DM came does.
            for saved in ((2, b"KL"), (0, b"")):
                for relays in (5, 6):
                    grants, rid = RequestGrants(), "d3" * 32
                    self.assertTrue(grants.offer(rid, self.through(relays), saved=saved))
                    self.assertFalse(grants.taught(rid, *saved))
                    self.assertEqual(grants.directed_first(rid, *saved), relays < 6, (saved, relays))

    def test_a_flood_on_offer_for_a_missing_route_becomes_the_flood_in_place_of_the_directed_packet(self):
        # The message came as a directed packet from a radio the station holds no route to, and
        # its flood was offered for that. Before the worker took it (a busy radio, the repeater's
        # own airtime), the handset's next attempt came by flood through eight relays: the reply
        # is now one that is flooded first (FAR_RELAYS).
        grants, rid, first = self.no_route(arrived=100, asked=101)
        offered = grants.entries[first]
        self.assertEqual((grants.recovery.mirror, grants.recovery.ready), (False, 100 + ROUTE_GRACE))
        self.assertFalse(grants.flood_first(rid))
        with self.at(123):
            grants.repeated(rid, "e1" * 32, self.through(8))
            self.assertTrue(grants.mirrors_flood(rid))
            self.assertFalse(grants.directed_first(rid, -1, b""))
            # The attempt itself changes nothing about the flood.
            self.assertEqual((grants.recovery.mirror, grants.recovery.ready), (False, 100 + ROUTE_GRACE))
            self.assertFalse(grants.flood_first(rid))
        made = 123 + SETTLE_MIN
        with self.at(made):
            # The worker asks for the reply again, and directed_reply.py answers it by flood. The
            # flood that is already on offer is that flood from now on. Before, this call changed
            # nothing: the reply was refused for the flood, and the flood for the way back the
            # attempt had shown ("direct route available"), until the worker gave the reply up.
            grants.offer_flood_fallback(rid, mirror=True)
            self.assertEqual((grants.recovery.mirror, grants.recovery.ready), (True, made))
            self.assertTrue(grants.flood_first(rid))
            # It is the opportunity that was offered, with the request's own expiry, and no other beside it.
            self.assertIs(grants.entries[first], offered)
            self.assertEqual(set(grants.entries), {rid, first})
            self.assertEqual((grants.available(rid), grants.available(first)), (100 + GRANT_SECONDS,) * 2)
        with self.at(made + 3):
            # Asking again does not renew it.
            grants.offer_flood_fallback(rid, mirror=True)
            self.assertEqual((grants.recovery.mirror, grants.recovery.ready), (True, made))
        # From that moment, and not from the one it was first offered at, the worker has as long
        # to take it as any flood in place of the directed packet. After that the reply is
        # quoted along the way the attempt came after all.
        self.assertGreater(made, 100 + ROUTE_GRACE + MIRROR_PATIENCE)
        with self.at(made + MIRROR_PATIENCE):
            self.assertTrue(grants.mirrors_flood(rid))
        with self.at(made + MIRROR_PATIENCE + 0.01):
            self.assertFalse(grants.mirrors_flood(rid))
        # An attempt that follows the message at once. The flood on offer still waits for the
        # PATH exchange then (ROUTE_GRACE). As the flood in place of the directed packet it
        # waits for the attempt's repeaters, which are done when the reply may be asked for
        # (settle_wait), and no longer for a route the station is not going to use.
        grants, rid, first = self.no_route(arrived=100, asked=101)
        with self.at(101):
            grants.repeated(rid, "e1" * 32, self.through(8))
        made = 101 + SETTLE_MIN
        self.assertLess(made, 100 + ROUTE_GRACE)
        with self.at(made):
            self.assertEqual(grants.settle_wait(rid), 0)
            self.assertIsNone(grants.available(first))
            grants.offer_flood_fallback(rid, mirror=True)
            self.assertEqual((grants.recovery.mirror, grants.recovery.ready), (True, made))
            self.assertEqual(grants.available(first), 100 + GRANT_SECONDS)

    def test_a_flood_that_follows_a_directed_reply_or_is_already_quoted_is_left_as_it_is(self):
        # Only a flood that is still on offer, for a reply nobody has quoted, is made the flood
        # in place of the directed packet.
        rid = "ab" * 32
        first = flood_fallback_id(rid)
        # A directed reply went out and waits for its receipt. The flood after it is the reply's
        # second transmission, and it keeps that wait whatever is asked.
        grants = RequestGrants()
        with self.at(100):
            self.assertTrue(grants.offer(rid, self.through(2), saved=(-1, b"")))
        with self.at(104):
            self.assertIsNotNone(grants.claim(rid))
            grants.recovery.ack, grants.recovery.sent, grants.recovery.handed = 41, self.WORDS, 104
            grants.offer_flood_fallback(rid, timeout_ms=1000)
        with self.at(108):
            grants.offer_flood_fallback(rid, mirror=True)
            self.assertEqual((grants.recovery.mirror, grants.recovery.ready), (False, 104 + ACK_FLOOR))
            self.assertFalse(grants.flood_first(rid))
            self.assertIsNone(grants.available(first))
        with self.at(104 + ACK_FLOOR):
            self.assertIsNotNone(grants.available(first))
        # The flood for a missing route is quoted, and on its way to the radio, when the attempt comes.
        grants, rid, first = self.no_route(arrived=100, asked=101)
        with self.at(100 + ROUTE_GRACE):
            self.assertIsNotNone(grants.claim(first))
        with self.at(108):
            grants.repeated(rid, "e1" * 32, self.through(8))
            grants.offer_flood_fallback(rid, mirror=True)
            self.assertEqual((grants.recovery.mirror, grants.recovery.ready), (False, 100 + ROUTE_GRACE))
            self.assertFalse(grants.flood_first(rid))
        # Each of the three is enough by itself. No call of the table's own leaves one of them
        # alone, so each is set here by hand. With none of them the flood is changed, as above.
        for taken in (None, "a directed reply was handed over", "the reply is quoted", "the flood is quoted"):
            with self.subTest(taken=taken):
                grants, rid, first = self.no_route(arrived=100, asked=101)
                with self.at(123):
                    grants.repeated(rid, "e1" * 32, self.through(8))
                    if taken == "a directed reply was handed over":
                        grants.recovery.ack = 41
                    elif taken:
                        which = rid if taken == "the reply is quoted" else first
                        grants.entries[which] = grants.entries[which]._replace(claimed=True)
                with self.at(127):
                    grants.offer_flood_fallback(rid, mirror=True)
                    self.assertEqual((grants.recovery.mirror, grants.recovery.ready),
                                     (False, 100 + ROUTE_GRACE) if taken else (True, 127))
                    self.assertEqual(grants.flood_first(rid), not taken)

    def test_the_directed_quote_is_held_back_only_while_a_flood_in_its_place_is_on_offer_and_not_taken(self):
        # flood_first is what directed_reply.py asks before it refuses the directed quote of a
        # reply that is to be flooded first. Refused with no such flood to ask for, the message
        # would get no answer.
        grants, rid = RequestGrants(), "ab" * 32
        first, second = flood_fallback_id(rid), flood_retry_id(rid)
        with self.at(100):
            self.assertFalse(grants.flood_first(rid))                    # a request the table does not hold
            self.assertTrue(grants.offer(rid, self.through(7), saved=(-1, b"")))
            self.assertFalse(grants.flood_first(rid))                    # no flood is on offer yet
        with self.at(104):
            grants.offer_flood_fallback(rid, mirror=True)
            self.assertTrue(grants.flood_first(rid))
            # It is asked under the request's own id.
            for other in (first, second, "cd" * 32):
                self.assertFalse(grants.flood_first(other))
            # Quoted, the flood is taken. A quote that never reached the radio puts it on offer again.
            self.assertIsNotNone(grants.claim(first))
            self.assertFalse(grants.flood_first(rid))
            self.assertTrue(grants.release(first))
            self.assertTrue(grants.flood_first(rid))
        with self.at(104 + MIRROR_PATIENCE + 1):
            # The worker's time to take it is over (mirrors_flood). It can still be asked for,
            self.assertFalse(grants.mirrors_flood(rid))
            self.assertIsNotNone(grants.available(first))
            self.assertTrue(grants.flood_first(rid))
            # until the reply is quoted as a directed packet after all, which withdraws it.
            self.assertIsNotNone(grants.claim(rid))
            self.assertNotIn(first, grants.entries)
            self.assertFalse(grants.flood_first(rid))
        # A flood for a missing route stands in place of nothing: a route that turns up is used.
        missing, rid, first = self.no_route(arrived=100, asked=101)
        for moment in (101, 100 + ROUTE_GRACE, 100 + ROUTE_GRACE + MIRROR_PATIENCE + 1):
            with self.at(moment):
                self.assertFalse(missing.flood_first(rid))
        # The flood in place of the directed packet has gone out. The one that may follow it
        # holds no directed quote back either: there is none to hold.
        sent, rid, first, second = self.flooded_first(arrived=100, handed=104)
        for moment in (104, 104 + ACK_FLOOR):
            with self.at(moment):
                self.assertFalse(sent.flood_first(rid))
        # A newer message withdraws the flood, and has none on offer itself until its reply is asked for.
        grants, newer = RequestGrants(), "cd" * 32
        with self.at(100):
            self.assertTrue(grants.offer(rid, self.through(7), saved=(-1, b"")))
            grants.offer_flood_fallback(rid, mirror=True)
            self.assertTrue(grants.flood_first(rid))
            self.assertTrue(grants.offer(newer, self.through(7), saved=(-1, b"")))
            self.assertFalse(grants.flood_first(rid) or grants.flood_first(newer))

    def test_a_table_with_no_place_left_offers_no_flood_in_place_of_the_directed_packet(self):
        # The table holds 128 opportunities (PilotAuthTests). A far message that took the last
        # place has none left for its flood. directed_reply.py then quotes the directed packet,
        # as it does without room in the flood limits. Before, it refused the reply for a flood
        # that was not there, for as long as the worker asked.
        rid = "ab" * 32
        first = flood_fallback_id(rid)

        def table(others):
            grants = RequestGrants()
            with self.at(100):
                for number in range(others):
                    self.assertTrue(grants.offer(f"{number:064x}"))
            return grants

        for others, offered in ((127, False), (126, True)):
            with self.subTest(other_requests=others):
                grants = table(others)
                with self.at(100):
                    self.assertTrue(grants.offer(rid, self.through(7), saved=(-1, b"")))
                with self.at(104):
                    grants.offer_flood_fallback(rid, mirror=True)
                    self.assertEqual(len(grants.entries), 128)
                    self.assertEqual(first in grants.entries, offered)
                    self.assertEqual((grants.recovery.mirror, grants.flood_first(rid)), (offered, offered))
                    # The reply itself is open either way.
                    self.assertEqual(grants.available(rid), 100 + GRANT_SECONDS)
        # A flood that has its place needs no other. In a table that is full with it, it is
        # still made the flood in place of the directed packet when a later attempt asks for that.
        grants = table(126)
        with self.at(100):
            self.assertTrue(grants.offer(rid, dict(route="unknown", hops=None), saved=(-1, b"")))
        with self.at(101):
            grants.offer_flood_fallback(rid)
            self.assertEqual(len(grants.entries), 128)
        with self.at(123):
            grants.repeated(rid, "e1" * 32, self.through(8))
        with self.at(127):
            grants.offer_flood_fallback(rid, mirror=True)
            self.assertEqual((grants.recovery.mirror, grants.recovery.ready), (True, 127))
            self.assertTrue(grants.flood_first(rid))

    # ------------------------------------------------------------------ one flood more

    def test_a_reply_flooded_first_may_be_flooded_once_more_under_an_id_of_its_own(self):
        grants, rid = RequestGrants(), "ab" * 32
        first, second = flood_fallback_id(rid), flood_retry_id(rid)
        # The worker derives the same id from the same words (mesh_edge/live_help.py).
        self.assertEqual(second, hashlib.sha256(f"{rid}:flood-retry".encode("ascii")).hexdigest())
        self.assertEqual(len({rid, first, second, follow_up_id(rid, 1)}), 4)
        with self.at(100):
            self.assertTrue(grants.offer(rid, self.through(7), saved=(-1, b"")))
            self.assertTrue(grants.is_flood_fallback(first) and grants.is_flood_fallback(second))
            self.assertEqual((grants.is_flood_retry(first), grants.is_flood_retry(second)), (False, True))
            self.assertFalse(grants.is_flood_fallback(rid) or grants.is_flood_retry(rid))
        with self.at(104):
            # The directed quote was refused, and the flood is on offer in its place.
            grants.offer_flood_fallback(rid, mirror=True)
            # Nothing stands by for a flood that has not gone out: not while it is on offer,
            grants.offer_flood_retry(first, timeout_ms=1000)
            self.assertNotIn(second, grants.entries)
            self.assertEqual(grants.claim(first), 100 + GRANT_SECONDS)
            # and not while it is only quoted.
            grants.offer_flood_retry(first, timeout_ms=1000)
            self.assertNotIn(second, grants.entries)
            grants.flood_handed(first, 41, self.WORDS, grants.far(first, -1, b""))
            grants.offer_flood_retry(first, timeout_ms=1000)
            # It keeps the request's expiry and its distance, and waits for the first flood's receipt.
            self.assertEqual((grants.entries[second].deadline, grants.entries[second].claimed),
                             (100 + GRANT_SECONDS, False))
            self.assertEqual((grants.distance(first, -1, b""), grants.distance(second, -1, b"")), (7, 7))
            self.assertEqual((grants.flood_ready(first), grants.flood_ready(second)), (104, 104 + ACK_FLOOR))
            self.assertIsNone(grants.available(second))
            self.assertIsNone(grants.claim(second))
        with self.at(104 + ACK_FLOOR - 0.01):
            self.assertIsNone(grants.available(second))
        with self.at(104 + ACK_FLOOR):
            self.assertEqual(grants.available(second), 100 + GRANT_SECONDS)
            self.assertEqual(grants.claim(second), 100 + GRANT_SECONDS)
            self.assertIsNone(grants.claim(second))
            # Twice at most. Whatever is asked for after the second transmission, nothing is offered.
            self.assertFalse(grants.far(second, -1, b""))
            grants.flood_handed(second, 42, self.WORDS, False)
            for offer in (lambda: grants.offer_flood_retry(second, timeout_ms=1000),
                          lambda: grants.offer_flood_retry(first, timeout_ms=1000),
                          lambda: grants.offer_flood_fallback(rid, timeout_ms=1000),
                          lambda: grants.offer_flood_fallback(rid, mirror=True),
                          lambda: grants.offer_flood_fallback(rid)):
                offer()
                self.assertEqual(set(grants.entries), {rid, first, second})
                for each in (rid, first, second):
                    self.assertTrue(grants.claimed(each))
                    self.assertIsNone(grants.available(each))
            self.assertFalse(grants.unsettled(rid))

    def test_the_second_flood_waits_for_the_first_ones_receipt_as_long_as_the_station_quoted(self):
        # The wait quoted with the first flood (flood_wait_ms), and ten seconds at least, as the
        # worker counts it (mesh_edge/live_help.py, ack_wait).
        for timeout_ms, seconds in ((1814, 10), (9458, 10), (10000, 10), (10001, 10.001), (21260, 21.26),
                                    (45000, 45)):
            with self.subTest(timeout_ms=timeout_ms):
                grants, rid, first, second = self.flooded_first(arrived=100, handed=104, timeout_ms=timeout_ms)
                self.assertEqual(grants.recovery.retry_ready, 104 + seconds)
                with self.at(104 + seconds - 0.01):
                    self.assertIsNone(grants.available(second))
                with self.at(104 + seconds):
                    self.assertEqual(grants.available(second), 100 + GRANT_SECONDS)

    def test_no_second_flood_is_offered_that_the_worker_would_no_longer_ask_for(self):
        # The worker gives a reply up 75 s after its message arrived (DEFER_SECONDS in
        # mesh_edge/governor.py, WAIT_SECONDS in mesh_edge/visitors.py).
        self.assertEqual(WORKER_HOLD, 75)
        self.assertLess(WORKER_HOLD, GRANT_SECONDS)
        # An LLM MULTI's opportunity is opened when its copies are in, six seconds after the
        # message arrived (bot_events.py). The worker's 75 s have been running since the arrival.
        for opened in (100, 106):
            for handed, timeout_ms, offered in ((165, 1000, True), (165.5, 1000, False), (130, 45000, True),
                                                (130.5, 45000, False), (100 + GRANT_SECONDS - 1, 1000, False)):
                with self.subTest(opened=opened, handed=handed, timeout_ms=timeout_ms):
                    grants, rid, first, second = self.flooded_first(arrived=100, opened=opened, handed=handed,
                                                                    timeout_ms=timeout_ms)
                    self.assertEqual(second in grants.entries, offered)
                    if offered:
                        # Exactly when the worker's hold ends is still in time.
                        self.assertEqual(grants.recovery.retry_ready, 100 + WORKER_HOLD)
                        continue
                    # The reply has one transmission, and its second id is never open. It has run
                    # its course when that transmission's receipt is no longer waited for
                    # (awaiting), and with its opportunity at the latest.
                    ends, expiry = handed + max(ACK_FLOOR, timeout_ms / 1000) + RETRY_PATIENCE, opened + GRANT_SECONDS
                    for moment, waited in ((handed, True), (min(ends, expiry - 0.01), True), (ends + 0.01, False),
                                           (expiry, False)):
                        with self.at(moment):
                            self.assertIsNone(grants.available(second))
                            self.assertEqual(grants.unsettled(rid), waited, moment)

    def test_only_a_first_flood_to_a_radio_six_or_more_relays_away_may_be_followed_by_one_more(self):
        # A flood reaches a near radio about as well as anything does, and one that follows a
        # missed directed receipt is the reply's second transmission. Only a far radio's reply
        # goes out as a flood first and is then worth the airtime of one more.
        for relays in (0, 1, 5, 6, 7, 12, 63):
            with self.subTest(relays=relays):
                grants, rid, first, second = self.flooded_first(relays=relays)
                self.assertEqual(grants.recovery.far, relays >= FAR_RELAYS)
                self.assertEqual(second in grants.entries, relays >= FAR_RELAYS)
                # The request's own id and the second flood's are never the flood that another follows.
                self.assertFalse(grants.far(rid, -1, b"") or grants.far(second, -1, b""))
        # A route that the radio's own PATH has taught since its message counts (distance).
        grants, rid = RequestGrants(), "ab" * 32
        with self.at(100):
            self.assertTrue(grants.offer(rid, self.through(2), saved=(2, b"KL")))
            grants.offer_flood_fallback(rid, mirror=True)
            self.assertEqual([grants.far(flood_fallback_id(rid), n, b"K" * n) for n in (2, 5, 6, 7)],
                             [False, False, True, True])
        # A radio the station holds no route to, whose message came as a directed packet: nothing
        # says that it is far away, and its flood is followed by no other.
        unknown, rid, first = self.no_route(arrived=100, asked=101)
        with self.at(100 + ROUTE_GRACE):
            self.assertIsNotNone(unknown.claim(first))
            self.assertFalse(unknown.far(first, -1, b""))
            unknown.flood_handed(first, 41, self.WORDS, False)
            unknown.offer_flood_retry(first, timeout_ms=1000)
            self.assertNotIn(flood_retry_id(rid), unknown.entries)

    def test_nothing_follows_a_flood_that_followed_a_directed_reply(self):
        # A near radio whose message came by flood, and a far one whose message came as a
        # directed packet along a saved route of seven relays: that reply goes out directed first too.
        for observation, saved in ((self.through(2), (-1, b"")),
                                   (dict(route="unknown", hops=None), (7, b"KLMNOPQ"))):
            with self.subTest(saved_route=saved[0]):
                grants, rid = RequestGrants(), "ab" * 32
                first, second = flood_fallback_id(rid), flood_retry_id(rid)
                with self.at(100):
                    self.assertTrue(grants.offer(rid, observation, saved=saved))
                with self.at(104):
                    self.assertIsNotNone(grants.claim(rid))               # the directed reply is quoted
                    grants.recovery.ack, grants.recovery.sent, grants.recovery.handed = 41, self.WORDS, 104
                    grants.offer_flood_fallback(rid, timeout_ms=1000)     # and handed over
                    self.assertEqual(grants.flood_ready(first), 104 + ACK_FLOOR)
                with self.at(104 + ACK_FLOOR):
                    self.assertIsNotNone(grants.claim(first))             # no receipt: the same words as one flood
                    # That flood is the reply's second transmission already, however far it goes.
                    far = grants.far(first, *saved)
                    self.assertFalse(far)
                    grants.flood_handed(first, 42, self.WORDS, far)
                    grants.offer_flood_retry(first, timeout_ms=1000)
                    self.assertNotIn(second, grants.entries)
                    self.assertFalse(grants.unsettled(rid))
                for moment in (104 + ACK_FLOOR, 104 + 2 * ACK_FLOOR, 100 + WORKER_HOLD):
                    with self.at(moment):
                        self.assertIsNone(grants.available(second))
                        self.assertIsNone(grants.claim(second))

    # ------------------------------------------------------------------ receipts and newer messages

    def test_the_first_floods_receipt_withdraws_the_second_flood_and_says_nothing_about_a_directed_route(self):
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104, tag=41)
        # An earlier directed reply to this radio that got no receipt (directed_first).
        grants.missed = (96, 7)
        with self.at(108):
            self.assertFalse(grants.acknowledge_recovery(40))              # a receipt for something else
            self.assertIn(second, grants.entries)
            self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until),
                             (41, 104 + ACK_FLOOR + RETRY_PATIENCE))
            self.assertTrue(grants.unsettled(rid))
            # False: it is not the receipt of a directed reply, so the caller clears no miss either.
            self.assertFalse(grants.acknowledge_recovery(41))
            self.assertNotIn(second, grants.entries)
            self.assertEqual(grants.missed, (96, 7))
            # The handset has its reply. Nothing is still to come, and nothing is waited for.
            self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until), (None, 0))
            self.assertFalse(grants.unsettled(rid))
            # Nothing more is owed for the message either (finished).
            self.assertTrue(grants.finished(rid))
            # The same receipt again, or another offer, brings nothing back.
            self.assertFalse(grants.acknowledge_recovery(41))
            grants.offer_flood_retry(first, timeout_ms=1000)
            self.assertNotIn(second, grants.entries)
        with self.at(104 + ACK_FLOOR):
            self.assertIsNone(grants.available(second))
            self.assertIsNone(grants.claim(second))
        # A receipt that comes late, with the second flood already quoted, takes that quote's opportunity away.
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104, tag=41)
        with self.at(104 + ACK_FLOOR):
            self.assertIsNotNone(grants.claim(second))
            self.assertTrue(grants.claimed(second))
            self.assertFalse(grants.acknowledge_recovery(41))
            self.assertFalse(grants.claimed(second))
            self.assertFalse(grants.release(second))
        # One that comes later still, with the second flood admitted to the radio. What went out
        # is out, and its own receipt is the one waited for now (awaiting). The first flood's
        # receipt ends nothing and opens nothing again, nor does any other, and the second
        # flood's ends the wait.
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104, tag=41)
        with self.at(104 + ACK_FLOOR):
            self.assertIsNotNone(grants.claim(second))
            grants.flood_handed(second, 42, self.WORDS, False)
            grants.awaiting(second, 42, 1000, 0)
        with self.at(104 + ACK_FLOOR + 2):
            for other in (41, 40):
                self.assertFalse(grants.acknowledge_recovery(other))
                self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until),
                                 (42, 104 + 2 * ACK_FLOOR + RETRY_PATIENCE))
                self.assertTrue(grants.unsettled(rid))
                self.assertEqual([grants.available(each) for each in (rid, first, second)], [None] * 3)
            self.assertFalse(grants.acknowledge_recovery(42))
            self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until), (None, 0))
            self.assertFalse(grants.unsettled(rid))

    def test_a_late_receipt_for_a_directed_reply_still_withdraws_whatever_could_follow_it(self):
        grants, rid = RequestGrants(), "ab" * 32
        first, second = flood_fallback_id(rid), flood_retry_id(rid)
        grants.missed = (90, 7)
        with self.at(100):
            self.assertTrue(grants.offer(rid, self.through(2), saved=(-1, b"")))
        with self.at(104):
            self.assertIsNotNone(grants.claim(rid))
            grants.recovery.ack, grants.recovery.sent, grants.recovery.handed = 41, self.WORDS, 104
            grants.offer_flood_fallback(rid, timeout_ms=1000)
        with self.at(104 + ACK_FLOOR + 3):
            # Later than the wait: the flood could be asked for now.
            self.assertIsNotNone(grants.available(first))
            self.assertTrue(grants.acknowledge_recovery(41))
            # The directed route works: the whole recovery goes, and so does the older miss.
            self.assertEqual((grants.recovery, grants.missed), (None, None))
            for each in (first, second):
                self.assertNotIn(each, grants.entries)
                self.assertIsNone(grants.available(each))
                self.assertFalse(grants.is_flood_fallback(each))

    def test_a_newer_message_withdraws_both_floods(self):
        for quoted in (False, True):
            with self.subTest(second_flood_quoted=quoted):
                grants, rid, first, second = self.flooded_first(arrived=100, handed=104)
                newer = "cd" * 32
                with self.at(104 + ACK_FLOOR):
                    if quoted:
                        self.assertIsNotNone(grants.claim(second))
                    self.assertTrue(grants.offer(newer, self.through(7), saved=(-1, b"")))
                    for each in (first, second):
                        self.assertNotIn(each, grants.entries)
                        self.assertFalse(grants.is_flood_fallback(each))
                        self.assertFalse(grants.claimed(each))
                        self.assertIsNone(grants.available(each))
                    self.assertFalse(grants.unsettled(rid))
                    # No directed reply went out, so none is counted as missed.
                    self.assertIsNone(grants.missed)
                    # The newer message has floods of its own.
                    self.assertEqual((grants.recovery.source, grants.recovery.fallback, grants.recovery.retry),
                                     (newer, flood_fallback_id(newer), flood_retry_id(newer)))

    def test_a_far_reply_that_a_newer_message_has_overtaken_is_still_finished_by_its_first_floods_receipt(self):
        # A newer message withdraws the floods of the reply before it, and the receipt of that
        # reply's first flood to a far radio can still be on its way. When it comes, its message
        # is finished as it would have been with no newer one, and the handset's later attempts
        # of it are the same request. (Forgotten with the floods, that receipt finished nothing:
        # the older message's next attempt was answered again by flood, and opening it withdrew
        # the newer reply's second flood.)
        messages, ident = Messages(), "0f" * 32
        newer, newest = "cd" * 32, "ef" * 32
        late = 100 + MESSAGE_SECONDS + 5
        # Three messages twelve seconds apart, each answered by flood four seconds after it came,
        # and no receipt so far. Two of the replies are overtaken, and the third has its second
        # flood on offer.
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104, tag=41)
        messages.remember(ident, rid, 100)
        self.flooded_first(grants=grants, rid=newer, arrived=112, handed=116, tag=43)
        self.flooded_first(grants=grants, rid=newest, arrived=124, handed=128, tag=45)
        with self.at(late):
            newest_reply = dict(vars(grants.recovery)), dict(grants.entries)
            # Without its receipt, whatever other receipt comes, the first message's attempt at
            # 35 s is a request of its own, as before.
            self.assertFalse(grants.acknowledge_recovery(40))
            self.assertFalse(grants.finished(rid) or grants.finished(newer))
            self.assertIsNone(messages.repeat_of(ident, late, grants))
            # Each overtaken flood's own receipt finishes its message. The later flood's comes first here.
            for tag, older in ((43, newer), (41, rid)):
                self.assertFalse(grants.acknowledge_recovery(tag))         # it is no directed reply's receipt
                self.assertTrue(grants.finished(older))
            # That attempt is the same request now. Neither the receipts nor the attempt, which
            # came by flood, moved or withdrew anything of the newest reply.
            self.assertEqual(messages.repeat_of(ident, late, grants), rid)
            grants.repeated(rid, "e1" * 32, self.through(7))
            self.assertEqual((vars(grants.recovery), grants.entries), newest_reply)
            self.assertIn(flood_retry_id(newest), grants.entries)
            self.assertFalse(grants.finished(newest))
        # Finished until its own opportunity ends, as a reply is that had its receipt in time.
        for moment, during in ((146, True), (100 + GRANT_SECONDS - 0.01, True), (100 + GRANT_SECONDS, False)):
            with self.subTest(attempt=moment), self.at(moment):
                self.assertEqual(grants.finished(rid), during)
                self.assertEqual(messages.repeat_of(ident, moment, grants), rid if during else None)
        # A fourth message overtakes the third reply, and its first flood is remembered in its
        # turn. Nothing is remembered for longer than its message's opportunity lasts: the next
        # message after that drops it.
        with self.at(100 + GRANT_SECONDS):
            self.assertTrue(grants.offer("12" * 32))
            self.assertEqual(grants.late, {45: newest})
        with self.at(124 + GRANT_SECONDS):
            self.assertTrue(grants.offer("34" * 32))
            self.assertEqual(grants.late, {})
        # Only such a flood is remembered. Nothing is kept of a flood to a nearer radio, of one
        # that followed a directed reply along seven relays, or of a far radio's flood that has
        # its receipt already: a receipt that comes after the newer message changes nothing.
        near = self.flooded_first(relays=5)[0]
        had = self.flooded_first()[0]
        with self.at(110):
            self.assertFalse(had.acknowledge_recovery(41))
        after = RequestGrants()
        with self.at(100):
            self.assertTrue(after.offer(rid, dict(route="unknown", hops=None), saved=(7, b"KLMNOPQ")))
        with self.at(104):
            self.assertIsNotNone(after.claim(rid))                        # the directed reply is quoted
            after.recovery.ack, after.recovery.sent, after.recovery.handed = 40, self.WORDS, 104
            after.offer_flood_fallback(rid, timeout_ms=1000)              # and handed over
        with self.at(104 + ACK_FLOOR):
            self.assertIsNotNone(after.claim(first))                      # no receipt: the same words as one flood
            after.flood_handed(first, 41, self.WORDS, after.far(first, 7, b"KLMNOPQ"))
        for flood, grants, finished in (("to a nearer radio", near, False), ("after a directed reply", after, False),
                                        ("with its receipt", had, True)):
            with self.subTest(overtaken_flood=flood):
                self.flooded_first(grants=grants, rid=newer, arrived=120, handed=124, tag=43)
                self.assertEqual(grants.late, {})
                with self.at(late):
                    self.assertFalse(grants.acknowledge_recovery(41))
                    self.assertEqual(grants.finished(rid), finished)

    def test_an_unsent_second_flood_can_be_asked_for_again_and_never_reopens_the_request(self):
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104)
        with self.at(104 + ACK_FLOOR):
            deadline = grants.claim(second)
            self.assertEqual(deadline, 100 + GRANT_SECONDS)
            self.assertTrue(grants.release(second))            # its quote expired, or the radio turned it away
            self.assertEqual(grants.available(second), deadline)
            # The request has had its first transmission. It gets no other one.
            for each in (rid, first):
                self.assertTrue(grants.claimed(each))
                self.assertIsNone(grants.available(each))
            self.assertEqual(grants.claim(second), deadline)
        # A flood that was to be the first transmission and never reached the radio is another
        # matter: the request is open again, for that flood or for a directed reply.
        fresh, other = RequestGrants(), "cd" * 32
        with self.at(100):
            self.assertTrue(fresh.offer(other, self.through(7), saved=(-1, b"")))
            fresh.offer_flood_fallback(other, mirror=True)
            self.assertIsNotNone(fresh.claim(flood_fallback_id(other)))
            self.assertIsNone(fresh.available(other))
            self.assertTrue(fresh.release(flood_fallback_id(other)))
            self.assertIsNotNone(fresh.available(other))

    # ------------------------------------------------------------------ the receipt wait of a second transmission

    def test_a_first_transmission_waits_for_its_receipt_by_distance_whenever_it_goes_out(self):
        # A long reply, 508 ms on the air, to a radio seven relays away by the way its message
        # came, or ten by its saved route.
        airtime = 508
        base = calc_flood_timeout_ms(airtime)
        self.assertEqual((base, flood_wait_ms(base, airtime, 7), flood_wait_ms(base, airtime, 10)),
                         (8628, 28836, 40980))
        # From the message's arrival to the last second of its opportunity: no moment shortens the wait.
        moments = (100, 104, 141, 142, 100 + HOLD_SECONDS, 100 + WORKER_HOLD, 100 + GRANT_SECONDS - 1)
        rid = "ab" * 32
        first = flood_fallback_id(rid)
        # The flood in place of the directed packet, on offer and handed over. Its wait is also
        # what the second flood is offered by (offer_flood_retry).
        offered = RequestGrants()
        with self.at(100):
            self.assertTrue(offered.offer(rid, self.through(7), saved=(-1, b"")))
            offered.offer_flood_fallback(rid, mirror=True)
        handed = self.flooded_first(arrived=100, handed=104)[0]
        # The flood for a missing route. Only a saved route could say how far away that radio is.
        unknown = self.no_route(arrived=100, asked=101)[0]
        for state, grants, waits in (("on offer", offered, (28836, 40980)), ("handed over", handed, (28836, 40980)),
                                     ("for a missing route", unknown, (base, 40980))):
            for moment in moments:
                with self.subTest(first_flood=state, asked_at=moment), self.at(moment):
                    self.assertEqual((grants.flood_wait(first, base, airtime, -1, b""),
                                      grants.flood_wait(first, base, airtime, 10, b"K" * 10)), waits)
        # The route check's reply is a flood that follows nothing, and nothing follows it.
        checks, check = RequestGrants(), "cd" * 32
        with self.at(100):
            self.assertTrue(checks.offer(check, self.through(10), repath=True))
        for moment in moments:
            with self.subTest(route_check_asked_at=moment), self.at(moment):
                self.assertEqual(checks.flood_wait(check, base, airtime, -1, b""), 40980)
                # A request the table does not hold has only the saved route to go by.
                self.assertEqual(checks.flood_wait("ef" * 32, base, airtime, 7, b"K" * 7), 28836)

    def test_a_second_transmission_waits_by_distance_only_until_seventy_seconds_after_the_message_arrived(self):
        # Nothing follows a reply's second transmission, so its receipt wait decides only what is
        # recorded. Until it ends the worker sends nothing else, and it drops a visitor's reply
        # that has waited 75 s (WORKER_HOLD). Two waits of up to 45 s for one far reply held
        # everything else back for longer than that.
        self.assertEqual(HOLD_SECONDS, 70)
        self.assertLess(HOLD_SECONDS, WORKER_HOLD)
        airtime = 508
        base = calc_flood_timeout_ms(airtime)
        self.assertEqual((base, flood_wait_ms(base, airtime, 7)), (8628, 28836))
        # (asked at, the wait in ms) for a message that arrived at 100 from seven relays away: by
        # distance while that ends inside the seventy seconds, then what is left of them, and
        # the firmware's own time from where less than that is left.
        waits = ((114, 28836), (141, 28836), (142, 28000), (150, 20000), (150.25, 19750), (161, 9000), (162, 8628),
                 (100 + HOLD_SECONDS, 8628), (100 + WORKER_HOLD, 8628), (100 + GRANT_SECONDS - 1, 8628))
        # The second flood of a reply that was flooded first.
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104)
        # The same for an LLM MULTI, whose opportunity is opened when its copies are in, six
        # seconds after it arrived (bot_events.py). The worker and the visitors count their time
        # from the arrival, and so do the seventy seconds: not from the opening, 76 s after it.
        multi = self.flooded_first(arrived=100, opened=106, handed=110)[0]
        # The one flood after a directed reply, to a radio whose saved route is seven relays long.
        after, source = RequestGrants(), "cd" * 32
        with self.at(100):
            self.assertTrue(after.offer(source, dict(route="unknown", hops=None), saved=(7, b"KLMNOPQ")))
        with self.at(101):
            self.assertIsNotNone(after.claim(source))
            after.recovery.ack, after.recovery.sent, after.recovery.handed = 41, self.WORDS, 101
            after.offer_flood_fallback(source, timeout_ms=1000)
        for moment, wait in waits:
            with self.subTest(asked_at=moment), self.at(moment):
                self.assertEqual(grants.flood_wait(second, base, airtime, -1, b""), wait)
                self.assertEqual(multi.flood_wait(second, base, airtime, -1, b""), wait)
                self.assertEqual(after.flood_wait(flood_fallback_id(source), base, airtime, 7, b"KLMNOPQ"), wait)
                # Whole milliseconds, as every wait the station quotes.
                self.assertIs(type(grants.flood_wait(second, base, airtime, -1, b"")), int)
        # A short reply, 82 ms on the air: the firmware would wait 1.8 s for it. A wait that is
        # cut short goes down to that and no further.
        short = 82.176
        firmware = calc_flood_timeout_ms(short)
        self.assertEqual((firmware, flood_wait_ms(firmware, short, 7)), (1814, 10951))
        for moment, wait in ((150, 10951), (159, 10951), (160, 10000), (168, 2000), (169, 1814), (175, 1814)):
            with self.subTest(short_reply_asked_at=moment), self.at(moment):
                self.assertEqual(grants.flood_wait(second, firmware, short, -1, b""), wait)

    # ------------------------------------------------------------------ the handset's own later attempts

    def test_both_floods_of_a_far_reply_are_waited_for_as_long_as_the_worker_waits_and_three_seconds_more(self):
        # directed_reply.py tells the table of each flood of a reply that the radio has admitted
        # (awaiting): its receipt tag, the wait that its quote gave the worker, and its time on
        # the air. The table keeps that wait for a reply flooded first to a far radio. The worker
        # counts it from its own handoff, when the packet has left, ten seconds at least and 120
        # at most (ack_wait in mesh_edge/live_help.py). When it ends the worker settles the reply
        # and gives the visitors their turn (RETRY_PATIENCE).
        self.assertEqual((ACK_FLOOR, ACK_CEILING, RETRY_PATIENCE), (10, 120, 3))
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104)
        with self.at(104 + ACK_FLOOR):
            # The second flood is taken, so nothing is still to come: what follows is the wait alone.
            self.assertIsNotNone(grants.claim(second))
        # (the quoted wait in ms, the ms on the air, the seconds from the admission until all that is over)
        waits = ((1814, 82.176, 0.082176 + 10 + 3), (10000, 0, 10 + 3), (10001, 0, 10.001 + 3),
                 (28836, 508, 0.508 + 28.836 + 3), (120000, 222, 0.222 + 120 + 3), (500000, 222, 0.222 + 120 + 3))
        # The flood in place of the directed packet, and the second flood.
        for tag, request_id in enumerate((first, second), 51):
            for wait_ms, airtime_ms, seconds in waits:
                with self.subTest(flood=tag - 50, wait_ms=wait_ms, airtime_ms=airtime_ms):
                    with self.at(120):
                        grants.awaiting(request_id, tag, wait_ms, airtime_ms)
                    self.assertEqual(grants.recovery.awaited, tag)
                    self.assertAlmostEqual(grants.recovery.awaited_until, 120 + seconds)
                    # Until then a later attempt of the message is the same request, and not
                    # after that, nor once the opportunity has ended (unsettled).
                    ends = min(120 + seconds, 100 + GRANT_SECONDS)
                    for moment, waited in ((ends - 0.01, True), (ends + 0.01, False)):
                        with self.at(moment):
                            self.assertEqual(grants.unsettled(rid), waited, moment)
        with self.at(110):
            waited = (grants.recovery.awaited, grants.recovery.awaited_until)
            # Nothing else is waited for here: nothing under the request's own id, which a directed
            # reply goes out under, not a page that follows the reply, nothing of another request,
            self.assertEqual(grants.offer_follow_ups(rid), 4)
            for other in (rid, follow_up_id(rid, 1), "ee" * 32, flood_fallback_id("ee" * 32),
                          flood_retry_id("ee" * 32)):
                grants.awaiting(other, 99, 45000, 508)
                self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until), waited)
            # and nothing of this reply once a newer message has come, which starts with no wait.
            self.assertTrue(grants.offer("cd" * 32, self.through(7), saved=(-1, b"")))
            for older in (rid, first, second):
                grants.awaiting(older, 99, 45000, 508)
                self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until), (None, 0))
            # A route check's reply is a flood with nothing to follow it: its table keeps no wait.
            checks, check = RequestGrants(), "ef" * 32
            self.assertTrue(checks.offer(check, self.through(2), repath=True))
            self.assertIsNotNone(checks.claim(check))
            checks.awaiting(check, 99, 45000, 508)
            self.assertIsNone(checks.recovery)
            self.assertFalse(checks.unsettled(check))

    def test_a_later_attempt_is_the_same_request_while_the_second_flood_is_to_come_or_waits_for_its_receipt(self):
        messages, ident = Messages(), "0f" * 32
        late = 100 + MESSAGE_SECONDS + 5
        # A far radio: the first flood's receipt is awaited for half a minute, and the second
        # flood may be asked for from a second before this attempt arrives.
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104, timeout_ms=30000)
        messages.remember(ident, rid, 100)
        self.assertEqual(grants.recovery.retry_ready, late - 1)
        with self.at(late):
            self.assertTrue(grants.unsettled(rid))
            self.assertEqual(messages.repeat_of(ident, late, grants), rid)
            # The worker takes the second flood, and the radio admits it (directed_reply.py).
            self.assertIsNotNone(grants.claim(second))
            grants.flood_handed(second, 42, self.WORDS, False)
            grants.awaiting(second, 42, 30000, 0)
        # The attempt that the handset sends eleven seconds later, its last, left its radio
        # before that flood's receipt could be back and says nothing about what was sent: it is
        # the same request while the receipt is waited for.
        over = late + 30 + RETRY_PATIENCE
        for moment, same in ((late + 11, True), (over, True), (over + 0.01, False)):
            with self.subTest(second_flood_admitted=late, attempt=moment), self.at(moment):
                self.assertEqual(grants.unsettled(rid), same)
                self.assertEqual(messages.repeat_of(ident, moment, grants), rid if same else None)
        # A second flood that could be asked for twenty seconds before the attempt, and was not:
        # the worker is not going to send it (RETRY_PATIENCE). It is no longer "still to come",
        # and the attempt is answered, though the flood could be asked for even now.
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104)
        messages.remember(ident, rid, 100)
        self.assertEqual(grants.recovery.retry_ready, 104 + ACK_FLOOR)
        with self.at(late):
            self.assertIsNotNone(grants.available(second))
            self.assertFalse(grants.unsettled(rid) or grants.finished(rid))
            self.assertIsNone(messages.repeat_of(ident, late, grants))

    def test_a_far_reply_that_has_its_receipt_or_has_gone_out_twice_is_finished_until_its_opportunity_ends(self):
        # A handset that hears no ACK for its message sends it again, about 23, 35 and 46 s after
        # the first time (RETRY_SPAN), whether or not the reply has arrived: no reply supplies
        # that ACK. Answered as requests of their own, those attempts cost a far reply two more
        # floods each, and six floods in ten minutes went on a single message.
        messages, ident = Messages(), "0f" * 32
        ends = 100 + GRANT_SECONDS
        # Later than MESSAGE_SECONDS after the message, when only the table can make an attempt a repeat.
        moments = ((100 + MESSAGE_SECONDS + 5, True), (146, True), (ends - 0.01, True), (ends, False))

        def later_attempts(grants, rid, finished=True):
            messages.remember(ident, rid, 100)
            for moment, during in moments:
                with self.subTest(attempt=moment), self.at(moment):
                    self.assertEqual(grants.finished(rid), finished and during)
                    self.assertEqual(messages.repeat_of(ident, moment, grants), rid if finished and during else None)

        # The first flood's receipt came: the handset has its reply.
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104)
        self.assertFalse(grants.finished(rid))
        with self.at(110):
            self.assertFalse(grants.acknowledge_recovery(41))
            self.assertFalse(grants.unsettled(rid))
        later_attempts(grants, rid)
        # It came late, when the second flood's time was over and nobody had asked for it.
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104)
        with self.at(100 + MESSAGE_SECONDS + 4):
            self.assertFalse(grants.unsettled(rid) or grants.finished(rid))
            self.assertFalse(grants.acknowledge_recovery(41))
        later_attempts(grants, rid)
        # No receipt, and the second flood's handoff was confirmed (directed_reply.py): the reply
        # has gone out twice, and nothing follows a second transmission.
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104)
        with self.at(104 + ACK_FLOOR):
            self.assertIsNotNone(grants.claim(second))
            grants.flood_handed(second, 42, self.WORDS, False)
            grants.awaiting(second, 42, 1000, 0)
            self.assertFalse(grants.finished(rid))
            # Only under the second flood's own id.
            grants.flooded_twice(rid)
            grants.flooded_twice(first)
            self.assertFalse(grants.finished(rid))
            grants.flooded_twice(second)
        later_attempts(grants, rid)
        # A newer message starts with nothing finished, whatever became of the one before it.
        with self.at(150):
            self.assertTrue(grants.offer("cd" * 32, self.through(7), saved=(-1, b"")))
            self.assertFalse(grants.finished("cd" * 32))
        # A reply to a nearer radio is one flood, and its receipt finishes nothing: whoever still
        # sends the message is answered again, as before.
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104, relays=5)
        with self.at(110):
            self.assertFalse(grants.acknowledge_recovery(41))
        later_attempts(grants, rid, finished=False)

    def test_a_transmission_whose_handoff_was_not_confirmed_is_waited_for_by_nobody(self):
        # The radio admitted the packet and the handoff then failed or was not confirmed. The
        # worker is told so, records the reply as not sent and repeats nothing. Had the table
        # gone on waiting for the receipt, the handset's later attempts would have been taken for
        # repeats with nothing on the air.
        messages, ident = Messages(), "0f" * 32
        late = 100 + MESSAGE_SECONDS + 5
        grants, rid = RequestGrants(), "ab" * 32
        first, second = flood_fallback_id(rid), flood_retry_id(rid)
        with self.at(100):
            self.assertTrue(grants.offer(rid, self.through(12), saved=(-1, b"")))
        messages.remember(ident, rid, 100)
        with self.at(104):
            grants.offer_flood_fallback(rid, mirror=True)
            self.assertIsNotNone(grants.claim(first))
            grants.flood_handed(first, 41, self.WORDS, grants.far(first, -1, b""))
            grants.awaiting(first, 41, 45000, 508)
            self.assertTrue(grants.unsettled(rid))
            # Another transmission's tag ends nothing.
            grants.not_awaited(40)
            self.assertEqual(grants.recovery.awaited, 41)
            grants.not_awaited(41)
            self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until), (None, 0))
            # No second flood was offered either: that takes a confirmed handoff (directed_reply.py).
            self.assertNotIn(second, grants.entries)
            self.assertFalse(grants.unsettled(rid) or grants.finished(rid))
        with self.at(late):
            self.assertIsNone(messages.repeat_of(ident, late, grants))
            # A receipt that comes after all is taken as any late one: the reply did arrive.
            self.assertFalse(grants.acknowledge_recovery(41))
            self.assertEqual(messages.repeat_of(ident, late, grants), rid)
        # The same for a second flood: admitted and not confirmed, it has not gone out twice.
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104)
        messages.remember(ident, rid, 100)
        with self.at(104 + ACK_FLOOR):
            self.assertIsNotNone(grants.claim(second))
            grants.flood_handed(second, 42, self.WORDS, False)
            grants.awaiting(second, 42, 30000, 0)
            grants.not_awaited(42)
            self.assertFalse(grants.unsettled(rid) or grants.finished(rid))
        with self.at(late):
            self.assertIsNone(messages.repeat_of(ident, late, grants))

    def test_a_flooded_attempt_holds_the_second_flood_back_as_it_holds_the_first(self):
        grants, rid, first, second = self.flooded_first(arrived=100, handed=104)      # the second flood is due at 114
        with self.at(108):
            # A directed attempt changes nothing.
            grants.repeated(rid, "e1" * 32, dict(route="unknown", hops=0))
            self.assertEqual((grants.recovery.retry_ready, grants.recovery.hold), (104 + ACK_FLOOR, None))
        with self.at(112):
            # A flooded one is being repeated by the repeaters now.
            grants.repeated(rid, "e2" * 32, self.through(7))
            self.assertEqual((grants.recovery.retry_ready, grants.recovery.hold), (112 + SETTLE_MIN, 112))
            self.assertEqual(grants.recovery.ready, 104)                    # the first flood's time is its own
        with self.at(115.5):
            grants.heard_exchange()
            self.assertEqual(grants.recovery.retry_ready, 115.5 + SETTLE_QUIET)
        with self.at(121.9):
            # Never longer than SETTLE_MAX after that attempt.
            grants.heard_exchange()
            self.assertEqual(grants.recovery.retry_ready, 112 + SETTLE_MAX)
            self.assertIsNone(grants.available(second))
        with self.at(112 + SETTLE_MAX):
            self.assertIsNotNone(grants.available(second))

    def test_a_second_flood_the_worker_does_not_ask_for_is_still_to_come_for_three_seconds_and_no_longer(self):
        # The worker does not always ask for the second flood: the spacing between its replies,
        # its own count of floods or a stop can keep it from sending one, and nothing tells the
        # station. Three seconds after the flood could first be asked for, the station expects
        # it no longer, so that an attempt the handset sends after that is answered.
        self.assertEqual(RETRY_PATIENCE, 3)
        messages, ident = Messages(), "0f" * 32
        # The first flood went out 24 s after the message, held back by the spacing or a busy radio.
        grants, rid, first, second = self.flooded_first(arrived=100, handed=124)
        messages.remember(ident, rid, 100)
        due = 124 + ACK_FLOOR
        self.assertEqual((grants.recovery.retry_ready, grants.recovery.retry_until), (due, due + RETRY_PATIENCE))
        # Each of these moments is later than MESSAGE_SECONDS after the message: an attempt that
        # arrives then is the same request only for the flood that is still to come.
        for moment, to_come in ((due - 3, True), (due, True), (due + RETRY_PATIENCE, True),
                                (due + RETRY_PATIENCE + 0.01, False), (160, False),
                                (100 + GRANT_SECONDS - 0.01, False)):
            with self.subTest(moment=moment), self.at(moment):
                self.assertGreaterEqual(moment, 100 + MESSAGE_SECONDS)
                self.assertEqual(grants.unsettled(rid), to_come)
                self.assertEqual(messages.repeat_of(ident, moment, grants), rid if to_come else None)
        # A worker that does ask and is put off, by a busy transmitter for one, asks again every
        # second or so. Each time the flood is still to come for three seconds more
        # (retry_asked), so the handset's next attempt does not take the reply's place.
        asking, rid, first, second = self.flooded_first(arrived=100, handed=124)
        for moment in (due, due + 2, due + 4.5):
            with self.at(moment):
                asking.retry_asked(rid)                                   # only under the second flood's own id
                asking.retry_asked(first)
                self.assertEqual(asking.recovery.retry_until, max(due, moment - 2.5) + RETRY_PATIENCE)
                asking.retry_asked(second)
                self.assertEqual(asking.recovery.retry_until, moment + RETRY_PATIENCE)
        with self.at(due + 1):
            asking.retry_asked(second)                                    # never shorter than it was
        self.assertEqual(asking.recovery.retry_until, due + 4.5 + RETRY_PATIENCE)
        for moment, to_come in ((due + 7.5, True), (due + 7.51, False)):
            with self.at(moment):
                self.assertEqual(asking.unsettled(rid), to_come)
        # The opportunity itself stays where it is: a worker that asks late is served until the grant ends.
        with self.at(160):
            self.assertEqual(grants.available(second), 100 + GRANT_SECONDS)
        with self.at(100 + GRANT_SECONDS):
            self.assertIsNone(grants.available(second))
        with self.at(100 + GRANT_SECONDS - 0.01):
            self.assertEqual(grants.claim(second), 100 + GRANT_SECONDS)
            self.assertTrue(grants.claimed(second))
            self.assertFalse(grants.unsettled(rid))
        # The three seconds count from when the second flood could first be asked for: the end
        # of the first flood's wait as the worker counts it, from the confirmed handoff. The
        # table's own wait for that flood's receipt counts from the moment the radio admitted it
        # (awaiting). A transmitter that took two seconds over the packet: the receipt is waited
        # for until 137, and the second flood is still to come until 139.
        grants, rid, first, second = self.flooded_first(arrived=100, handed=124, confirmed=126)
        self.assertEqual((grants.recovery.awaited_until, grants.recovery.retry_until), (137, 139))
        for moment, to_come in ((138, True), (139, True), (139.01, False)):
            with self.subTest(slow_handoff=moment), self.at(moment):
                self.assertEqual(grants.unsettled(rid), to_come)

    def test_a_later_attempt_and_its_copies_move_the_second_floods_time_and_never_how_long_it_is_expected(self):
        # A companion's attempts come about 23, 35 and 46 s after the first (RETRY_SPAN). The reply
        # was flooded 28 s after the message, and the worker never asks for the second flood.
        # Counted from the flood's own time, the station's patience would not run out for a radio
        # that keeps trying: a flooded attempt moves that time, and the station hears the first
        # copy of the next attempt before it asks whether that attempt is a repeat (on_raw in
        # pilot_events.py). The radio's last attempts would all be taken for repeats.
        messages, ident = Messages(), "0f" * 32
        grants, rid, first, second = self.flooded_first(arrived=100, handed=128)
        messages.remember(ident, rid, 100)
        self.assertEqual((grants.recovery.retry_ready, grants.recovery.retry_until), (138, 138 + RETRY_PATIENCE))
        with self.at(135):
            # The attempt at 35 s, by flood. The second flood is still to come: the same request.
            grants.heard_exchange()
            self.assertEqual(messages.repeat_of(ident, 135, grants), rid)
            grants.repeated(rid, "e1" * 32, self.through(7))
            # The flood waits for that attempt's repeaters. How long it is expected stays as it was.
            self.assertEqual((grants.recovery.hold, grants.recovery.retry_ready), (135, 135 + SETTLE_MIN))
            self.assertEqual(grants.recovery.retry_until, 138 + RETRY_PATIENCE)
        with self.at(138.5):
            grants.heard_exchange()                                      # a repeater's copy of that attempt
            self.assertEqual((grants.recovery.retry_ready, grants.recovery.retry_until),
                             (138.5 + SETTLE_QUIET, 138 + RETRY_PATIENCE))
            self.assertTrue(grants.unsettled(rid))
        with self.at(146):
            # The attempt at 46 s. Its first copy is heard before anything is asked, and moves the
            # flood's time once more, to a second before now.
            grants.heard_exchange()
            self.assertEqual((grants.recovery.retry_ready, grants.recovery.retry_until),
                             (135 + SETTLE_MAX, 138 + RETRY_PATIENCE))
            self.assertLess(146, grants.recovery.retry_ready + RETRY_PATIENCE)
            # The worker was expected to ask until 141 and did not. This attempt is a request of its own.
            self.assertFalse(grants.unsettled(rid))
            self.assertIsNone(messages.repeat_of(ident, 146, grants))
            # The flood has not gone anywhere, should the worker ask for it yet.
            self.assertEqual(grants.available(second), 100 + GRANT_SECONDS)

    def test_a_directed_reply_or_one_to_a_nearer_radio_is_unsettled_until_its_flood_is_taken_and_no_longer(self):
        # RETRY_PATIENCE is for the second flood alone. The flood after a directed reply is asked
        # for when the receipt wait is over, or when the worker's spacing lets it: until it has
        # been, or the opportunity has ended, the handset's later attempts are the same request.
        # Taken, it is no longer to come, and whoever still sends the message is answered again,
        # as before: only the floods of a reply flooded first to a far radio are waited for
        # (awaiting). (With every transmission waited for, a nearer handset that was still
        # trying 35 s after its message was answered later, or on a slow radio not at all.)
        messages, ident = Messages(), "0f" * 32
        grants, rid = RequestGrants(), "ab" * 32
        first = flood_fallback_id(rid)
        with self.at(100):
            # A message that came as a directed packet, from a radio seven relays away by its
            # saved route: far as that is, its reply goes out as a directed packet first.
            self.assertTrue(grants.offer(rid, dict(route="unknown", hops=None), saved=(7, b"KLMNOPQ")))
        messages.remember(ident, rid, 100)
        with self.at(104):
            self.assertIsNotNone(grants.claim(rid))                       # the directed reply is quoted
            grants.recovery.ack, grants.recovery.sent, grants.recovery.handed = 41, self.WORDS, 104   # and handed over
            grants.offer_flood_fallback(rid, timeout_ms=1000)
            # Its own receipt decides when the flood may be asked for, and no more than that:
            # the table keeps no wait for a directed reply, whatever it is told (awaiting).
            grants.awaiting(rid, 41, 1000, 0)
            self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until), (None, 0))
        due = grants.flood_ready(first)
        self.assertEqual(due, 104 + ACK_FLOOR)
        for moment in (due, due + RETRY_PATIENCE + 0.01, 100 + MESSAGE_SECONDS, 100 + WORKER_HOLD,
                       100 + GRANT_SECONDS - 0.01):
            with self.subTest(moment=moment), self.at(moment):
                self.assertTrue(grants.unsettled(rid))
                if moment >= 100 + MESSAGE_SECONDS:
                    self.assertEqual(messages.repeat_of(ident, moment, grants), rid)
        with self.at(100 + GRANT_SECONDS):
            self.assertFalse(grants.unsettled(rid))
        sent = 100 + WORKER_HOLD
        with self.at(sent):
            self.assertIsNotNone(grants.claim(first))
            # Taken, the flood is no longer to come.
            self.assertFalse(grants.unsettled(rid))
            # The radio admits it, and both transmissions are out. However long the worker waits
            # for this flood's receipt, the table waits for none: an attempt of the message that
            # arrives from now on is a request of its own.
            grants.flood_handed(first, 42, self.WORDS, grants.far(first, 7, b"KLMNOPQ"))
            grants.awaiting(first, 42, 45000, 508)
            self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until), (None, 0))
        for moment in (sent, 100 + GRANT_SECONDS - 0.01):
            with self.subTest(flood_sent=sent, attempt=moment), self.at(moment):
                self.assertFalse(grants.unsettled(rid))
                self.assertIsNone(messages.repeat_of(ident, moment, grants))
        # The same for a reply flooded in place of the directed packet to a nearer radio, five
        # relays away: it is that one flood. Its quote told the worker to wait 45 s for the
        # receipt, and the handset's attempt at 35 s is a request of its own all the same.
        near = self.flooded_first(arrived=100, handed=104, timeout_ms=45000, relays=5)[0]
        messages.remember(ident, rid, 100)
        self.assertEqual((near.recovery.awaited, near.recovery.awaited_until), (None, 0))
        late = 100 + MESSAGE_SECONDS + 5
        for moment in (104, late):
            with self.subTest(near_flood_sent=104, attempt=moment), self.at(moment):
                self.assertFalse(near.unsettled(rid))
        self.assertIsNone(messages.repeat_of(ident, late, near))


if __name__ == "__main__":
    unittest.main()
