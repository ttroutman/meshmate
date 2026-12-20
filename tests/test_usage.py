import sqlite3
import time
import unittest
from types import SimpleNamespace

from mesh_edge import usage
from mesh_edge.inference import Headroom
from mesh_edge.linktest_live import LiveLinkTest
from mesh_edge.linktest_shadow import Shadow
from mesh_edge.service import Platform
from mesh_edge.storage import connect
from mesh_edge.telemetry import DirectCompanions, direct_companion_key
from mesh_edge.visitors import SCHEMA as VISITOR_SCHEMA

from tests.test_live_linktest_service import PEER, config, request

NOW = 1800000000


def advert(key, *, kind=1, path=b"", route=1, stamp=0):
    """An advert: header, path length byte, path, key, timestamp, signature, flags, name.

    Route 1 is a plain flood and 2 a zero-hop advert. Routes 0 and 3 are the same two with
    four bytes of transport codes after the header.
    """
    width = 1
    return (bytes([0x10 | route]) + b"\xc0\xde" * 2 * (route in (0, 3)) + bytes([(width - 1) << 6 | len(path)])
            + path + bytes.fromhex(key) + stamp.to_bytes(4, "little") + b"\0" * 64 + bytes([0x80 | kind])
            + b"Radio").hex()


A, B, C, D, R = "a1" * 32, "b2" * 32, "c3" * 32, "d5" * 32, "e4" * 32


class PacketTests(unittest.TestCase):
    def test_only_a_companion_advert_heard_with_no_relay_counts(self):
        # openHop records no path for an advert that arrived with none.
        self.assertEqual(direct_companion_key(advert(A), None), A)
        self.assertEqual(direct_companion_key(advert(A), "[]"), A)
        # A flood advert scoped to a region carries transport codes before its path byte.
        self.assertEqual(direct_companion_key(advert(A, route=0), None), A)
        for route in (0, 1):
            self.assertIsNone(direct_companion_key(advert(A, route=route, path=b"\x7f"), '["7f"]'))
        # The packet's own path byte and the recorded path must both say no relay.
        self.assertIsNone(direct_companion_key(advert(A, path=b"\x7f"), None))
        self.assertIsNone(direct_companion_key(advert(A, path=b"\x7f"), "[]"))
        self.assertIsNone(direct_companion_key(advert(A), '["7f"]'))
        self.assertIsNone(direct_companion_key(advert(R, kind=2), None))   # a repeater
        self.assertIsNone(direct_companion_key(advert(A, kind=3), None))   # a room server
        self.assertIsNone(direct_companion_key("15" + advert(A)[2:], None))  # a channel message
        self.assertIsNone(direct_companion_key("11c0" + advert(A)[4:], None))  # no such path hash width
        for bad in ("", "11", "10c0dec0de", "zz", None, advert(A)[:200], "1100" + "00" * 400):
            self.assertIsNone(direct_companion_key(bad, None))
        self.assertIsNone(direct_companion_key(advert(A), "not json"))

    def test_a_zero_hop_advert_counts_only_with_a_current_timestamp(self):
        # No repeater passes a zero-hop advert on, so hearing it is hearing its sender.
        for stamp in (NOW, NOW - 600, NOW + 600):
            self.assertEqual(direct_companion_key(advert(A, route=2, stamp=stamp), None, NOW), A)
        # Older firmware shares another radio's contact in this form, replaying its stored advert.
        for stamp in (NOW - 601, NOW + 601, NOW - 86400, 0):
            self.assertIsNone(direct_companion_key(advert(A, route=2, stamp=stamp), None, NOW))
        for unknown in (None, "now", True, float("nan")):
            self.assertIsNone(direct_companion_key(advert(A, route=2, stamp=NOW), None, unknown))
        self.assertIsNone(direct_companion_key(advert(A, route=2, stamp=NOW, path=b"\x7f"), '["7f"]', NOW))
        self.assertIsNone(direct_companion_key(advert(R, route=2, stamp=NOW, kind=2), None, NOW))
        # A share sent with transport codes is someone else's advert, whatever its timestamp.
        self.assertIsNone(direct_companion_key(advert(A, route=3, stamp=NOW), None, NOW))
        # A flood advert needs no clock: nobody else sends a radio's advert with an empty path.
        self.assertEqual(direct_companion_key(advert(A, stamp=1), None, NOW), A)


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("""CREATE TABLE packets(id INTEGER PRIMARY KEY, timestamp REAL, rssi, type, route,
                           original_path, transmitted, raw_packet)""")
        self.next = 1

    def add(self, ts, raw, *, rssi=-90, kind=4, route=1, original=None, transmitted=0, count=1):
        for _ in range(count):
            self.db.execute("INSERT INTO packets VALUES(?,?,?,?,?,?,?,?)",
                            (self.next, ts, rssi, kind, route, original, transmitted, raw))
            self.next += 1

    def high(self):
        return self.db.execute("SELECT max(id) FROM packets").fetchone()[0]

    def test_counts_distinct_companions_over_24_hours_in_bounded_slices(self):
        self.add(NOW - 90000, advert(C))                         # older than 24 hours
        self.add(NOW - 3600, advert(A))
        self.add(NOW - 1800, advert(A), transmitted=1)           # heard directly, then forwarded
        self.add(NOW - 600, advert(B), rssi=0)                   # injected locally, not heard
        self.add(NOW - 600, advert(B, path=b"\x10"), original='["10"]', transmitted=1)
        self.add(NOW - 300, advert(D, route=2, stamp=NOW - 302), route=2)    # a zero-hop advert
        self.add(NOW - 200, advert(R, kind=1, route=2, stamp=NOW - 90000), route=2)  # a replayed share
        self.add(NOW - 100, advert(R, kind=1, route=3, stamp=NOW - 100), route=3)    # a share
        self.add(NOW - 60, "00", kind=2, count=30)               # other traffic
        self.add(NOW - 30, advert(B), transmitted=1)             # B's only direct advert was forwarded too
        scan = DirectCompanions()
        scan.CHUNK = 10
        results = []
        while True:
            result = scan.update(self.db, NOW, self.high())
            results.append(result)
            if result is not None:
                break
        self.assertTrue(all(r is None for r in results[:-1]) and len(results) > 1)
        self.assertEqual(results[-1], 3)
        self.assertEqual(scan.seen, {A: NOW - 1800, B: NOW - 30, D: NOW - 300})
        # A later read only takes the new rows. A key ages out 24 hours after its last advert.
        self.add(NOW + 10, advert(C))
        self.assertEqual(scan.update(self.db, NOW + 10, self.high()), 4)
        self.assertEqual(scan.update(self.db, NOW + 86400 - 1000, self.high()), 3)  # A's last was NOW-1800
        # Only keys the verifying advert table also holds are told.
        self.assertEqual(scan.update(self.db, NOW + 20, self.high(), lambda keys: [k for k in keys if k == C]), 1)

    def test_a_replaced_archive_starts_again(self):
        self.add(NOW - 10, advert(A))
        scan = DirectCompanions()
        self.assertEqual(scan.update(self.db, NOW, self.high()), 1)
        self.db.execute("DELETE FROM packets")
        self.next = 1
        self.add(NOW, advert(B))
        self.assertEqual(scan.update(self.db, NOW, 0), 0)
        self.assertEqual(scan.update(self.db, NOW, self.high()), 1)
        self.assertEqual(set(scan.seen), {B})

    def test_an_empty_archive_counts_none(self):
        self.assertEqual(DirectCompanions().update(self.db, NOW, 0), 0)


