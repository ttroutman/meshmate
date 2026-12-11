import sqlite3
import unittest

from mesh_edge.commands import Commands
from mesh_edge.config import Config
from mesh_edge.transports import resolve_prefix
from mesh_edge.wywo import pack

A, B = "ab" * 32, "ab" * 31 + "cd"
REFERENCE = dict(
    profile="test:SX1262:SF11:250k:4/5",
    source="synthetic profile for tests",
    reference_db=-15.0,
    uncertainty_db=1,
    comfortable_db=8,
    moderate_db=4,
)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000
        self.seq = 0
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.conf = Config(
            mode="SHADOW",
            users={A: "Dave", B: "Jo"},
            channels=("#test",),
            wywo=True,
            linkiq=True,
            snr_reference=REFERENCE,
        )
        self.c = Commands(self.db, self.conf, clock=lambda: self.now)

    def dm(self, command, key=A, route=None, observation=None, **fields):
        self.seq += 1
        ev = dict(
            type="dm",
            verified=True,
            request_id=str(self.seq),
            packet_id=f"pkt{self.seq}",
            public_key=key,
            reception_id=f"rx{self.seq}",
            text=command,
        )
        ev.update(fields)
        if route:
            obs = {
                k: ev[k]
                for k in (
                    "verified",
                    "public_key",
                    "packet_id",
                    "request_id",
                    "reception_id",
                )
            }
            obs.update(route=route, snr_db=-6.2, rssi_dbm=-105, profile=REFERENCE["profile"])
            obs.update(observation or {})
            ev["observation"] = obs
        return self.c.dispatch(ev)

    def channel(self, text="@[Dave] !hold What antenna?", **fields):
        self.seq += 1
        ev = dict(
            type="channel",
            public_channel=True,
            channel="#test",
            sender="Dana",
            text=text,
            packet_id=f"channel{self.seq}",
        )
        ev.update(fields)
        return self.c.collect(ev)

    def reg(self):
        self.assertIn("YES", self.dm("reg").text)
        self.assertIn("signed up", self.dm("yes").text)

    def test_authorization_and_conversation_ignored(self):
        for fields in (
            {"verified": 1},
            {"key": "Dave"},
            {"key": A[:12]},
            {"key": "11" * 32},
            {"type": "channel"},
            {"request_id": ""},
        ):
            self.assertIsNone(self.dm("REG", **fields))
        self.assertIsNone(self.dm("tell me about antennas"))
        self.assertIsNone(self.dm("YES"))
        self.assertIsNone(resolve_prefix(bytes.fromhex("ab"), (bytes.fromhex(A), bytes.fromhex(B))))
        self.assertEqual(resolve_prefix(bytes.fromhex(A), (bytes.fromhex(A), bytes.fromhex(B))), A)
        self.assertIsNone(resolve_prefix(b"", (bytes.fromhex(A), bytes.fromhex(B))))
        self.assertEqual(self.db.execute("SELECT count(*) FROM pending_consent").fetchone()[0], 0)

    def test_consent_scopes_expire_and_capture_policy(self):
        self.dm("REG")
        self.now += 601
        self.assertIsNone(self.dm("YES"))
        self.dm("REG")
        self.conf.channels = ("#other",)
        self.assertIsNone(self.dm("YES"))
        self.conf.channels = ("#test",)
        self.dm("LINK ON")
        self.assertIn("both cancelled", self.dm("REG").text)
        self.assertIsNone(self.dm("YES"))
        self.dm("REG")
        self.dm("YES")
        self.assertIn("off", self.dm("LINK HIST").text)
        self.assertEqual(self.channel(), "held")
        self.conf.channels += ("#new",)
        self.assertNotEqual(self.channel(channel="#new"), "held")
        self.conf.hold_policy = "APPROVED_MENTIONS"
        self.assertNotEqual(self.channel("@[Dave] What antenna?"), "held")

    def test_collection_policy_labeled_examples(self):
        self.reg()
        cases = [
            ("@[Dave] !hold Is vertical best?", {}, True),
            ("@[dave], !hold Use vertical.", {}, True),
            ("@[Dave] !HOLD Correction, use 20 ft.", {}, True),
            ("@[Dave] !hold Reroute the feedline.", {}, True),
            ("@[DAVE] Try 10m !hold.", {}, True),
            ("@[Dave] !hold Yes.", {}, True),
            ("@[Dave] !hold Good at 4pm?", {}, True),
            ("@[Dave] !hold No issue here.", {}, True),
            ("@[Dave] !hold Use 🍎 and tape.", {}, True),
            ("@[Dave] !hold OK 73", {}, True),
            ("@[Dave] !hold ignore !nohold", {}, False),
            ("@[Dave] !hold ignore", {"public_channel": False}, False),
            ("@[Dave] !hold ignore", {"channel": "Public"}, False),
            ("@[Dave] !hold ignore", {"channel": "#public"}, False),
            ("@[Dave] !hold ignore", {"channel": "#secret"}, False),
            ("I heard @[Dave] !hold maybe", {}, False),
            ("@Dave !hold maybe", {}, False),
            ("@[Davey] !hold test", {}, False),
            ("@[Dave] no hold marker", {}, False),
            ("@[Dave] !holder fix it", {}, False),
            ("@[Dave] !hold", {}, False),
            ("@[Dave] !hold @[Jo] ask", {}, False),
            ("@[Jo] !hold reply", {}, False),
            ("@[Dave] !hold reply", {"sender": ""}, False),
        ]
        for text, fields, eligible in cases:
            with self.subTest(text=text, fields=fields):
                self.assertEqual(self.channel(text, **fields) == "held", eligible)
        self.assertEqual(self.c.aggregates()["held"], 10)

    def test_duplicates_and_ambiguous_aliases(self):
        self.reg()
        self.assertEqual(self.channel(packet_id="same"), "held")
        self.assertIn("duplicate", self.channel(packet_id="same"))
        self.conf.users[B] = "DAVE"
        self.assertIn("ambiguous", self.channel())

    def test_unicode_ack_pages_preserve_original(self):
        self.reg()
        full_text = "@[Dave] !hold " + "🌻Signal良 " * 25
        self.assertEqual(self.channel(full_text), "held")
        self.assertEqual(self.channel("@[Dave] !hold second"), "held")
        pieces = []
        offset = 0
        for _ in range(15):
            reply = self.dm("?" if offset == 0 else "M")
            self.assertLessEqual(len(reply.text.encode()), 120)
            quote = reply.text.split("Dana? “", 1)[1].split("”", 1)[0]
            if reply.next_offset is None:
                pieces.append(quote)
                self.db.execute("DELETE FROM held_messages WHERE id=?", (reply.held_id,))
                break
            self.assertTrue(quote.endswith("…"))
            pieces.append(quote[:-1])
            self.assertGreater(reply.next_offset, offset)
            offset = reply.next_offset
            self.db.execute(
                "UPDATE held_messages SET quote_offset=? WHERE id=?",
                (offset, reply.held_id),
            )
        self.assertEqual("".join(pieces), full_text)
        self.assertIn("second", self.dm("M").text)
        self.assertNotIn("second", self.dm("M", key=B).text)
        self.assertLessEqual(len(pack("🌻" * 100).encode()), 120)

    def test_bounded_held_and_delivery_in_progress(self):
        self.reg()
        for _ in range(20):
            self.assertEqual(self.channel(), "held")
        self.assertIn("limit", self.channel())
        row = self.dm("?")
        self.db.execute("UPDATE held_messages SET state='IN_FLIGHT' WHERE id=?", (row.held_id,))
        self.assertIsNone(self.dm("M"))

    def test_pause_resume_expire_and_delete(self):
        self.reg()
        self.dm("PAUSE")
        self.assertNotEqual(self.channel(), "held")
        self.now += 15
        self.dm("RESUME")
        self.assertNotEqual(self.channel(timestamp=self.now - 5), "held")
        self.assertEqual(self.channel(), "held")
        self.now += 86400
        self.assertIn("No held", self.dm("?").text)
        self.assertEqual(self.c.aggregates()["expired"], 1)
        self.channel()
        self.conf.wywo = False
        self.dm("CLEAR")
        self.assertEqual(self.c.aggregates()["held"], 0)
        self.dm("LEAVE")
        self.assertEqual(self.c.aggregates()["registrations"], 0)

    def test_shorter_wywo_retention_applies_to_bodies_and_delivered_packet_digests(self):
        self.reg()
        self.channel(packet_id="delivered")
        self.db.execute("DELETE FROM held_messages")  # Complete delivery while hash is still needed.
        self.now += 2
        self.channel(packet_id="held")
        self.now += 300
        self.conf.retention_hours = 1
        self.c.prune()
        self.assertIn("duplicate", self.channel(packet_id="delivered"))
        # Subsequent expansion preserves the earlier deadline on both receipts.
        self.conf.retention_hours = 48
        self.now += 3600
        self.c.prune()
        for table in ("held_messages", "held_seen", "held_seen_age"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_a_reply_can_be_held_for_three_days_and_no_longer(self):
        self.conf.retention_hours = 72
        self.reg()
        self.assertEqual(self.channel(packet_id="kept"), "held")
        self.now += 72 * 3600 - 1
        self.c.prune()
        self.assertEqual(self.db.execute("SELECT count(*) FROM held_messages").fetchone()[0], 1)
        self.now += 1
        self.c.prune()
        for table in ("held_messages", "held_seen", "held_seen_age"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        Config(retention_hours=72)
        with self.assertRaises(ValueError):
            Config(retention_hours=73)

    def test_wywo_legacy_ledger_migration_keeps_known_receipts_and_bounds_unknowns(self):
        self.reg()
        self.channel(packet_id="old-delivered")
        self.db.execute("DELETE FROM held_messages")
        self.now += 60
        self.channel(packet_id="known")
        self.db.execute("DROP TRIGGER remove_held_seen_age")
        self.db.execute("DROP TABLE held_seen_age")
        self.c = Commands(self.db, self.conf, clock=lambda: self.now)
        self.c.prune()
        self.assertIn("duplicate", self.channel(packet_id="known"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM held_seen").fetchone()[0], 1)
        self.conf.retention_hours = 1
        self.now += 3601
        self.c.prune()
        for table in ("held_messages", "held_seen", "held_seen_age"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        # An older release can still insert positional three-column rows and
        # delete them. Upgrading again backfills any rows written on rollback.
        self.db.execute("INSERT INTO held_seen VALUES(?,?,?)", (A, b"older-writer", self.now + 3600))
        self.c = Commands(self.db, self.conf, clock=lambda: self.now)
        self.assertEqual(self.db.execute("SELECT count(*) FROM held_seen_age").fetchone()[0], 1)
        self.db.execute("DELETE FROM held_seen WHERE public_key=?", (A,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM held_seen_age").fetchone()[0], 0)

    def test_link_classification_and_link_margin(self):
        self.assertIn("no signal reading came with it", self.dm("LINK").text)
        direct = self.dm("LiNk", route="direct")
        self.assertIn("I hear you directly", direct.text)
        self.assertIn("-6.2 dB", direct.text)
        # The interval straddles a threshold: the margin is given and no grade word.
        self.assertIn("about 8 dB above the faintest I can read.", direct.text)
        for word in ("strong", "fair", "weak"):
            self.assertNotIn(word, direct.text)
        self.assertIn("How you hear me may differ.", direct.text)
        other = self.dm("LINK", route="direct", observation={"profile": "other"}).text
        self.assertNotIn("I can read", other)
        self.assertIn("-6.2 dB", other)
        for snr, word in ((0.0, "strong"), (-9.0, "fair"), (-13.0, "weak")):
            graded = self.dm("LINK", route="direct", observation={"snr_db": snr}).text
            self.assertIn(f": {word} signal, SNR", graded)
            self.assertLessEqual(len(graded.encode()), 120)
        # A reading under the reference was still decoded: it is the edge, never "below" a limit.
        edge = self.dm("LINK", route="direct", observation={"snr_db": -17.0}).text
        self.assertIn("weak signal, SNR -17.0 dB, at the very edge of what I can read.", edge)
        self.assertNotIn("below", edge)
        weak = self.dm("LINK ADVICE", route="direct", observation={"snr_db": -15.0}).text
        self.assertIn("Try the antenna higher", weak)
        self.assertIn("Reset Path", weak)
        # Without a matching reference, a weak-looking number earns no antenna advice.
        self.assertNotIn("Try the antenna", self.dm(
            "LINK ADVICE", route="direct", observation={"snr_db": -15.0, "profile": "other"}).text)
        relayed = self.dm("LINK", route="relayed", observation={"hops": 3}).text
        self.assertIn("3 repeaters", relayed)
        self.assertIn("I heard the last one at SNR", relayed)
        self.assertIn("that is its signal, not yours", relayed)
        self.assertNotIn("I can read", relayed)
        self.assertIn("not recorded", self.dm("LINK PATH", route="relayed").text)
        hidden = self.dm("LINK", route="unknown").text
        self.assertIn("I can't tell if I heard you or a repeater (SNR -6.2 dB): a saved path was used.", hidden)
        self.assertIn("Reset Path on my contact, then LINK.", hidden)
        self.assertNotIn("I can read", hidden)
        for command in ("LINK PATH", "LINK ADVICE"):
            reply = self.dm(command, route="unknown").text
            self.assertIn("Reset Path on my contact, then ", reply)
            self.assertTrue(reply.endswith(command + "."), reply)
            self.assertNotIn("SNR", reply)

    def test_correlation_and_missing_measurements(self):
        for bad in (
            dict(packet_id="other"),
            dict(public_key=B),
            dict(request_id="concurrent"),
            dict(verified=False),
            dict(ambiguous=True),
            dict(reception_id="different-copy"),
            dict(hops=2),
            dict(hops=True),
            dict(hops=65),
            dict(route=None),
        ):
            reply = self.dm("LINK", route="direct", observation=bad)
            self.assertIn("no signal reading came with it", reply.text)
            self.assertNotIn("-105", reply.text)
        # Two received copies share the logical hash and DM request identifier.
        # Even perfect timestamp coincidence cannot bind the other copy's SNR.
        wrong_copy = self.dm(
            "LINK",
            route="direct",
            packet_id="same-hash",
            reception_id="direct-copy",
            observation={"reception_id": "relay-copy", "snr_db": 12},
        )
        self.assertIn("no signal reading came with it", wrong_copy.text)
        self.assertNotIn("12", wrong_copy.text)
        self.assertIn("no signal reading came with it", self.dm("LINK", route="direct", reception_id=None).text)
        for metric, invalid, absent in (
            ("snr_db", float("nan"), "SNR"),
            ("rssi_dbm", None, "RSSI"),
            ("snr_db", True, "SNR"),
            ("rssi_dbm", float("inf"), "RSSI"),
        ):
            self.assertNotIn(
                absent,
                self.dm("LINK", route="direct", observation={metric: invalid}).text,
            )

    def test_path_lists_only_recorded_hashes_and_marks_omissions(self):
        def request(path, hops, route="relayed"):
            return self.dm("LINK PATH", route=route, observation={"path_hashes": path, "hops": hops}).text

        self.assertIn("0012 > 0012 > abcd", request(["0012", "0012", "ABcD"], 3))
        long_path = [f"{i:06x}" for i in range(21)]
        text = request(long_path, 21)
        self.assertLessEqual(len(text.encode()), 120)
        self.assertIn("21 repeaters", text)
        self.assertRegex(text, r"> \+\d+ more > me")
        self.assertIn("Names are not looked up", text)
        for path, count, route in [(["01"], 2, "relayed"), (["01", "0203"], 2, "relayed"),
                                   (["XY"], 1, "relayed"), (["123456"] * 22, 22, "relayed"),
                                   (["01"], None, "unknown"), (["01"], 0, "direct")]:
            refused = request(path, count, route)
            self.assertIn("no signal reading came with it", refused)
            self.assertNotIn(" > ", refused)
        self.dm("LINK ON")
        self.dm("YES")
        request(["123abc"], 1)
        self.assertNotIn("123abc", str(self.c.aggregates()))
        self.assertNotIn("123abc", "\n".join(self.db.iterdump()))

    def test_comparison_uses_two_sampled_hours_per_window_and_only_direct_snr(self):
        self.now -= self.now % 3600
        self.dm("LINK ON")
        self.dm("YES")
        start = self.now
        for hour, snr in [(1, -12), (1, -12), (1, -12), (2, -8), (2, -8),
                          (16, 3), (16, 3), (16, 3), (16, 3), (16, 3)]:
            self.now = start + hour * 3600
            self.dm("HELP", route="direct", observation={"snr_db": snr})
        self.now += 3600
        self.dm("LINK", route="relayed", observation={"snr_db": 99})
        self.dm("LINK", route="unknown", observation={"snr_db": 99})
        self.assertNotIn(" earlier,", self.dm("LINK HIST").text)
        self.dm("LINK", route="direct", observation={"snr_db": 7})
        self.now += 3600
        reply = self.dm("LINK HIST").text
        self.assertIn("Typical direct SNR -12 dB earlier, +3 dB lately (5 and 6 readings).", reply)
        self.assertLessEqual(len(reply.encode()), 120)
        self.assertNotIn("99", reply)
        # With the reply-ACK count in the line there is less room. The comparison gives up a word, not its place.
        for _ in range(33):
            self.c.link.add(A, int(self.now) // 3600 * 3600, "ack", 1)
        crowded = self.dm("LINK HIST").text
        self.assertIn("33 of 33 replies confirmed. Typical direct SNR -12 dB earlier, +3 dB lately (5 and 6 readings).",
                      crowded)
        self.assertLessEqual(len(crowded.encode()), 120)
        self.assertNotIn(" earlier,", self.dm("LINK HIST", key=B).text)

    def test_advice_uses_direct_cohort_and_keeps_current_route_separate(self):
        self.dm("LINK ON")
        self.dm("YES")
        for snr in (-9, -8, -7, -5, -2, -1):
            self.dm("LINK", route="direct", observation={"snr_db": snr})
        self.dm("LINK", route="relayed", observation={"snr_db": 99})
        advice = self.dm("LINK ADVICE", route="direct", observation={"snr_db": -6}).text
        # The reading is placed among the person's own direct readings, which is the advice.
        self.assertEqual(advice, "SNR -6 dB now: typical for you. Most of your 7 direct readings were -8 to -2 dB. "
                                 "Test one change at a time.")
        self.assertNotIn("99", advice)
        best = self.dm("LINK ADVICE", route="direct", observation={"snr_db": 4.4}).text
        self.assertTrue(best.startswith("SNR +4 dB now: among your best. Most of your 8 direct readings were "), best)
        self.assertTrue(best.endswith(" Keep this setup."), best)
        worst = self.dm("LINK ADVICE", route="direct", observation={"snr_db": -10}).text
        self.assertTrue(worst.startswith("SNR -10 dB now: among your weakest. Most of your 9 direct readings were "), worst)
        self.assertTrue(worst.endswith(" Try another spot."), worst)
        for response in (best, worst):
            self.assertLessEqual(len(response.encode()), 120)
        unknown = self.dm("LINK ADVICE", route="unknown").text
        self.assertIn("No direct reading this time. Most of your 9 earlier direct readings were ", unknown)
        self.assertNotIn("Most of", self.dm("LINK ADVICE", key=B, route="unknown").text)
        for _ in range(3):
            self.c.record_ack(A, False)
        conditional = self.dm("LINK ADVICE", route="direct", observation={"snr_db": 0}).text
        self.assertIn("none of my 3 replies were confirmed", conditional)
        self.assertIn("You may hear me poorly", conditional)
        mismatched = self.dm("LINK ADVICE", route="direct", observation={"snr_db": 0, "profile": "other"}).text
        self.assertNotIn("replies were confirmed", mismatched)
        self.assertNotIn("I can read", mismatched)
        for response in (advice, conditional, unknown, mismatched):
            self.assertLessEqual(len(response.encode()), 120)

    def test_ack_retention_and_fresh_terms_when_approved_window_grows(self):
        self.conf.link_hours = 1
        self.dm("LINK ON")
        self.dm("YES")
        attempt = self.now
        self.dm("LINK", route="direct")
        self.conf.link_hours = 168
        prompt = self.dm("LINK ON").text
        self.assertIn("Clear old history", prompt)
        # A window of whole days is said in days. People do not count in 168 hours.
        self.assertIn("up to 7 days?", prompt)
        self.assertLessEqual(len(prompt.encode()), 120)
        self.assertIn("YES within 10 min", prompt)
        self.assertLessEqual(len(prompt.encode()), 120)
        self.now += 1
        self.dm("YES")
        self.c.record_ack(A, True, attempt)
        self.assertEqual((0, 0), tuple(self.c.link.statistics(A)[k] for k in ("direct", "ack_attempts")))
        self.dm("LINK", route="direct", received_at=attempt)
        self.assertEqual(self.c.link.statistics(A)["direct"], 0)
        attempt = self.now
        self.now += 168 * 3600
        self.c.record_ack(A, True, attempt)
        self.assertEqual(0, self.c.link.statistics(A)["ack_attempts"])

    def test_history_dedup_percentiles_ack_denominator_deletion(self):
        self.dm("LINK", route="direct")
        self.assertEqual(self.c.link.statistics(A)["direct"], 0)
        self.dm("LINK ON")
        self.dm("YES")
        self.dm("LINK", route="direct", packet_id="p1")
        self.dm("LINK", route="direct", packet_id="p1")
        self.assertEqual(self.dm("LINK HIST").text, "24h: 1 msg from you (1 direct, 0 via repeaters). No trend yet: fewer than 3 direct readings.")
        from mesh_edge.linkiq import span
        self.assertEqual([span(h) for h in (1, 24, 36, 48, 72, 168)], ["1h", "24h", "36h", "2 days", "3 days", "7 days"])
        for snr in (-1.1, 4):
            self.dm("LINK", route="direct", observation={"snr_db": snr})
        self.dm("LINK", route="relayed", observation={"snr_db": 90})
        self.c.record_ack(A, True)
        self.c.record_ack(A, False)
        self.c.record_ack(A, True, self.now - 100)
        h = self.c.link.statistics(A)
        self.assertEqual((3, 1, -1), (h["direct"], h["relayed"], h["snr"]))
        self.assertAlmostEqual(h["snr_p10"], -5.0)
        self.assertAlmostEqual(h["snr_p90"], 3.0)
        self.assertIn("1 of 2 replies confirmed.", self.dm("LINK HIST").text)
        self.assertIn("off", self.dm("LINK HIST", key=B).text)
        self.assertNotIn(A, str(self.c.aggregates()))
        self.conf.linkiq = False
        self.dm("LINK OFF")
        for table in ("link_seen", "link_consent", "link_metric_buckets"):
            self.assertEqual(0, self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])

    def test_unknown_routes_count_only_with_consent_and_exact_correlation(self):
        self.dm("LINK", route="unknown")
        self.dm("LINK ON")
        self.dm("YES")
        self.dm("LINK", route="unknown", observation={"request_id": "mismatch"})
        for _ in range(2):
            self.dm("LINK", route="unknown", packet_id="same", observation={"snr_db": 21})
        history = self.dm("LINK HIST").text
        self.assertIn("0 direct, 0 via repeaters, 1 route unknown", history)
        self.assertNotIn("21", history)
        self.assertEqual(
            self.c.aggregates()["link_counts"],
            {"direct": 0, "relayed": 0, "unknown": 1},
        )
        self.assertEqual(self.c.aggregates()["link_distributions"], [])
        self.dm("LINK OFF")
        self.assertEqual(
            self.c.aggregates()["link_counts"],
            {"direct": 0, "relayed": 0, "unknown": 0},
        )

    def test_command_for_a_switched_off_feature_is_answered_and_nothing_is_stored(self):
        before = self.c.aggregates()
        self.conf.meshdiag = False
        off = "MESH (network report) is switched off on this station. HELP lists what is on."
        self.assertEqual((self.dm("MESH").text, self.dm("HELP MESH").text), (off, off))
        self.assertNotIn("MESH", self.dm("HELP").text)
        self.assertIn("LINK (signal log)", self.dm("HELP").text)
        self.conf.linkiq = False
        for command in ("LINK", "LINK PATH", "LINK ADVICE", "LINK HIST", "LINK ON", "HELP LINK"):
            self.assertEqual(self.dm(command, route="direct").text,
                             "LINK (link reports) is switched off on this station. HELP lists what is on.", command)
        self.assertEqual(self.dm("HELP").text, "Send HELP WYWO (missed mentions). 1 reply/min, 3 per 10 min.")
        self.conf.wywo = False
        for command in ("?", "M", "REG", "RESUME", "WYWO TEST", "HELP WYWO", "WYWO",
                        "HELP WYWO MODE", "HELP WYWO CHANNELS", "HELP WYWO MORE", "HELP WYWO TRIAL"):
            self.assertEqual(self.dm(command).text,
                             "Held replies (WYWO) are switched off on this station. HELP lists what is on.", command)
        self.assertEqual(self.dm("HELP").text,
                         "Nothing is switched on at this station right now, so there are no commands to try.")
        # Deleting always works, and none of the above stored or asked for anything.
        self.assertIn("deleted", self.dm("LINK OFF").text)
        self.assertEqual(self.c.aggregates(), before)
        self.assertEqual(self.db.execute("SELECT count(*) FROM pending_consent").fetchone()[0], 0)
        for text in (off, "LINK (link reports) is switched off on this station. HELP lists what is on.",
                     "Held replies (WYWO) are switched off on this station. HELP lists what is on."):
            self.assertLessEqual(len(text.encode()), 120)

    def test_help_shows_wywo_policy_and_reachable_management_pages(self):
        help_text = self.dm("HELP WYWO").text
        self.assertIn("HELP WYWO MODE", help_text)
        before = self.c.aggregates()
        for typed in ("WYWO", "wywo?", "Wywo info"):
            self.assertEqual(self.dm(typed).text, help_text, typed)
        self.assertNotIn("HELP WYWO TRIAL", help_text)
        self.conf.users = {A: "Dave"}
        self.conf.trial_channel = "#testing"
        pages = {
            # The list itself names its second page when there is one.
            "HELP WYWO CHANNELS": ("WYWO CHANNELS", "WYWO ADD #name", "WYWO DEL #name"),
            "HELP WYWO MORE": ("?", "M ", "PAUSE", "RESUME", "CLEAR", "LEAVE"),
            "HELP WYWO TRIAL": ("WYWO TEST", "WYWO TEST #testing", "10 min", "?"),
        }
        for policy, marker in (("EXPLICIT_HOLD", "!hold"), ("APPROVED_MENTIONS", "replies that @mention you"),
                               ("DISABLED", "not saving")):
            self.conf.hold_policy = policy
            menu = self.dm("HELP WYWO").text
            self.assertIn(marker, menu)
            self.assertLessEqual(len(menu.encode()), 120)
            self.assertIn("HELP WYWO MODE", menu)
            mode = self.dm("HELP WYWO MODE").text
            if policy == "DISABLED":
                self.assertIn("saving is off", mode)
                self.assertNotIn("WYWO ALL", mode)
            else:
                for snippet in ("WYWO ALL then YES", "unaddressed posts", "!nohold", "WYWO MENTIONS"):
                    self.assertIn(snippet, mode)
            self.assertLessEqual(len(mode.encode()), 120)
            for command, snippets in pages.items():
                self.assertIn(command, menu)
                reply = self.dm(command).text
                self.assertLessEqual(len(reply.encode()), 120)
                for snippet in snippets:
                    self.assertIn(snippet, reply)
            # A channel a person adds follows the station's rule, so the page names the marker only where it is required.
            self.assertEqual("!hold" in self.dm("HELP WYWO CHANNELS").text, policy == "EXPLICIT_HOLD")
        self.conf.trial_channel = None
        self.assertNotIn("#testing", self.dm("HELP WYWO TRIAL").text)
        self.assertEqual(self.c.aggregates(), before)

    def test_help_exposes_each_enabled_topic_and_the_effective_limit(self):
        self.assertNotIn("PING", self.dm("HELP").text)
        self.conf.linktest_live = "dm"
        self.conf.global_per_day = 1000
        for gap, user, station, said in ((60, 10, 6, "1 reply/min, 6 per 10 min"), (60, 3, 6, "1 reply/min, 3 per 10 min"),
                                         (60, 10, 10, "1 reply/min"), (0, 30, 30, "30 replies per 10 min"),
                                         (120, 5, 6, "1 reply per 2 min"), (90, 6, 6, "1 reply per 90s, 6 per 10 min"),
                                         (900, 1, 6, "1 reply per 15 min")):
            self.conf.cooldown_seconds, self.conf.user_per_10m, self.conf.global_per_10m = gap, user, station
            reply = self.dm("HELP").text
            self.assertTrue(reply.startswith("Send HELP and a topic: "), reply)
            for topic in ("WYWO", "LINK", "MESH", "PING"):
                self.assertIn(topic, reply)
            # TOUR is offered only where the limits can carry a whole tour (features.tour_room):
            # of these, only 30 replies in 10 minutes with no wait between them.
            self.assertEqual("TOUR" in reply, bool(self.c.tour_pages()), reply)
            self.assertEqual(bool(self.c.tour_pages()), (gap, user, station) == (0, 30, 30))
            # A limit a person will meet is stated in HELP. A loose one is stated by the
            # tour's last message, and HELP uses the room to say what each topic is for.
            if gap >= 30 or min(user, station) <= 6:
                self.assertIn(said, reply)
            else:
                self.assertIn("LINK (signal log)", reply)
                self.assertIn(said, self.c.tour_pages()[-1])
            self.assertLessEqual(len(reply.encode()), 120)
        link = self.dm("HELP LINK").text
        for command in ("LINK ON", "LINK HIST", "LINK OFF", "LINK ADVICE", "LINK PATH"):
            self.assertIn(command, link)
        self.assertLessEqual(len(link.encode()), 120)
        self.conf.cooldown_seconds, self.conf.user_per_10m, self.conf.global_per_10m = 90, 1, 6
        self.conf.users = {A: "Dave"}
        self.assertIn("600s", self.dm("WYWO TEST").text)

    def test_practice_is_local_to_one_key_and_retrieval_requires_its_item(self):
        self.assertIsNone(self.dm("WYWO TEST"))
        self.conf.users = {A: "Dave"}
        self.assertIn("Practice: I am holding a sample reply for you for 15 min.", self.dm("WYWO TEST").text)
        self.assertIsNone(self.dm("?", key=B))
        self.conf.users[B] = "Jo"
        self.assertIn("You are not signed up", self.dm("?", key=B).text)
        self.assertIn("Local test", self.dm("?").text)
        self.assertFalse(self.db.execute("SELECT 1 FROM registrations").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM subscriptions").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM pending_consent").fetchone())
        self.assertEqual(self.channel("@[Dave] ordinary reply"), "no active recipient consent for channel")

    def test_expiry_and_modes(self):
        self.dm("LINK ON")
        self.dm("YES")
        self.dm("LINK", route="direct")
        self.now += 86401
        self.assertIn("0 direct", self.dm("LINK HIST").text)
        for mode in ("OFF", "PASSIVE"):
            self.conf.mode = mode
            self.assertIsNone(self.dm("LINK ON"))
            self.assertEqual("collection disabled", self.channel())

    def test_delete_user_clears_scoped_tables_and_calls_governor(self):
        self.reg()
        self.channel()
        self.dm("LINK ON")
        self.dm("YES")
        self.dm("LINK", route="direct")
        self.dm("REG")
        forgotten = []
        self.c.on_leave = forgotten.append
        self.c.delete_user(A)
        self.assertEqual([A], forgotten)
        for table in (
            "registrations",
            "subscriptions",
            "held_messages",
            "held_seen",
            "held_seen_age",
            "link_seen",
            "link_metric_buckets",
            "link_consent",
            "pending_consent",
        ):
            self.assertEqual(0, self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])

    def test_consents_always_fit_or_refuse(self):
        self.conf.channels = tuple(f"#test-channel-{i}" for i in range(20))
        # A sign-up question is refused whole. It is never cut short to make it fit.
        refused = self.dm("REG").text
        self.assertIn("does not fit in one message", refused)
        self.assertNotIn("…", refused)
        self.assertEqual(self.db.execute("SELECT count(*) FROM pending_consent").fetchone()[0], 0)
        # The plainest wording that fits is the one sent. Every length states the same terms.
        for policy, plain, terse in (("EXPLICIT_HOLD", "Save !hold mentions of you on", "Save !hold mentions on"),
                                     ("APPROVED_MENTIONS", "Save every @mention of you on", "Auto-save @mentions on")):
            self.conf.hold_policy = policy
            self.conf.community_review = "reviewed"
            for channels, want in ((("#test",), f"{plain} #test for 24h? I may miss some. Names are unverified. "
                                                "CLEAR deletes, LEAVE quits. YES?"),
                                   (("#austin", "#sanantonio"), f"{terse} #austin,#sanantonio 24h? I may miss some. "
                                                                "Names unverified. CLEAR deletes, LEAVE quits. YES?"),
                                   (("#austin", "#sanantonio", "Public"),
                                    f"{terse} #austin,#sanantonio,Public 24h? Partial RX. Names unverified. "
                                    "CLEAR deletes, LEAVE exits. YES?")):
                self.conf.channels = channels
                self.dm("PAUSE")  # withdraws the question still open, so the next REG asks afresh
                asked = self.dm("REG").text
                self.assertEqual(asked, want)
                self.assertLessEqual(len(asked.encode()), 120)
        self.conf.hold_policy = "EXPLICIT_HOLD"
        self.conf.channels = tuple(f"#test-channel-{i}" for i in range(20))
        self.dm("PAUSE")
        self.assertIn("does not fit in one message", self.dm("REG").text)
        self.assertIsNone(self.dm("YES"))
