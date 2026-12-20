import asyncio
import inspect
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from deploy.openhop import pilot_events
from mesh_edge import live_openhop as client
from mesh_edge.pilot import PilotSession


STATION = "cc" * 32
PEER = "ac" * 32
PACKET = "bd" * 32


class Bridge:
    # This installed virtual bridge receives traffic with its standalone flag false.
    is_running = False

    def __init__(self):
        self.callbacks = {}

    def get_public_key(self):
        return bytes.fromhex(STATION)

    def add_push_callback(self, kind, fn):
        self.callbacks[kind] = fn

    def remove_push_callback(self, kind, fn):
        if self.callbacks.get(kind) == fn:
            del self.callbacks[kind]


class PilotSourceTests(unittest.TestCase):
    def test_filters_before_queuing_and_only_confirms_scoped_tags(self):
        bridge = Bridge()
        stream = pilot_events.frames(bridge, STATION, PEER, asyncio.run, lambda: True)
        self.addCleanup(stream.close)
        self.assertIn(STATION, next(stream))
        self.assertEqual(set(bridge.callbacks), {"message_event", "send_confirmed"})
        source = dict(
            sender_key=bytes.fromhex(PEER),
            txt_type=0,
            sender_prefix=b"",
            text="help",
            packet_hash=PACKET,
        )
        for changes in [
            dict(sender_key=bytes.fromhex(PEER[:12] + "00" * 26)),
            dict(txt_type=2),
            dict(text="HELP please"),
            dict(sender_prefix=b"1234"),
            dict(packet_hash=None),
        ]:
            bridge.callbacks["message_event"](SimpleNamespace(**(source | changes)))
        pilot_events.track_quote(Bridge(), PEER, 1)
        pilot_events.track_quote(bridge, PEER[:-2] + "22", 2)
        bridge.callbacks["send_confirmed"](1)
        bridge.callbacks["send_confirmed"](2)
        current = pilot_events._sessions[(id(bridge), PEER)]
        self.assertTrue(current.queue.empty())
        bridge.callbacks["message_event"](SimpleNamespace(**source))
        self.assertEqual(json.loads(next(stream)[6:])["request_id"], PACKET)
        pilot_events.track_quote(bridge, PEER, 3)
        bridge.callbacks["send_confirmed"](3)
        bridge.callbacks["send_confirmed"](3)
        ack = json.loads(next(stream)[6:])
        self.assertAlmostEqual(ack.pop("received_at"), time.time(), delta=2)
        self.assertEqual(ack, {"type": "ack", "tag": 3})
        self.assertTrue(current.queue.empty())
        stream.close()
        self.assertEqual(bridge.callbacks, {})
        self.assertFalse(pilot_events._sessions)

    def test_replaced_registration_discards_already_queued_event(self):
        bridge = Bridge()
        registered = True
        stream = pilot_events.frames(bridge, STATION, PEER, asyncio.run, lambda: registered)
        next(stream)
        sub = pilot_events._sessions[(id(bridge), PEER)]
        sub.put({"type": "ack", "tag": 22})
        registered = False
        with self.assertRaises(StopIteration):
            next(stream)
        self.assertFalse(bridge.callbacks)
        with self.assertRaises(ValueError):
            next(pilot_events.frames(bridge, STATION, PEER, asyncio.run, lambda: False))

    def test_identity_change_and_stream_overflow(self):
        bridge = Bridge()
        with self.assertRaises(ValueError):
            next(pilot_events.frames(bridge, "aa" * 32, PEER, asyncio.run, lambda: True))
        stream = pilot_events.frames(bridge, STATION, PEER, asyncio.run, lambda: True)
        next(stream)
        sub = pilot_events._sessions[(id(bridge), PEER)]
        for _ in range(17):
            sub.put({"type": "ack", "tag": 1})
        with self.assertRaises(StopIteration):
            next(stream)
        self.assertFalse(bridge.callbacks)


