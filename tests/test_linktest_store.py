"""Receive-only storage regressions. Every key and observation is synthetic."""

import sqlite3
import unittest
from unittest.mock import patch

from mesh_edge.commands import Commands
from mesh_edge.config import Config
from mesh_edge.linkiq import Observation
from mesh_edge.linktest_facts import build_facts
from mesh_edge.linktest_store import HISTORY_SECONDS, INFRA_SECONDS, LinkTestStore


A = "1a" * 32
B = "1abc" + "de" * 30
NOW = 1_800_000_000


def ping(n=1, *, key=A, path=(), snr=-3, profile="fixture/profile:sf7"):
    ids = {"packet_id": f"packet-{n}", "request_id": f"req-{n}",
           "reception_id": f"rx-{n}", "public_key": key, "verified": True}
    obs = {**ids, "route": "relayed" if path else "direct", "hops": len(path),
           "profile": profile, "snr_db": snr}
    if path:
        obs["path_hashes"] = list(path)
    return {**ids, "type": "dm", "text": "LLM PING", "observation": obs}


def snapshot(**records):
    return {"repeaters": records, "ambiguous_prefixes": [], "repeaters_complete": True}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.store = LinkTestStore(self.db)

    def count(self, table):
        return self.db.execute(f"SELECT count(*) FROM linktest_{table}").fetchone()[0]

    def test_separate_consent_is_prospective_bounded_and_family_scoped(self):
        commands = Commands(self.db, Config(mode="SHADOW", linkiq=True, users={A: "Jo"}), clock=lambda: NOW)
        commands.link.enable(A, NOW)
        self.assertFalse(self.store.record_ping(ping(), NOW, now=NOW))
        self.assertTrue(self.store.opt_in(A, NOW))
        self.assertTrue(self.store.opt_in(A, NOW + 1))
        self.assertFalse(self.store.record_ping(ping(), NOW - 1, now=NOW))
        self.assertFalse(self.store.record_ping(ping(), NOW + 1, now=NOW))
        self.assertFalse(self.store.record_ping(ping(key=B), NOW, now=NOW))
        self.assertTrue(self.store.record_ping(ping(), NOW, now=NOW))
        with self.assertRaises(ValueError):
            self.store.opt_in(A[:8], NOW)
        with patch("mesh_edge.linktest_store.MAX_USERS", 1):
            with self.assertRaisesRegex(ValueError, "roster is full"):
                self.store.opt_in(B, NOW)
        # Changes to ordinary LinkIQ retention never silently extend or erase separate opt-ins.
        commands.config.link_hours = 48
        commands.link.enable(A, NOW + 1)
        self.assertEqual(len(self.store.history(A, NOW + 1)), 1)
        self.store.revoke(A)
        self.assertIsNotNone(commands.link.consent(A))
        self.assertEqual(self.count("pings"), 0)

    def test_link_off_and_leave_delete_separate_consent_even_under_load(self):
        c = Commands(self.db, Config(mode="SHADOW", users={A: "Jo"}), clock=lambda: NOW)
        for i, command in enumerate(("LINK OFF", "LEAVE"), 1):
            self.store.opt_in(A, NOW)
            self.store.record_ping(ping(i), NOW, now=NOW)
            self.assertIsNotNone(c.dispatch({**ping(i), "text": command}))
            self.assertEqual((self.count("pings"), self.count("consent")), (0, 0))
            self.assertFalse(self.store.record_ping(ping(i), NOW, now=NOW))

    def test_exact_correlation_only_and_no_unrelated_traffic(self):
        self.store.opt_in(A, NOW)
        dm = ping()
        for change in [{"verified": 1}, {"ambiguous": True}, {"type": "channel"},
                       {"public_key": A[:8]}, {"text": "PING a private sentence"},
                       {"request_id": "other"}, {"packet_id": "other"}, {"reception_id": "other"},
                       {"observation": None}, {"observation": dict(dm["observation"], verified=False)},
                       {"observation": dict(dm["observation"], route="unknown", hops=None)},
                       {"observation": dict(dm["observation"], route="relayed", hops=2)},
                       {"observation": dict(dm["observation"], route="relayed", hops=1, path_hashes=["bad!"])}]:
            with self.subTest(change=change):
                self.assertFalse(self.store.record_ping(dm | change, NOW, now=NOW))
        self.assertEqual(self.count("pings"), 0)
        self.assertEqual(self.store.history(B, NOW), [])

    def test_dedup_and_minimal_history_with_digest_profile(self):
        self.store.opt_in(A, NOW)
        self.store.merge_catalog(snapshot(**{B: {"last_seen": NOW}}), NOW)
        for n in range(5):
            event = ping(n, path=("1a",), profile="non-public-profile-label")
            event["sender"] = "private-user-alias"
            event["position"] = [14, 25]
            self.assertTrue(self.store.record_ping(event, NOW + n, now=NOW + n))
            # Duplicates can reach multiple native callbacks for the same logical ping.
            event["reception_id"] = event["observation"]["reception_id"] = "copy"
            self.assertFalse(self.store.record_ping(event, NOW + n, now=NOW + n))
        history = self.store.history(A, NOW + 5)
        self.assertEqual(len(history), 5)
        obs = Observation("relayed", 1, -9, None, "non-public-profile-label", ("1a",))
        _, lines = build_facts("ping", obs, self.store.catalog(NOW+5) | {"history": history})
        self.assertIn("WORSE", "\n".join(lines))
        # Same prefix resolves to another infrastructure identity after rotation.
        self.store.merge_catalog(snapshot(**{A: {"last_seen": NOW+6}}), NOW+6)
        _, lines = build_facts("ping", obs, self.store.catalog(NOW+6) | {"history": history})
        self.assertNotIn("WORSE", "\n".join(lines))
        dump = "\n".join(self.db.iterdump())
        for raw in ["private-user-alias", "non-public-profile-label", "LLM PING", "packet-1", "rx-1"]:
            self.assertNotIn(raw, dump)

    def test_expiry_clock_rollback_and_per_user_bound(self):
        self.store.opt_in(A, NOW - HISTORY_SECONDS)
        with patch("mesh_edge.linktest_store.MAX_PINGS", 2):
            for n in (0, 3, 2, 1, 2):
                ts = NOW + n
                self.store.record_ping(ping(n), ts, now=NOW + 3)
        self.assertEqual([r["observed_at"] for r in self.store.history(A, NOW + 3)], [NOW + 2, NOW + 3])
        self.store.prune(NOW + 2)
        self.assertEqual(self.count("pings"), 1)
        self.assertEqual(self.store.history(A, NOW + HISTORY_SECONDS + 2), [])
        self.store.prune(NOW + HISTORY_SECONDS + 2)
        self.assertEqual(self.count("pings"), 0)

    def test_catalog_ambiguities_and_sparse_cadence_never_name_a_hop(self):
        r = {"name": "Oak", "position": [10, 10], "last_seen": NOW - 10,
             "usual_gap_seconds": 1, "advert_count": 300, "user": "private"}
        self.store.merge_catalog(snapshot(**{A: r}) | {"ambiguous_prefixes": ["1a"]}, NOW)
        ctx = self.store.catalog(NOW) | {"now": NOW, "station_position": [0, 0]}
        self.assertTrue(ctx["repeaters_complete"])
        self.assertEqual(ctx["repeaters"][A], {"name": "Oak", "position": [10, 10], "last_seen": NOW - 10})
        obs = Observation("relayed", 1, -10, None, "p", ("1a",))
        ctx["history"] = [{"route": "relayed", "hops": 1, "path_hashes": ["1a"],
                           "snr_db": 4, "profile": "p"}] * 5
        shown, facts = build_facts("path", obs, ctx)
        self.assertIn("1a?", shown)
        self.assertIn("AMBIG", "\n".join(facts))
        self.assertNotIn("Oak", shown + "\n".join(facts))
        self.assertIn("usual: none", facts)
        self.assertIn("longest: none", facts)
        self.assertNotIn("STALE", "\n".join(facts))
        # Resolving a longer unique prefix is independent.
        _, facts = build_facts("path", Observation("relayed", 1, 1, None, "p", ("1a1a",)), ctx)
        self.assertIn("Oak", "\n".join(facts))
        self.assertNotIn("STALE", "\n".join(facts))

    def test_expired_infra_collision_incomplete_clock_and_capacity(self):
        older = {"name": "Birch", "last_seen": NOW - INFRA_SECONDS}
        other = {"name": "Oak", "last_seen": NOW}
        self.store.merge_catalog(snapshot(**{A: older, B: other}), NOW)
        self.assertEqual(set(self.store.catalog(NOW)["repeaters"]), {B})
        self.assertIn("1a", self.store.catalog(NOW)["ambiguous_prefixes"])
        self.store.merge_catalog(snapshot(**{A: older | {"last_seen": NOW-10}, B: other}), NOW)
        self.assertFalse(self.store.catalog(NOW - 1)["repeaters_complete"])
        self.assertIn("1a", self.store.catalog(NOW + INFRA_SECONDS - 10)["ambiguous_prefixes"])
        self.store.prune(NOW + INFRA_SECONDS - 10)
        self.assertFalse(self.store.catalog(NOW + INFRA_SECONDS - 10)["repeaters_complete"])
        self.store.prune(NOW + INFRA_SECONDS)
        self.assertEqual(self.count("repeaters"), 0)
        self.assertEqual(self.count("collisions"), 0)
        for bad in [snapshot(**{A[:4]: other}), snapshot(**{A: {"last_seen": NOW + 1}}),
                    snapshot(**{A: other}) | {"ambiguous_prefixes": [None]},
                    snapshot(**{A: other}) | {"repeaters_complete": False}]:
            self.store.merge_catalog(bad, NOW)
            self.assertFalse(self.store.catalog(NOW)["repeaters_complete"])
        with patch("mesh_edge.linktest_store.MAX_REPEATERS", 1):
            self.store.merge_catalog(snapshot(**{A: other, B: other}), NOW)
            self.assertFalse(self.store.catalog(NOW)["repeaters_complete"])

    def test_cadence_only_from_consecutive_verified_receipts(self):
        def visit(when, n, *, complete=True):
            self.store.merge_catalog(snapshot(**{A: {"name": "Oak", "last_seen": when,
                                                     "advert_count": n}})
                                     | {"repeaters_complete": complete}, when)
            return self.store.catalog(when)["repeaters"][A]

        # A large count in the first snapshot provides no observed interval.
        for i in range(5):
            self.assertNotIn("usual_gap_seconds", visit(NOW + 100*i, 1000+i))
        self.assertEqual(visit(NOW + 500, 1005)["usual_gap_seconds"], 100)
        self.assertEqual(self.count("advert_gaps"), 5)
        visit(NOW + 600, 1010)  # several adverts, exact gaps unavailable
        visit(NOW + 1000, 1011)  # gap in polling
        visit(NOW + 1100, 1012, complete=False)
        visit(NOW + 1200, 1013)
        self.assertEqual(self.count("advert_gaps"), 5)
        visit(NOW + 1300, 1014)
        self.assertEqual(self.count("advert_gaps"), 6)
        self.assertNotIn("usual_gap_seconds", visit(NOW + 1400, 1))
        self.assertEqual(self.count("advert_gaps"), 0)
        for i in range(30):
            visit(NOW + 1500 + i*100, 2 + i)
        self.assertEqual(self.count("advert_gaps"), 16)
        self.store.prune(NOW + 5000 + INFRA_SECONDS)
        self.assertEqual((self.count("advert_gaps"), self.count("advert_counts")), (0, 0))

    def test_joins_survive_restart_and_outer_batch_is_atomic(self):
        self.db.execute("BEGIN")
        self.store.opt_in(A, NOW)
        self.store.record_ping(ping(), NOW, now=NOW)
        second = LinkTestStore(self.db)
        self.assertEqual(len(second.history(A, NOW)), 1)
        self.db.rollback()
        self.assertEqual(len(second.history(A, NOW)), 0)
        self.assertFalse(second.record_ping(ping(), NOW, now=NOW))
        self.db.commit()
        with self.assertRaises(RuntimeError):
            with self.db:
                self.store.opt_in(A, NOW)
                self.store.record_ping(ping(), NOW, now=NOW)
                raise RuntimeError("discard this entire batch")
        self.assertEqual((self.count("pings"), self.count("consent")), (0, 0))