class QuestionTests(unittest.TestCase):
    def test_what_each_question_asks_for(self):
        cases = {
            "how many users have accessed g3-console by dm": {"dm"},
            "How many companions have accessed the repeater directly?": {"direct"},
            "how many radios have used you today": {"dm"},
            "how many radios reached you directly": {"direct"},
            "how many people DMed you and how many companions hit the repeater directly?": {"dm", "direct"},
            "how many visitors today": {"dm"},
            "how many direct messages have you gotten": {"dm"},
            "how many companions heard at zero hops": {"direct"},
            "usage": {"dm", "direct"},
            "who's been using you": {"dm", "direct"},
            # Other services' questions stay theirs.
            "how many people messaged me": set(),
            "how many people are on the mesh": set(),
            "how many repeaters are up": set(),
            "how many nodes can you hear": set(),
            "how many messages do I have": set(),
            "what is a repeater": set(),
            "ping": set(),
        }
        for question, parts in cases.items():
            with self.subTest(question):
                self.assertEqual(usage.asks(question), parts)
        self.assertEqual(usage.asks(None), frozenset())
        self.assertEqual(usage.asks("how many users dm " + "x" * 300), frozenset())


class CountTests(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        for ddl in VISITOR_SCHEMA:
            self.db.execute(ddl)
        day = lambda ago: time.strftime("%Y-%m-%d", time.gmtime(NOW - ago * 86400))
        self.db.executemany("INSERT INTO visitor_counts VALUES(?,?,?)", [
            (day(0), "seen", 4), (day(0), "answered", 3), (day(3), "seen", 10), (day(8), "seen", 99)])
        self.db.executemany("INSERT INTO visitor_known VALUES(?,?)",
                            [("r1", NOW - 60), ("r2", NOW - 80000), ("r3", NOW - 90000)])

    def test_counts_by_stage(self):
        self.assertEqual(usage.dm_counts(self.db, NOW, "open"), (2, 4, 14))
        self.assertEqual(usage.dm_counts(self.db, NOW, "named"), (2, 4, 14))
        self.assertEqual(usage.dm_counts(self.db, NOW, "count"), (None, 4, 14))
        self.assertEqual(usage.dm_counts(self.db, NOW, "off"), (None, None, None))
        bare = connect()
        self.addCleanup(bare.close)
        self.assertEqual(usage.dm_counts(bare, NOW, "open"), (None, None, None))  # no visitor tables

    def test_replies_fit_one_message(self):
        both = frozenset(("dm", "direct"))
        self.assertEqual(usage.reply(both, name="G3-Console", dm=(2, 4, 14), direct=5),
                         "G3-Console DMs from others: 2 radios answered in 24h; 4 DMs today UTC, 14 in 7 days. "
                         "Companions heard direct by the repeater: 5 in 24h.")
        self.assertEqual(usage.reply({"dm"}, name="G3-Console", dm=(1, 1, 1)),
                         "G3-Console DMs from others: 1 radio answered in 24h; 1 DM today UTC, 1 in 7 days.")
        self.assertEqual(usage.reply({"dm"}, name="G3-Console", dm=(None, None, None)),
                         "G3-Console DMs: visitor counting is off.")
        self.assertEqual(usage.reply({"direct"}, name="G3-Console"), "Companions heard direct: not measured yet.")
        huge = usage.reply(both, name="X" * 24, dm=(10**6, 10**7, 10**8), direct=10**6)
        self.assertLessEqual(len(huge.encode()), 150)


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.shadow = Shadow(self.db, {}, clock=lambda: 1800000000)

    def test_only_the_approved_handsets_dm_question_is_answered_ahead_of_chat_and_model(self):
        asked = []

        class Model:
            def submit(self, question, headroom):
                asked.append(question)

        class Chat:
            def control(self, key, question):
                return None

            def on(self, key):
                return True

            def available(self):
                return True

            def answer(self, key, question, **kw):
                asked.append(question)

            def told(self, key, question, said):
                asked.append(said)

        counted = []

        def counts(question):
            counted.append(question)
            return "counted" if usage.asks(question) else None

        live = LiveLinkTest(self.shadow, config(), {}, Model(), Headroom, chat=Chat(), usage=counts)
        ask = lambda text: live.answer(request("LLM ASK", "dm") | {"question": text})
        self.assertEqual(ask("how many users have accessed g3-console by dm"), "counted")
        self.assertEqual(ask("how many companions have accessed the repeater directly"), "counted")
        self.assertEqual(asked, [])
        # Another radio, or the public #bot channel, never reaches it.
        self.assertIsNone(live.answer(request("LLM ASK", "dm") | {"question": "usage", "public_key": "99" * 32}))
        live.answer(request("LLM ALIVE"))
        self.assertEqual(counted[:2], ["how many users have accessed g3-console by dm",
                                       "how many companions have accessed the repeater directly"])
        self.assertEqual(len(counted), 2)


class PlatformTests(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        for ddl in VISITOR_SCHEMA:
            self.db.execute(ddl)
        self.db.execute("INSERT INTO visitor_counts VALUES(?,?,?)",
                        (time.strftime("%Y-%m-%d", time.gmtime(NOW)), "seen", 6))
        self.db.execute("INSERT INTO visitor_known VALUES('r1',?)", (NOW - 5,))

    def platform(self, latest, *, meshdiag=True, visitors="open"):
        return SimpleNamespace(db=self.db, clock=lambda: NOW, latest=latest,
                               config=SimpleNamespace(meshdiag=meshdiag, visitors=visitors,
                                                      pilot_companion_name="G3-Console"))

    def test_answers_from_the_visitor_tables_and_a_fresh_archive_reading(self):
        fresh = {"timestamp": NOW - 30, "values": {"direct_companions": 3}}
        reply = Platform.usage_reply(self.platform(fresh), "usage")
        self.assertEqual(reply, "G3-Console DMs from others: 1 radio answered in 24h; 6 DMs today UTC, 6 in 7 days. "
                                "Companions heard direct by the repeater: 3 in 24h.")
        self.assertIsNone(Platform.usage_reply(self.platform(fresh), "how busy is the mesh"))
        for stale in ({"timestamp": NOW - 1000, "values": {"direct_companions": 3}},
                      {"timestamp": NOW, "values": {"direct_companions": True}}, {}):
            self.assertEqual(Platform.usage_reply(self.platform(stale), "how many companions heard directly"),
                             "Companions heard direct: not measured yet.")
        self.assertEqual(Platform.usage_reply(self.platform(fresh, meshdiag=False), "how many companions heard directly"),
                         "Companions heard direct: not measured yet.")


if __name__ == "__main__":
    unittest.main()