class PilotClientTests(unittest.TestCase):
    def test_manual_advert_uses_only_scoped_endpoint_and_live_session(self):
        self.client._session = object()
        self.client._last_event = time.monotonic()
        quoted = {"sent": False, "zero_hop": True, "sender_public_key": STATION,
                  "quote_token": "ab" * 16, "estimated_ms": 300}
        sent = {"sent": True, "zero_hop": True, "sender_public_key": STATION}
        proof = {"statement": "synthetic transport fixture", "signature": "c" * 64}
        with patch.object(client, "_resources_ok", return_value=True), patch.object(
            self.client, "_post", side_effect=[quoted, sent, quoted | {"sender_public_key": PEER}]
        ) as post:
            quote = self.client.manual_discovery("quote")
            with self.assertRaises(ValueError):
                self.client.manual_discovery("send", quote)
            self.assertTrue(self.client.manual_discovery("send", quote, proof=proof)["sent"])
            self.assertEqual(post.call_args.args, ({"operation": "send", "quote_token": "ab" * 16, "proof": proof},
                                                   "/api/companion/manual_advert"))
            with self.assertRaises(ValueError):
                self.client.manual_discovery("quote")
            self.client._session = object()
            with self.assertRaises(ValueError):
                self.client.manual_discovery("send", quote, proof=proof)
            self.assertEqual(post.call_count, 3)

    def test_manual_advert_asks_for_a_flood_only_on_the_quote_and_checks_the_route_it_gets(self):
        self.client._session = object()
        self.client._last_event = time.monotonic()
        quoted = {"sent": False, "zero_hop": False, "sender_public_key": STATION,
                  "quote_token": "ab" * 16, "estimated_ms": 300}
        declined = {"sent": False, "zero_hop": False, "sender_public_key": STATION, "untransmitted": True}
        proof = {"statement": "synthetic transport fixture", "signature": "c" * 64}
        with patch.object(client, "_resources_ok", return_value=True), patch.object(
            self.client, "_post", side_effect=[quoted, declined, quoted | {"zero_hop": True}, quoted, quoted]
        ) as post:
            quote = self.client.manual_discovery("quote", flood=True)
            self.assertEqual(post.call_args.args, ({"operation": "quote", "flood": True},
                                                   "/api/companion/manual_advert"))
            # The station's word that nothing was sent reaches the governor unchanged.
            self.assertEqual(self.client.manual_discovery("send", quote, proof=proof, flood=True), declined)
            self.assertEqual(post.call_args.args, ({"operation": "send", "quote_token": "ab" * 16, "proof": proof},
                                                   "/api/companion/manual_advert"))
            # A zero-hop answer to a flood request, and a flood answer to a zero-hop one.
            for flood in (True, False):
                with self.assertRaises(ValueError):
                    self.client.manual_discovery("quote", flood=flood)
            self.assertEqual(post.call_args.args[0], {"operation": "quote"})
            with self.assertRaises(ValueError):
                self.client.manual_discovery("send", quote, proof=proof)
            self.assertEqual(post.call_count, 5)

    def test_only_a_send_waits_on_the_radio_write(self):
        waits = []
        class Connection:
            def __init__(self, host, port, timeout):
                waits.append(timeout)
            def request(self, *args, **kwargs):
                raise OSError("no station in this test")
            connect = request
            def close(self):
                pass
        with patch.object(client.http.client, "HTTPConnection", Connection), patch.object(
                client, "_auth", return_value={}):
            for endpoint, operation in ((client.ADVERT, "quote"), (client.ADVERT, "send"),
                                        (client.DIRECTED, "quote"), (client.BOT_REPLY, "send")):
                with self.assertRaises(OSError):
                    self.client._post({"operation": operation}, endpoint)
            # A directed send that never connected is known not to have reached the radio.
            self.assertTrue(self.client._post({"operation": "send"}, client.DIRECTED)["untransmitted"])
        self.assertEqual(waits, [4, 12, 4, 4, 12])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.credential = Path(tmp.name) / "token"
        self.credential.write_text("ba" * 32)
        os.chmod(self.credential, 0o600)
        self.client = client.OpenHopPilot(self.credential, "console", STATION, PEER)
        self.connection = self.enterContext(patch.object(client.http.client, "HTTPConnection"))
        self.conn = self.connection.return_value
        self.handshake = {"type": "connected", "public_key": PEER, "recipient_key": STATION}

    def stream(self, *events):
        wire = b"".join(
            (("data: " + json.dumps(e)) if isinstance(e, dict) else e).encode() + b"\n\n"
            for e in events
        )
        response = io.BytesIO(wire)
        response.status = 200
        response.getheader = lambda *args: "text/event-stream"
        self.conn.getresponse.return_value = response
        gen = self.client.events()
        self.addCleanup(gen.close)
        return gen

    def quote_fields(self):
        return dict(
            sent=False,
            quote_token="abc",
            is_flood=False,
            sender_public_key=STATION,
            recipient_public_key=PEER,
            expected_ack=123,
            queue_clear=True,
            estimated_ms=1,
            local_tx_pct=2.5,
            observed_at=time.time(),
        )

    def test_handshake_before_ack_read_and_disconnect(self):
        dm = dict(
            type="dm",
            verified=True,
            recipient_key=STATION,
            public_key=PEER,
            request_id=PACKET,
            text="HELP",
            received_at=time.time(),
        )
        gen = self.stream(self.handshake, ": keepalive", dm, {"type": "ack", "tag": 123})
        with self.assertRaises(ValueError):
            self.client.quote(PEER, "A", 1)
        self.assertEqual(next(gen), {"type": "connected"})
        self.connection.assert_called_once_with("127.0.0.1", 8000, timeout=15)
        args, kw = self.conn.request.call_args
        self.assertEqual(args, ("GET", client.EVENTS))
        self.assertIn("X-API-Key", kw["headers"])
        self.assertEqual(next(gen), {"type": "heartbeat"})
        self.assertEqual(next(gen), dm)
        self.assertEqual(next(gen), {"type": "ack", "tag": 123})
        with self.assertRaises(ConnectionError):
            next(gen)
        with self.assertRaises(ValueError):
            self.client.quote(PEER, "A", 1)

    def test_ack_receipt_timestamp_is_checked_and_preserved(self):
        next(self.stream(self.handshake))
        event = dict(type="ack", tag=71, received_at=time.time() - 8)
        self.assertEqual(self.client._event(event), event)
        for bad in (None, True, -1, "42", float("nan"), float("inf")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.client._event(event | {"received_at": bad})

    def test_rejects_foreign_frames_and_insecure_credentials(self):
        for frame in [
            self.handshake | {"recipient_key": STATION[:2] + "22" * 31},
            self.handshake | {"public_key": PEER[:12]},
            {"type": "ack", "tag": 1},
        ]:
            with self.assertRaises(ValueError):
                next(self.stream(frame))
        self.credential.chmod(0o644)
        with self.assertRaises(PermissionError):
            next(self.stream(self.handshake))

    def test_full_client_scopes_channels_and_command_context(self):
        self.client = client.OpenHopPilot(
            self.credential,
            "console",
            STATION,
            PEER,
            live_commands=True,
            channels=["#austin", "Public"],
        )
        hello = self.handshake | {"verified_channels": ["Public"]}
        keys = dict(recipient_key=STATION, public_key=PEER)
        fields = dict(packet_id=PACKET, request_id=PACKET, reception_id="ab" * 16, public_key=PEER)
        observation = dict(
            **fields,
            verified=True,
            source="sx1262_rx",
            route="unknown",
            hops=None,
            snr_db=-6,
            rssi_dbm=-109,
        )
        dm = dict(
            **keys,
            type="dm",
            verified=True,
            text="LINK",
            request_id=PACKET,
            packet_id=PACKET,
            reception_id="ab" * 16,
            received_at=time.time(),
            observation=observation,
        )
        channel = dict(
            **keys,
            type="channel",
            public_channel=True,
            channel="#austin",
            packet_id=PACKET,
            text="@[Alex] !hold news",
            sender="Dave",
            timestamp=time.time(),
        )
        stream = self.stream(
            hello,
            dm,
            dm | {"observation": observation | {"reception_id": "01" * 16}},
            dm | {"text": "LINK PATH", "observation": observation | {
                "route": "relayed", "hops": 2, "path_hashes": ["abcd", "0102"]}},
            dm | {"observation": observation | {"path_hashes": ["abcd", "0102"]}},
            channel,
            channel | {"channel": "private"},
        )
        self.assertEqual(next(stream), {"type": "connected", "verified_channels": ["Public"]})
        self.assertEqual(next(stream)["observation"], observation)
        self.assertEqual(client.radio_profile("sx1262:sf7:bw62500:cr5"), "sx1262:sf7:bw62500:cr5")
        self.assertNotIn("observation", next(stream))
        self.assertEqual(next(stream)["observation"]["path_hashes"], ["abcd", "0102"])
        self.assertNotIn("path_hashes", next(stream)["observation"])
        filtered = next(stream)
        self.assertEqual(filtered["channel"], "#austin")
        self.assertNotIn("public_key", filtered)
        self.assertNotIn("recipient_key", filtered)
        with self.assertRaises(ValueError):
            next(stream)

    def test_negotiated_watch_catalog_and_session_updates(self):
        self.client = client.OpenHopPilot(self.credential, "console", STATION, PEER, live_commands=True,
                                          channels=["Public"], trial_channel="#testing")
        sid = "ad" * 16
        hello = self.handshake | {"verified_channels": ["Public"], "available_channels": ["Public", "#Upper", "#testing"],
                                  "wywo_session": sid}
        self.assertEqual(self.client._event(hello)["available_channels"], ["#Upper", "#testing", "Public"])
        event = dict(type="channel", recipient_key=STATION, public_key=PEER, public_channel=True,
                     channel="#Upper", packet_id=PACKET, text="@[Alex] !hold message", sender="Joy", timestamp=123)
        self.assertIsNone(self.client._event(event))
        with patch.object(self.client, "_post", return_value={"available_channels": ["#Upper", "#testing"],
                                                             "watching": ["#Upper", "#testing"]}) as post:
            self.client.sync_wywo(["#Upper", "#testing"])
        self.assertEqual(post.call_args.args[0]["session"], sid)
        self.assertEqual(self.client._event(event)["channel"], "#Upper")
        self.assertEqual(self.client._event(event | {"channel": "#testing"})["channel"], "#testing")
        self.assertNotIn("trial_token", self.client._event(event | {"channel": "#testing"}))
        with self.assertRaises(ValueError):
            self.client._event(event | {"channel": "#Upper", "trial_token": "bb"*8})
        with patch.object(self.client, "_post", return_value={"available_channels": ["#Upper"], "watching": []}):
            self.client.sync_wywo([])
        self.assertIsNone(self.client._event(event))
        with self.assertRaises(ValueError):
            self.client._channel_set(["#Upper", "#Upper"])

    def test_personal_all_posts_require_negotiated_and_acknowledged_scope(self):
        self.client = client.OpenHopPilot(self.credential, "console", STATION, PEER, live_commands=True,
                                          channels=["Public"], trial_channel="#testing")
        channels = ["Public", "#testing"]
        self.client._event(self.handshake | {"verified_channels": ["Public"], "wywo_session": "ab" * 16,
                                             "available_channels": channels, "wywo_all_posts": True})
        event = dict(type="channel", recipient_key=STATION, public_key=PEER, public_channel=True,
                     channel="#testing", packet_id=PACKET, text="See you there!\n🌧️", sender="Jo", timestamp=123,
                     all_posts=True)
        self.assertIsNone(self.client._event(event))
        approved = {"available_channels": channels, "watching": channels, "all_posts": ["#testing"]}
        with patch.object(self.client, "_post", return_value=approved) as post:
            self.client.sync_wywo(channels, ["#testing"])
        self.assertEqual(post.call_args.args[0]["all_posts"], ["#testing"])
        accepted = self.client._event(event)
        self.assertEqual((accepted["text"], accepted["watch_owner"]), (event["text"], PEER))
        self.assertIs(accepted["all_posts"], True)
        self.assertNotIn("public_key", accepted)
        self.assertIsNone(self.client._event(event | {"channel": "Public"}))
        for changes in ({"public_key": STATION}, {"trial_token": "bb" * 8}, {"watch_owner": STATION},
                        {"text": "Disallowed\u202eformat"}, {"text": "\t"}, {"all_posts": "yes"}):
            with self.assertRaises(ValueError):
                self.client._event(event | changes)
        with patch.object(self.client, "_post", return_value=approved | {"all_posts": []}):
            self.client.sync_wywo(channels, [])
        self.assertIsNone(self.client._event(event))
        with patch.object(self.client, "_post", return_value=approved), self.assertRaises(ValueError):
            self.client.sync_wywo(channels, [])
        self.assertFalse(self.client.wywo_all_post_watching)

    def test_session_restores_changes_and_clears_saved_watches_on_worker_thread(self):
        transport = MagicMock(peer=PEER, wywo_session="ab"*16, wywo_available=frozenset({"#extra", "Public"}),
                              wywo_all_posts_negotiated=True)
        store = MagicMock()
        store.active_watches.return_value = ("#extra",)
        store.active_all_post_watches.return_value = ("#extra",)
        session = PilotSession(transport, MagicMock(), wywo=store)
        session.connected, session.generation = True, 1
        session._sync_wywo()
        transport.sync_wywo.assert_called_once_with(("#extra",), ("#extra",))
        self.assertEqual(store.available_channels, frozenset({"#extra", "Public"}))
        self.assertIs(store.all_posts_available, True)
        session._sync_wywo()
        self.assertEqual(transport.sync_wywo.call_count, 1)
        store.active_all_post_watches.return_value = ()
        session._sync_wywo()
        transport.sync_wywo.assert_called_with(("#extra",), ())
        store.active_watches.return_value = ()
        session._sync_wywo()
        transport.sync_wywo.assert_called_with((), ())
        session.connected = False
        session._sync_wywo()
        self.assertEqual(store.available_channels, frozenset())
        self.assertIs(store.all_posts_available, False)
        session.connected, session.generation = True, 2
        transport.wywo_all_posts_negotiated = False
        transport.wywo_session = "cd"*16
        session._sync_wywo()
        self.assertEqual(transport.sync_wywo.call_count, 4)
        self.assertIs(store.all_posts_available, False)

    def test_command_reading_keeps_a_well_formed_modulation_label_and_drops_any_other(self):
        self.client = client.OpenHopPilot(self.credential, "console", STATION, PEER, live_commands=True,
                                          channels=["Public"])
        hello = self.handshake | {"verified_channels": ["Public"]}
        fields = dict(packet_id=PACKET, request_id=PACKET, reception_id="ab" * 16, public_key=PEER)
        observation = dict(**fields, verified=True, source="sx1262_rx", route="direct", hops=0, snr_db=3,
                           rssi_dbm=-90)
        dm = dict(recipient_key=STATION, public_key=PEER, type="dm", verified=True, text="LINK",
                  request_id=PACKET, packet_id=PACKET, reception_id="ab" * 16, received_at=time.time())
        labels = ("sx1262:sf7:bw62500:cr5", "SX1262 SF7", "sx1262:sf7\nroute: direct", 7, None)
        stream = self.stream(hello, *(dm | {"observation": observation | {"profile": label}} for label in labels))
        next(stream)
        self.assertEqual(next(stream)["observation"]["profile"], "sx1262:sf7:bw62500:cr5")
        for label in labels[1:]:
            seen = next(stream)["observation"]
            self.assertNotIn("profile", seen, label)
            self.assertEqual(seen["snr_db"], 3)
        # The station writes the label in the one form the worker accepts.
        radio = SimpleNamespace(spreading_factor=7, bandwidth=62500, coding_rate=5)
        label = pilot_events.radio_profile(SimpleNamespace(radio=radio))
        self.assertEqual((label, client.radio_profile(label)), ("sx1262:sf7:bw62500:cr5",) * 2)
        radio.coding_rate = 1  # the driver's older index for 4/5
        self.assertEqual(pilot_events.radio_profile(SimpleNamespace(radio=radio)), label)
        good = dict(spreading_factor=7, bandwidth=62500, coding_rate=5)
        for name, value in (("spreading_factor", 13), ("spreading_factor", 4), ("spreading_factor", True),
                            ("spreading_factor", "7"), ("bandwidth", 62.5), ("bandwidth", float("nan")),
                            ("bandwidth", None), ("bandwidth", 500), ("coding_rate", 9), ("coding_rate", 0),
                            ("coding_rate", 5.0)):
            unusual = SimpleNamespace(radio=SimpleNamespace(**(good | {name: value})))
            self.assertIsNone(pilot_events.radio_profile(unusual), (name, value))
        for missing in (None, SimpleNamespace(), SimpleNamespace(radio=None), SimpleNamespace(radio=SimpleNamespace())):
            self.assertIsNone(pilot_events.radio_profile(missing))

    def test_typed_variants_mean_the_same_command_on_the_station_and_in_the_worker(self):
        from mesh_edge import commands
        self.assertEqual(pilot_events.ALIASES, commands.ALIASES)
        self.assertEqual(pilot_events.NOT_A_QUESTION, commands.NOT_A_QUESTION)
        self.assertEqual(inspect.getsource(pilot_events.canonical), inspect.getsource(commands.canonical))
        self.assertTrue(set(commands.ALIASES.values()) <= commands.COMMANDS)
        self.assertFalse(set(commands.ALIASES) & commands.COMMANDS)
        # Nothing that reads, deletes or stops held messages can be reached by another word.
        self.assertFalse(set(commands.ALIASES.values()) & {"?", "M", "CLEAR", "LEAVE", "PAUSE", "LINK OFF", "RESUME"})
        cases = {
            "help": "HELP", "Help?": "HELP", "  HELP  ": "HELP", "help!": "HELP", "h": "HELP", "help me": "HELP",
            "commands": "HELP", "info": "HELP", "menu?": "HELP", "link": "LINK", "Link?": "LINK",
            "LINK   HIST": "LINK HIST", "link history": "LINK HIST", "link status?": "LINK", "link help": "HELP LINK",
            "mesh help": "HELP MESH", "wywo help": "HELP WYWO", "link route": "LINK PATH", "link tips": "LINK ADVICE",
            "wywo": "HELP WYWO", "Wywo?": "HELP WYWO", "wywo info": "HELP WYWO",
            "mesh status": "MESH", "mesh?": "MESH", "mesh health": "MESH", "link on?": "LINK ON", "reg.": "REG",
            "y": "YES", "yep": "YES", "Yeah.": "YES", "yes please": "YES", "i agree": "YES", "yes!": "YES",
            "?": "?", "m": "M", "link off": "LINK OFF", "Link off.": "LINK OFF", "clear": "CLEAR",
            "wywo test #testing": "WYWO TEST #TESTING",
            # The tour, and the help topics that used to be left to the link-test bot.
            "tour": "TOUR", "Tour?": "TOUR", "features": "TOUR", "intro": "TOUR", "start": "TOUR",
            "help ping": "HELP PING", "ping help": "HELP PING", "help multi": "HELP PING", "help path": "HELP PING",
            "help chat": "HELP CHAT", "chat help": "HELP CHAT", "help ai": "HELP CHAT",
            # A line that ends in a question mark never gives consent and never deletes or pauses.
            "yes?": None, "y?": None, "yes ?": None, "yes?!": None, "yes!?": None, "clear?": None, "leave?": None,
            "link off?": None, "pause?": None, "i agree?": None,
            # An acknowledgement is not consent.
            "ok": None, "okay": None, "OK.": None, "k": None, "sure": None, "thanks": None, "yes yes": None,
            # Not a command. With the link-test bot on, these go to it.
            "ping": None, "chat on": None, "link on please": None, "linkhist": None, "what is link": None,
            "tour please": None, "what can you do": None,
            "": None, "??": None, "h\u00e9lp": None, "help\nlink off": None, "help\x00": None,
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(pilot_events.canonical(text), want)
                self.assertEqual(commands.canonical(text), want)
                self.assertEqual(commands.parse_command(text), want)
        for value in (None, 5, b"HELP", ["HELP"]):
            self.assertIsNone(pilot_events.canonical(value))
            self.assertIsNone(commands.parse_command(value))
        # The plugin hands the worker the command, not the typed text, so both agree on what was asked.
        policy = dict(mode="commands-v1", live_commands=True, channels=[])
        sub = pilot_events.Subscription(Bridge(), PEER, STATION, lambda: True, policy=policy)
        sent = [("Help?", "HELP"), ("link history", "LINK HIST"), ("y", "YES"), ("yes?", None), ("ok", None),
                ("  mesh   status ", "MESH"), ("link off?", None), ("help" + " " * 29, None), ("help" + " " * 57, None),
                ("WYWO ADD #" + "a" * 31, "WYWO ADD #" + "a" * 31),
                ("wywo delete #AuStIn", "WYWO DEL #austin"), ("WYWO add #austin?", None),
                ("wywo channels 2", "WYWO CHANNELS 2")]
        for i, (text, want) in enumerate(sent):
            sub.on_dm(SimpleNamespace(sender_key=bytes.fromhex(PEER), txt_type=0, sender_prefix=b"", text=text,
                                      packet_hash=f"{i + 101:064x}"))
            if want is None:
                self.assertTrue(sub.queue.empty(), text)
            else:
                self.assertEqual(sub.queue.get_nowait()["text"], want)
        # The HELP-only stage accepts the same spellings of HELP and nothing else.
        helper = pilot_events.Subscription(Bridge(), PEER, STATION, lambda: True)
        for i, (text, want) in enumerate((("help?", "HELP"), ("h", "HELP"), ("info", "HELP"), ("link", None),
                                          ("y", None))):
            helper.on_dm(SimpleNamespace(sender_key=bytes.fromhex(PEER), txt_type=0, sender_prefix=b"", text=text,
                                         packet_hash=f"{i + 201:064x}"))
            if want is None:
                self.assertTrue(helper.queue.empty(), text)
            else:
                self.assertEqual(helper.queue.get_nowait()["text"], want)

    def test_full_source_command_dedup_and_legacy_scope(self):
        self.assertEqual(pilot_events.COMMANDS, client.COMMANDS)
        policy = dict(mode="commands-v1", live_commands=True, channels=[])
        bridge = Bridge()
        sub = pilot_events.Subscription(bridge, PEER, STATION, lambda: True, policy=policy)
        for i, command in enumerate(sorted(pilot_events.COMMANDS)):
            event = SimpleNamespace(
                sender_key=bytes.fromhex(PEER),
                txt_type=0,
                sender_prefix=b"",
                text=command.lower(),
                packet_hash=f"{i + 1:064x}",
            )
            sub.on_dm(event)
            if command == "WYWO TEST #TESTING":
                self.assertTrue(sub.queue.empty())  # This pilot has no signed-off trial channel.
                continue
            self.assertEqual(sub.queue.get_nowait()["text"], command)
            sub.on_dm(event)
            self.assertTrue(sub.queue.empty())
        sub.on_dm(
            SimpleNamespace(
                sender_key=bytes.fromhex(PEER),
                txt_type=0,
                sender_prefix=b"",
                text="ordinary chat",
                packet_hash="cc" * 32,
            )
        )
        self.assertTrue(sub.queue.empty())
        for missing in ("mode", "live_commands"):
            legacy = pilot_events.Subscription(
                bridge,
                PEER,
                STATION,
                lambda: True,
                policy={k: v for k, v in policy.items() if k != missing},
            )
            legacy.on_dm(
                SimpleNamespace(
                    sender_key=bytes.fromhex(PEER),
                    txt_type=0,
                    sender_prefix=b"",
                    text="REG",
                    packet_hash=PACKET,
                )
            )
            self.assertTrue(legacy.queue.empty())

    def test_negotiated_shadow_callback_bypasses_live_responder_and_preserves_physical_scope(self):
        self.client = client.OpenHopPilot(self.credential, "console", STATION, PEER, live_commands=True,
                                          linktest_shadow=True)
        hello = self.handshake | {"verified_channels": [], "linktest_shadow": True}
        binding = dict(public_key=PEER, packet_id=PACKET, request_id=PACKET, reception_id="aa" * 16)
        obs = dict(**binding, source="sx1262_rx", verified=True, route="relayed", hops=2,
                   snr_db=-5.0, rssi_dbm=-101, path_hashes=["cd", "ab"])
        frame = dict(**binding, recipient_key=STATION, type="linktest_shadow", verified=True,
                     received_at=time.time(), text="LLM PING", observation=obs)
        stream = self.stream(hello, frame, frame | {"observation": obs | {"public_key": STATION}},
                             frame | {"observation": obs | {"route": "direct"}},
                             frame | {"text": "HELP"})
        self.assertTrue(next(stream)["linktest_shadow"])
        self.assertEqual(self.conn.request.call_args.kwargs["headers"]["X-Edge-Linktest-Shadow"], "1")
        dm = next(stream)
        self.assertEqual(dm, frame)
        self.assertEqual(next(stream), {"type": "heartbeat"})
        self.assertEqual(next(stream), {"type": "heartbeat"})
        with self.assertRaises(ValueError):
            next(stream)

        responder, shadow = MagicMock(), MagicMock()
        session = PilotSession(self.client, responder, linktest_shadow=shadow)
        session.generation = session.active_generation = 1
        session.connected = True
        session.events.put_nowait((1, time.monotonic(), dm))
        session.drain()
        shadow.assert_called_once_with(dm)
        self.assertEqual(responder.mock_calls, [])
        self.assertIsNone(session.pending_dm)
        self.assertEqual(self.conn.request.call_count, 1)
        shadow.side_effect = RuntimeError("private data")
        session.events.put_nowait((1, time.monotonic(), dm))
        session.drain()
        self.assertEqual(session.last_shadow_error, "RuntimeError")
        self.assertEqual(responder.mock_calls, [])

    def test_session_reports_the_modulation_label_of_the_latest_reading(self):
        responder = MagicMock()
        responder.armed.return_value = False
        session = PilotSession(self.client, responder)
        session.generation = session.active_generation = 1
        session.connected = True
        self.assertIsNone(session.rx_profile)
        dm = {"type": "dm", "verified": True, "public_key": PEER, "recipient_key": STATION, "request_id": PACKET,
              "text": "LINK", "received_at": time.time(), "observation": {"route": "direct", "hops": 0}}
        session.events.put_nowait((1, time.monotonic(), dm))
        session.drain()
        self.assertIsNone(session.rx_profile)
        session.pending_dm = None
        labelled = dm | {"observation": dm["observation"] | {"profile": "sx1262:sf7:bw62500:cr5"}}
        session.events.put_nowait((1, time.monotonic(), labelled))
        session.drain()
        self.assertEqual(session.rx_profile, "sx1262:sf7:bw62500:cr5")
        session.pending_dm = None
        session.events.put_nowait((1, time.monotonic(), {"type": "ack", "tag": 1}))
        session.drain()
        self.assertEqual(session.rx_profile, "sx1262:sf7:bw62500:cr5")

    def test_absent_negotiation_leaves_existing_commands_available(self):
        self.client = client.OpenHopPilot(self.credential, "console", STATION, PEER, live_commands=True,
                                          linktest_shadow=True)
        hello = self.handshake | {"verified_channels": []}
        help_dm = {"type": "dm", "verified": True, "public_key": PEER, "recipient_key": STATION,
                   "request_id": PACKET, "text": "HELP", "received_at": time.time()}
        stream = self.stream(hello, help_dm, help_dm | {"type": "linktest_shadow", "text": "LLM PATH"})
        self.assertNotIn("linktest_shadow", next(stream))
        self.assertEqual(next(stream), help_dm)
        with self.assertRaises(ValueError):
            next(stream)

    def test_single_bound_handoff_no_alternate_endpoint(self):
        next(self.stream(self.handshake))
        self.enterContext(patch.object(client, "_resources_ok", return_value=True))
        quote = self.quote_fields()

        def reply(data):
            response = MagicMock(status=200)
            response.read.return_value = json.dumps({"success": True, "data": data}).encode()
            return response

        self.conn.getresponse.side_effect = [reply(quote), reply(quote | {"sent": True})]
        frozen = self.client.quote(PEER, "hello", 12)
        self.assertTrue(frozen["resources_ok"])
        result = self.client.send_directed(PEER, "hello", 12, frozen)
        self.assertEqual(result["expected_ack"], 123)
        # On a busy channel a single handoff took five seconds in the field.
        self.assertEqual([call.kwargs["timeout"] for call in self.connection.call_args_list[-2:]], [4, 12])
        with self.assertRaises(ValueError):
            self.client.send_directed(PEER, "hello", 12, frozen)
        posts = [c for c in self.conn.request.call_args_list if c.args[0] == "POST"]
        self.assertEqual([c.args[1] for c in posts], [client.DIRECTED, client.DIRECTED])
        self.assertEqual(
            [json.loads(c.kwargs["body"])["operation"] for c in posts], ["quote", "send"]
        )

    def test_connection_refusal_is_distinct_from_losing_the_response_to_a_post(self):
        next(self.stream(self.handshake))
        self.enterContext(patch.object(client, "_resources_ok", return_value=True))
        with patch.object(self.client, "_post", return_value=self.quote_fields()):
            frozen = self.client.quote(PEER, "A", 1)
        before = self.conn.request.call_count
        self.conn.connect.side_effect = ConnectionRefusedError
        result = self.client.send_directed(PEER, "A", 1, frozen)
        self.assertEqual(result, {"sent": False, "untransmitted": True, "reason": "radio unavailable"})
        self.assertEqual(self.conn.request.call_count, before)
        self.conn.connect.side_effect = None
        with patch.object(self.client, "_post", return_value=self.quote_fields()):
            frozen = self.client.quote(PEER, "A", 2)
        self.conn.getresponse.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.client.send_directed(PEER, "A", 2, frozen)
        self.assertEqual(self.conn.request.call_count, before + 1)

    def test_only_a_proven_local_cancellation_can_release_a_bound_quote(self):
        next(self.stream(self.handshake))
        post = self.enterContext(patch.object(self.client, "_post", return_value=self.quote_fields()))
        resources = self.enterContext(patch.object(client, "_resources_ok", return_value=True))
        frozen = self.client.quote(PEER, "A", 1)
        resources.return_value = False
        self.assertEqual(self.client.send_directed(PEER, "A", 1, frozen),
                         {"sent": False, "untransmitted": True, "reason": client.STRAINED})
        resources.return_value = True
        with self.assertRaises(ValueError):
            self.client.send_directed(PEER, "A", 1, frozen)
        frozen = self.client.quote(PEER, "A", 1)
        with patch.object(client.time, "monotonic", return_value=time.monotonic() + 6):
            self.assertEqual(self.client.send_directed(PEER, "A", 1, frozen),
                             {"sent": False, "untransmitted": True, "reason": "quote expired"})
        self.assertEqual([call.args[0]["operation"] for call in post.call_args_list], ["quote", "quote"])
        frozen = self.client.quote(PEER, "A", 2)
        post.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.client.send_directed(PEER, "A", 2, frozen)
        with self.assertRaises(ValueError):
            self.client.send_directed(PEER, "A", 2, frozen)
        self.assertEqual(post.call_count, 4)

    def connect_repath(self):
        self.client = client.OpenHopPilot(self.credential, "console", STATION, PEER, live_commands=True,
                                          linktest_live="#bot", visitors="open")
        next(self.stream(self.handshake | dict(verified_channels=[], linktest_live="#bot", visitors="open")))
        self.enterContext(patch.object(client, "_resources_ok", return_value=True))

    def test_repath_only_from_the_approved_dms_own_reception(self):
        self.connect_repath()
        binding = dict(public_key=PEER, packet_id=PACKET, request_id=PACKET, reception_id="aa" * 16)
        obs = dict(**binding, source="sx1262_rx", verified=True, route="relayed", hops=2,
                   path_hashes=["abcd", "0123"])
        frame = dict(**binding, type="linktest_live", via="dm", recipient_key=STATION, verified=True,
                     received_at=time.time(), text="LLM REPATH", observation=obs)
        self.assertTrue(self.client.accepts_linktest(self.client._event(frame)))
        for changes in (dict(verified=False), dict(source="archive"), dict(reception_id="bb" * 16)):
            self.assertEqual(self.client._event(frame | dict(observation=obs | changes)), {"type": "heartbeat"})
        other = PEER[:-2] + "ff"
        for changes in (dict(public_key=other), dict(verified=False), dict(text="LLM REPATH more"),
                        dict(type="visitor", public_key=other, observation=obs | dict(public_key=other)),
                        dict(via="channel", channel="#bot", public_channel=True, sender="A",
                             public_key=None, observation=obs | dict(public_key=None))):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.client._event(frame | changes)

    def test_short_ping_is_only_a_format_hint_for_a_directed_approved_ping(self):
        self.connect_repath()
        binding = dict(public_key=PEER, packet_id=PACKET, request_id=PACKET, reception_id="aa" * 16)
        obs = dict(**binding, source="sx1262_rx", verified=True, route="unknown", hops=None)
        frame = dict(**binding, type="linktest_live", via="dm", recipient_key=STATION, verified=True,
                     received_at=time.time(), text="LLM PING", observation=obs, short_ping=True)
        self.assertTrue(self.client._event(frame)["short_ping"])
        for change in (dict(text="LLM PATH"), dict(short_ping=1), dict(short_ping=["aa"]),
                       dict(observation=obs | dict(route="relayed", hops=1, path_hashes=["aa"])),
                       dict(observation=obs | dict(route="direct", hops=0)),
                       dict(via="channel", channel="#bot", public_channel=True, sender="A",
                            public_key=None, observation=obs | dict(public_key=None))):
            with self.subTest(change=change):
                self.assertNotIn("short_ping", self.client._event(frame | change))

    def test_repath_is_bound_to_one_fixed_reply_without_an_http_routing_option(self):
        self.connect_repath()
        scope = dict(request_id=PACKET, linktest=True, repath=True)
        args = (PEER, "Route check. Send PING.", 12)
        native = self.quote_fields() | dict(is_flood=True, repath=True)
        with patch.object(self.client, "_post", side_effect=[native, native | dict(sent=True)]) as post:
            for key, text, flags in ((PEER, "other", scope), (PEER, args[1], scope | dict(linktest=False)),
                                     (PEER, args[1], scope | dict(repath=1)), ("ab" * 32, args[1], scope),
                                     ("ab" * 32, args[1], scope | dict(visitor=True, linktest=False))):
                with self.assertRaises(ValueError):
                    self.client.quote(key, text, 12, **flags)
            post.assert_not_called()
            quote = self.client.quote(*args, **scope)
            self.assertIs(quote["learned_directed"], False)
            result = self.client.send_directed(*args, quote, **scope)
            self.assertEqual(result, dict(sent=True, is_flood=True, repath=True, expected_ack=123))
            with self.assertRaises(ValueError):
                self.client.send_directed(*args, quote, **scope)
            common = dict(request_id=PACKET, linktest=True, companion_name="console", sender_public_key=STATION,
                          pub_key=PEER, text=args[1], timestamp=12)
            self.assertEqual([call.args[0] for call in post.call_args_list],
                             [common | dict(operation="quote"), common | dict(operation="send", quote_token="abc")])

    def test_flood_fallback_is_private_carries_any_reply_and_has_no_http_routing_flag(self):
        self.connect_repath()
        # The same words as the directed reply: a link test's, a visitor's, or a command's.
        for key, role, text in ((PEER, dict(linktest=True), "Pong. SNR -4 dB."),
                                ("ab" * 32, dict(visitor=True), "Pong."), (PEER, {}, "HELP: PING, MESH.")):
            scope = dict(request_id=PACKET, flood_fallback=True, **role)
            args = (key, text, 12)
            native = self.quote_fields() | dict(recipient_public_key=key, is_flood=True, flood_fallback=True)
            with patch.object(self.client, "_post", side_effect=[native, native | dict(sent=True)]) as post:
                for bad in (dict(repath=True), dict(flood_fallback=1), dict(visitor="visitor" not in role)):
                    with self.assertRaises(ValueError):
                        self.client.quote(*args, **(scope | bad))
                with patch.object(self.client, "full", False), self.assertRaises(ValueError):
                    self.client.quote(*args, **scope)
                post.assert_not_called()
                quote = self.client.quote(*args, **scope)
                result = self.client.send_directed(*args, quote, **scope)
                self.assertEqual(result, dict(sent=True, expected_ack=123, is_flood=True, flood_fallback=True))
                for call in post.call_args_list:
                    self.assertFalse({"is_flood", "repath", "flood_fallback"} & call.args[0].keys())
            for flags in (dict(is_flood=False), dict(repath=True), dict(flood_fallback=False)):
                with patch.object(self.client, "_post", side_effect=[native | flags, native, native | flags | dict(sent=True)]):
                    with self.assertRaises(ValueError):
                        self.client.quote(*args, **scope)
                    quote = self.client.quote(*args, **scope)
                    with self.assertRaises(ValueError):
                        self.client.send_directed(*args, quote, **scope)

    def test_native_routing_flags_must_match_both_quote_and_handoff(self):
        self.connect_repath()
        args = (PEER, "Route check. Send PING.", 12)
        for repath in (True, False):
            scope = dict(request_id=PACKET, linktest=True, repath=repath)
            native = self.quote_fields() | dict(is_flood=repath, repath=repath)
            for flag in ("is_flood", "repath"):
                wrong = native | {flag: not repath}
                with self.subTest(repath=repath, flag=flag), patch.object(
                    self.client, "_post", side_effect=[wrong, native, wrong | dict(sent=True)]
                ):
                    with self.assertRaises(ValueError):
                        self.client.quote(*args, **scope)
                    quote = self.client.quote(*args, **scope)
                    with self.assertRaises(ValueError):
                        self.client.send_directed(*args, quote, **scope)
            with patch.object(self.client, "_post", return_value=native) as post:
                quote = self.client.quote(*args, **scope)
                mutated = quote | dict(repath=not repath, is_flood=not repath, learned_directed=repath)
                with self.assertRaises(ValueError):
                    self.client.send_directed(*args, mutated, **(scope | dict(repath=not repath)))
                post.assert_called_once()

    def test_quote_rejects_untrusted_fields_or_resource_pressure(self):
        next(self.stream(self.handshake))
        post = self.enterContext(patch.object(self.client, "_post"))
        for changes in [
            dict(is_flood=True),
            dict(sender_public_key=PEER),
            dict(expected_ack=True),
            dict(local_tx_pct=None),
            dict(queue_clear=None),
            dict(observed_at=time.time() - 15),
        ]:
            post.return_value = self.quote_fields() | changes
            with patch.object(client, "_resources_ok", return_value=True), self.assertRaises(ValueError):
                self.client.quote(PEER, "A", 1)
        post.return_value = self.quote_fields()
        # The board came under load between the two readings: the quote was issued and is not used.
        with patch.object(client, "_resources_ok", side_effect=[True, False]):
            frozen = self.client.quote(PEER, "A", 1)
        self.assertFalse(frozen["resources_ok"])
        with self.assertRaises(ValueError):
            self.client.send_directed(PEER, "A", 1, frozen)

    def test_a_strained_board_asks_the_station_for_no_quote_so_the_request_stays_open(self):
        next(self.stream(self.handshake))
        post = self.enterContext(patch.object(self.client, "_post"))
        post.return_value = self.quote_fields()
        with patch.object(client, "_resources_ok", return_value=False):
            refused = self.client.quote(PEER, "A", 1, request_id="ab" * 32)
        self.assertEqual(refused, {"learned_directed": False, "refusal": "board under load"})
        self.assertEqual(refused["refusal"], client.STRAINED)
        post.assert_not_called()
        # Nothing was issued, so nothing can be sent on it.
        with self.assertRaises(ValueError):
            self.client.send_directed(PEER, "A", 1, refused, request_id="ab" * 32)
        post.assert_not_called()
        # The same request is quoted once the board has room again.
        with patch.object(client, "_resources_ok", return_value=True):
            quote = self.client.quote(PEER, "A", 1, request_id="ab" * 32)
        self.assertTrue(quote["resources_ok"])
        self.assertEqual(post.call_count, 1)

    def test_resource_guard(self):
        normal = dict(cpu_temp_c=46, cpu_load=0.8, mem_available_mib=520, disk_free_mib=65)
        with patch.object(client, "host_values", return_value=normal):
            self.assertTrue(client._resources_ok())
        for update in [
            {"cpu_temp_c": 60},
            {"cpu_load": 2},
            {"mem_available_mib": 383},
            {"disk_free_mib": 63},
            {"memory_psi_some_pct": 1},
        ]:
            with patch.object(client, "host_values", return_value=normal | update):
                self.assertFalse(client._resources_ok())
