import hashlib
import hmac
from importlib.util import find_spec
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from mesh_edge.linktest_archive import ArchiveReader
from mesh_edge.linkiq import observation_fields


STATION = "11" * 32
PEER = "22" * 32
REPEATER = "ab" * 32
CHANNEL_KEY = hashlib.sha256(b"#bot").digest()[:16]
SCHEMA = """
CREATE TABLE packets(id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp REAL, type INTEGER,
  route INTEGER, length INTEGER, raw_packet TEXT, payload TEXT, forwarded_path TEXT,
  packet_hash TEXT, transmitted BOOLEAN, is_duplicate BOOLEAN);
CREATE TABLE companion_message_history(id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL,
  companion_public_key BLOB, sender_key BLOB, recipient_key BLOB, text TEXT, txt_type INTEGER,
  path_len INTEGER, packet_hash TEXT, expected_ack BLOB, sender_prefix TEXT, is_channel INTEGER);
CREATE TABLE adverts(id INTEGER PRIMARY KEY, pubkey TEXT, latitude REAL, longitude REAL,
  last_seen REAL, is_repeater INTEGER, advert_count INTEGER, route_type INTEGER);
"""


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name, "archive.db")
        self.writer = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(self.writer.close)
        self.writer.executescript(SCHEMA)
        self.db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        self.addCleanup(self.db.close)
        self.ciphertexts = {}
        self.decrypt_calls = 0
        self.reader = ArchiveReader(self.db, companion_key=STATION, users={PEER: "Tester"},
                                    approved={REPEATER: "Verified tower"}, decrypt=self.decrypt)
        self.start = self.reader.high_water()

    def decrypt(self, key, data):
        self.decrypt_calls += 1
        self.assertEqual(key, CHANNEL_KEY)
        self.assertEqual(hmac.digest(key, data[2:], "sha256")[:2], data[:2])
        return self.ciphertexts[data[2:]]

    def insert(self, table, fields):
        placeholders = ",".join("?" for _ in fields)
        return self.writer.execute(f"INSERT INTO {table} ({','.join(fields)}) VALUES ({placeholders})",
                                   tuple(fields.values())).lastrowid

    def packet(self, text="Visitor: llm ping", encoded=0, path=b"", bad_mac=False, **overrides):
        body = b"\x01\x00\x00\x00\x00" + text.encode()
        # Synthetic cipher stub. Envelope lengths, HMAC, logical digest, route
        # encoding and frame serialization match the native archive.
        ct = hashlib.sha256(body).digest()
        self.ciphertexts[ct] = body.ljust(32, b"\0")
        mac = hmac.digest(CHANNEL_KEY, ct, "sha256")[:2]
        if bad_mac:
            mac = bytes([mac[0] ^ 1, mac[1]])
        payload = hashlib.sha256(CHANNEL_KEY).digest()[:1] + mac + ct
        wire = b"\x15" + bytes([encoded]) + path + payload
        width = (encoded >> 6) + 1
        forward = [path[i:i+width].hex().upper() for i in range(0, len(path), width)] + ["DD" * width]
        params = dict(timestamp=100.0, type=5, route=1, length=len(wire),
                      raw_packet=wire.hex(), payload=payload.hex(),
                      forwarded_path=json.dumps(forward), transmitted=1, is_duplicate=0,
                      packet_hash=hashlib.sha256(b"\x05" + payload).hexdigest()[:16].upper())
        return self.insert("packets", {**params, **overrides})

    def dm(self, **overrides):
        row = dict(created_at=101.0, companion_public_key=bytes.fromhex(STATION),
                   sender_key=bytes.fromhex(PEER), recipient_key=b"", text="ping", txt_type=0,
                   path_len=0, packet_hash="7A" * 32, expected_ack=None, sender_prefix="", is_channel=0)
        return self.insert("companion_message_history", {**row, **overrides})

    def advert(self, key, infra=True, **values):
        row = dict(pubkey=key, latitude=30, longitude=-98, last_seen=98.0, is_repeater=int(infra),
                   advert_count=7, route_type=1)
        self.insert("adverts", {**row, **values})

    def test_channel_matches_same_wire_after_mac_and_forwarding_proof(self):
        self.packet()
        self.packet("Visitor: !llm PATH", 0x42, bytes.fromhex("11AA22BB"))
        _, events = self.reader.read(self.start)
        self.assertEqual([ev["event_id"] for ev in events], ["archive/channel/1", "archive/channel/2"])
        direct, relayed = [observation_fields(ev["measurement"]) for ev in events]
        self.assertEqual((direct.route, direct.hops, direct.snr), ("direct", 0, None))
        self.assertEqual((relayed.path_hashes, relayed.hops, relayed.snr), (("11aa", "22bb"), 2, None))
        self.assertEqual(events[1]["text"], "llm path")
        self.assertTrue(events[0]["public_channel"])
        self.assertNotIn("public_key", events[0])

    def test_other_channels_invalid_mac_invalid_routes_local_and_duplicate_are_ignored(self):
        self.packet(payload="00"*35)
        self.packet(bad_mac=True)
        self.packet(encoded=0xc0)
        self.packet(encoded=0x9f)
        self.packet(forwarded_path="[]")
        self.packet(encoded=1, path=b"\x01", forwarded_path='["02","DD"]')
        self.packet(is_duplicate=1)
        self.packet(transmitted=0)
        self.packet(type=2)
        self.packet(route=2)
        self.packet(raw_packet="33" * 37)
        self.packet(packet_hash="F"*16)
        self.packet(forwarded_path='[{}]')
        _, events = self.reader.read(self.start)
        self.assertEqual(events, [])
        self.assertEqual(self.decrypt_calls, 0)

    def test_only_addressed_ping_and_path_escaped_from_public_archive(self):
        self.packet("Stranger: some conversation")
        self.packet("Stranger: ping")
        self.packet("Stranger: llm help")
        self.packet("Stranger: llm ping with unrelated text")
        self.packet("<bot name>: llm ping")
        self.packet("Someone: @[<bot name>] path")
        _, events = self.reader.read(self.start)
        self.assertEqual([e["text"] for e in events], ["llm path"])
        self.assertNotIn("Stranger", json.dumps(events))

    def test_public_channel_wire_known_answer(self):
        # Generated independently with OpenSSL AES-128-ECB. On a board with
        # openHop installed this uses the shipped crypto library itself.
        payload = bytes.fromhex("ca61f4451764ee8768fc8502b3952702f8c3b0a168c4cf83fe833e4914fbd1879fa615")
        wire = bytes.fromhex("140000000000") + payload  # transport flood, no hops
        self.ciphertexts[payload[3:]] = b"\1\0\0\0\0Visitor: llm ping".ljust(32, b"\0")
        reader = ArchiveReader(self.db, decrypt=None if find_spec("openhop_core") else self.decrypt)
        self.packet(route=0, raw_packet=wire.hex(), length=len(wire), payload=payload.hex().upper(),
                    packet_hash=hashlib.sha256(b"\5" + payload).hexdigest()[:16])
        event = reader.read(self.start)[1][0]
        self.assertEqual(event["text"], "llm ping")
        self.assertEqual(event["timestamp"], 100.0)  # transmitted timestamp is 1

    def test_verified_history_projection_excludes_other_identities_and_content(self):
        self.dm(companion_public_key=bytes.fromhex("11" + "33"*31))
        self.dm(sender_key=bytes.fromhex("22" + "33"*31))
        self.dm(text="private conversation")
        self.dm(txt_type=2)
        self.dm(sender_prefix="01020304")
        self.dm(is_channel=1)
        self.dm(recipient_key=bytes.fromhex(PEER))
        self.dm(expected_ack=b"x")
        self.dm(text="REG")
        self.dm(packet_hash="0" * 16)
        self.dm(path_len=0xff, text="!LLM path")
        self.dm(path_len=0x42, text="ping")
        end, events = self.reader.read(self.start)
        self.assertEqual([e["event_id"] for e in events], ["archive/dm/11", "archive/dm/12"])
        self.assertEqual([e["sender"] for e in events], ["Tester", "Tester"])
        self.assertEqual([e["measurement"]["route"] for e in events], ["unknown", "relayed"])
        self.assertEqual(events[1]["measurement"]["hops"], 2)
        self.assertNotIn("path_hashes", events[1]["measurement"])
        self.assertTrue(events[1]["verified"])
        self.assertEqual(self.reader.read(end), (end, []))
        anonymous = ArchiveReader(self.db)
        self.assertEqual(anonymous.read(self.start)[1], [])

    def test_new_rows_only_filtered_rows_still_advance_and_no_possible_write(self):
        self.dm()
        end = self.reader.high_water()
        self.assertEqual(self.reader.read(end), (end, []))
        self.reader.batch = 1
        self.dm(text="unrelated")
        self.dm(text="path")
        next_cursor, events = self.reader.read(end)
        self.assertEqual(events, [])
        self.assertGreater(next_cursor["history"], end["history"])
        last, events = self.reader.read(next_cursor)
        self.assertEqual(events[0]["text"], "path")
        self.assertEqual(last, self.reader.high_water())
        with self.assertRaises(sqlite3.OperationalError):
            self.db.execute("DELETE FROM packets")

    def test_reset_resumes_at_fresh_end_without_replaying_replacement_rows(self):
        for _ in range(3):
            self.dm()
        old = self.reader.high_water()
        self.writer.execute("DELETE FROM companion_message_history")
        self.writer.execute("DELETE FROM sqlite_sequence WHERE name='companion_message_history'")
        self.dm()
        self.packet()
        fresh, events = self.reader.read(old)
        self.assertEqual(events, [])
        self.assertEqual(fresh, {"history": 1, "packets": 1})
        self.dm(text="path")
        event = self.reader.read(fresh)[1][0]
        self.assertEqual(event["event_id"], "archive/dm/2")
        self.assertEqual(event["measurement"]["observed_at"], event["timestamp"])

    def test_signed_catalog_existing_privacy_roster_and_lowercase_collision(self):
        self.advert(REPEATER.upper())
        self.advert("abcc"+"22"*30, infra=False)
        self.advert("33"*32)
        c = self.reader.catalog()
        self.assertTrue(c["repeaters_complete"])
        self.assertEqual(c["ambiguous_prefixes"], ["ab"])
        self.assertEqual(c["repeaters"][REPEATER], {"name": "Verified tower", "position": [30.0,-98.0],
                                                   "last_seen": 98.0, "advert_count": 7})
        self.assertEqual(c["repeaters"]["33"*32], {"last_seen": 98.0, "advert_count": 7})
        self.assertNotIn("abcc", json.dumps(c))
        self.writer.execute("UPDATE adverts SET latitude=0,advert_count=-1")
        self.assertNotIn("position", self.reader.catalog()["repeaters"][REPEATER])
        self.assertNotIn("advert_count", self.reader.catalog()["repeaters"][REPEATER])

    def test_catalog_truncation_and_invalid_or_duplicate_keys_fail_closed(self):
        self.advert("not-full")
        self.assertFalse(self.reader.catalog()["repeaters_complete"])
        self.writer.execute("DELETE FROM adverts")
        self.advert(REPEATER)
        self.advert(REPEATER)
        self.assertFalse(self.reader.catalog()["repeaters_complete"])
        self.writer.execute("DELETE FROM adverts")
        for k in range(513):
            self.advert(f"{k:064x}")
        self.assertEqual(self.reader.catalog()["repeaters"], {})

    def test_discovery_and_unknown_source_only_veto_resolution(self):
        self.advert(REPEATER, route_type=0)
        self.advert("ababcd" + "33"*29, route_type=2)
        self.advert("ab98ffff11112222", route_type=2)
        self.advert("33"*32, route_type=None)
        self.advert("44"*32, route_type=3)
        result = self.reader.catalog()
        self.assertTrue(result["repeaters_complete"])
        self.assertEqual(set(result["repeaters"]), {REPEATER, "44"*32})
        self.assertEqual(set(result["ambiguous_prefixes"]), {"ab","abab"})
        self.writer.execute("UPDATE adverts SET route_type=2,advert_count=100 WHERE pubkey=?", (REPEATER,))
        self.assertNotIn(REPEATER, self.reader.catalog()["repeaters"])


if __name__ == "__main__":
    unittest.main()
