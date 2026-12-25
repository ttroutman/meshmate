"""A reply the radio cannot take right away is answered late, not never. In memory only."""

import json
import time
import unittest
from unittest.mock import Mock, patch

from mesh_edge.commands import Commands
from mesh_edge.config import Config
from mesh_edge.governor import AIRTIME, DEFER_SECONDS, Governor, request_digest
from mesh_edge.live_help import (
    ACK_WINDOW, BUSY, FLOOD_WINDOW, FLOODS_ALL, STRAINED, LiveHelp, flood_fallback_id, flood_retry_id,
    mark_reply_flood, quote_reason,
)
from mesh_edge.pilot import PilotSession
from mesh_edge.storage import connect
from tests.test_live_commands import FloodingTransport, RequestTransport
from tests.test_live_help import CONSOLE, HANDSET

DECLINED = {"sent": False, "untransmitted": True, "reason": "declined before transmit"}


class FloodTransport(RequestTransport):
    """A station that is also asked to flood a reply, and here always refuses to."""

    def __init__(self, clock):
        super().__init__(clock)
        self.floods, self.flood_refusal = [], "receipt pending"

    def quote(self, key, text, timestamp, *, request_id, flood_fallback=False):
        if flood_fallback:
            self.floods.append((request_id, text))
            return {"learned_directed": False, "refusal": self.flood_refusal}
        return super().quote(key, text, timestamp, request_id=request_id)


class ReplyRetryTests(unittest.TestCase):
    def setUp(self):
        self.now, self.sequence = 1_800_000_000, 0
        self.clock = lambda: self.now
        self.db = connect()
        self.addCleanup(self.db.close)
        self.cfg = Config(
            mode="PILOT", live_help=True, live_commands=True, operator_approved=True,
            pilot_companion_key=CONSOLE, pilot_companion_name="Station", users={HANDSET: "Tester"},
            meshdiag=True, wywo=True, linkiq=True, channels=("#austin",),
        )
        self.cmd = Commands(self.db, self.cfg, self.clock)
        self.gov = Governor(self.db, self.cfg, self.cmd, self.clock)
        self.cmd.on_leave = self.gov.forget
        self.transport = FloodTransport(self.clock)
        self.live = LiveHelp(self.gov, self.transport, CONSOLE, mesh_summary=lambda: "Local RX 6/min.")
        self.live.arm()

    def dm(self, text, **changes):
        self.sequence += 1
        return dict(type="dm", public_key=HANDSET, recipient_key=CONSOLE, verified=True,
                    request_id=f"{self.sequence:064x}", text=text, received_at=self.now) | changes

    def busy(self, value=True):
        self.transport.overrides = {"learned_directed": False, "refusal": BUSY} if value else {}

    def rows(self):
        return self.db.execute("SELECT count(*) FROM delivery_transactions").fetchone()[0]

    def suppressed(self):
        return dict(self.db.execute("SELECT reason,n FROM suppression_counts"))

    def resume(self):
        outcome = self.live.resume()
        return outcome and outcome[1]

    def test_busy_radio_is_asked_again_and_the_command_runs_once(self):
        self.busy()
        with patch.object(self.cmd, "dispatch", wraps=self.cmd.dispatch) as dispatch:
            self.assertEqual(self.live.handle(self.dm("LINK ON")), "DEFERRED")
            self.assertIsNone(self.resume())            # not due yet
            self.now += 1
            self.assertEqual(self.resume(), "DEFERRED")   # still busy
            self.busy(False)
            self.now += 1
            self.assertEqual(self.resume(), "IN_FLIGHT")
            self.assertIsNone(self.resume())
            dispatch.assert_called_once()
        self.assertEqual(len(self.transport.quoted), 3)
        self.assertEqual(len(self.transport.handoffs), 1)
        self.assertIn("YES", self.transport.handoffs[0][1])
        self.assertEqual(self.rows(), 1)
        self.assertEqual(self.suppressed(), {})
        self.assertEqual(self.gov.retries, {"deferred": 1, "sent_after_wait": 1, "gave_up": 0})
        # The operator can see it: pilot status carries the same counts.
        self.assertEqual(self.live.status()["reply_retries"], {"deferred": 1, "sent_after_wait": 1, "gave_up": 0})
        # The consent prompt belongs to the reply that was sent.
        self.assertTrue(self.live.acknowledge(self.now))
        self.now += 3
        self.assertEqual(self.live.handle(self.dm("YES")), "IN_FLIGHT")

    def test_gives_up_when_the_window_closes_and_charges_nothing(self):
        self.busy()
        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
        decisions = []
        for _ in range(int(DEFER_SECONDS) + 2):
            self.now += 1
            decisions.append(self.resume())
        self.assertEqual(decisions.count(BUSY), 1)
        self.assertEqual([d for d in decisions if d not in ("DEFERRED", BUSY, None)], [])
        self.assertLessEqual(len(self.transport.quoted), int(DEFER_SECONDS) + 1)
        self.assertFalse(self.transport.handoffs)
        self.assertEqual(self.rows(), 0)
        self.assertEqual(self.suppressed(), {BUSY: 1})
        self.assertEqual(self.gov.retries["gave_up"], 1)
        # Nothing was sent, so the next command is not held to any spacing.
        self.busy(False)
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")

    def over_the_transmit_limit(self, value=True):
        self.transport.overrides = {"learned_directed": False, "refusal": AIRTIME} if value else {}

    def test_the_repeaters_transmit_limit_is_waited_out_like_a_busy_radio(self):
        self.over_the_transmit_limit()
        with patch.object(self.cmd, "dispatch", wraps=self.cmd.dispatch) as dispatch:
            self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
            self.now += 1
            self.assertEqual(self.resume(), "DEFERRED")   # its minute has not moved on yet
            self.over_the_transmit_limit(False)
            self.now += 1
            self.assertEqual(self.resume(), "IN_FLIGHT")
            dispatch.assert_called_once()
        self.assertEqual(len(self.transport.quoted), 3)
        self.assertEqual(len(self.transport.handoffs), 1)
        self.assertEqual(self.rows(), 1)
        self.assertEqual(self.suppressed(), {})
        self.assertEqual(self.gov.retries, {"deferred": 1, "sent_after_wait": 1, "gave_up": 0})

    def test_a_transmit_limit_that_does_not_clear_is_counted_once_and_charges_nothing(self):
        self.over_the_transmit_limit()
        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
        decisions = []
        for _ in range(int(DEFER_SECONDS) + 2):
            self.now += 1
            decisions.append(self.resume())
        self.assertEqual(decisions.count(AIRTIME), 1)
        self.assertEqual([d for d in decisions if d not in ("DEFERRED", AIRTIME, None)], [])
        self.assertFalse(self.transport.handoffs)
        self.assertEqual(self.rows(), 0)
        self.assertEqual(self.suppressed(), {AIRTIME: 1})
        self.assertEqual(self.gov.retries["gave_up"], 1)

    def strained(self, value=True):
        self.transport.overrides = {"learned_directed": False, "refusal": STRAINED} if value else {}

    def test_a_board_under_load_is_waited_out_like_a_busy_radio(self):
        # Seen on the Station G3 on 2026-12-10: free memory dipped for two seconds, the
        # guard refused in that moment, and the person's message got no answer at all.
        self.assertEqual(quote_reason({"learned_directed": False, "refusal": STRAINED}, self.cfg, self.now), STRAINED)
        self.strained()
        with patch.object(self.cmd, "dispatch", wraps=self.cmd.dispatch) as dispatch:
            self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
            self.assertIsNone(self.resume())            # not due yet
            self.now += 1
            self.assertEqual(self.resume(), "DEFERRED")   # still under load
            self.strained(False)
            self.now += 1
            self.assertEqual(self.resume(), "IN_FLIGHT")
            self.assertIsNone(self.resume())
            dispatch.assert_called_once()
        self.assertEqual(len(self.transport.quoted), 3)
        self.assertEqual(len(self.transport.handoffs), 1)
        self.assertEqual(self.rows(), 1)
        self.assertEqual(self.suppressed(), {})
        self.assertEqual(self.gov.retries, {"deferred": 1, "sent_after_wait": 1, "gave_up": 0})

    def test_a_board_that_stays_under_load_is_counted_once_and_nothing_is_sent(self):
        self.strained()
        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
        decisions = []
        for _ in range(int(DEFER_SECONDS) + 2):
            self.now += 1
            decisions.append(self.resume())
        self.assertEqual(decisions.count(STRAINED), 1)
        self.assertEqual([d for d in decisions if d not in ("DEFERRED", STRAINED, None)], [])
        self.assertFalse(self.transport.handoffs)
        self.assertEqual(self.rows(), 0)
        self.assertEqual(self.suppressed(), {STRAINED: 1})
        self.assertEqual(self.gov.retries["gave_up"], 1)

    def test_a_quote_that_was_issued_and_then_found_under_load_is_still_dropped(self):
        # The station gives one quote per request. Once it is spent there is nothing to retry.
        self.transport.overrides = {"resources_ok": False}
        self.assertEqual(self.live.handle(self.dm("MESH")), "pressure or unknown resources")
        self.assertIsNone(self.gov.deferred)
        self.assertFalse(self.transport.handoffs)
        self.assertEqual(self.suppressed(), {"pressure or unknown resources": 1})
        self.assertEqual(self.gov.retries, {"deferred": 0, "sent_after_wait": 0, "gave_up": 0})

    def test_the_stations_own_daily_airtime_budget_is_still_refused_at_once(self):
        # The same words, another limit: the worker's own rolling-day estimate. Waiting
        # 75 seconds cannot clear a day's budget, so nothing is held for it.
        self.cfg.airtime_budget_ms = 1
        self.assertEqual(self.live.handle(self.dm("MESH")), AIRTIME)
        self.assertIsNone(self.gov.deferred)
        self.assertFalse(self.transport.handoffs)
        self.assertEqual(self.suppressed(), {AIRTIME: 1})
        self.assertEqual(self.gov.retries, {"deferred": 0, "sent_after_wait": 0, "gave_up": 0})

    def test_send_declined_before_transmit_is_not_charged_and_is_tried_again(self):
        self.transport.result = dict(DECLINED)
        self.assertEqual(self.live.handle(self.dm("LINK ON")), "DEFERRED")
        self.assertEqual(self.rows(), 0)
        for table in ("live_help_receipts", "live_consent_prompts", "live_verified_handoffs"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(self.live.status()["attempts_24h"], 0)
        self.transport.result = {}
        self.now += 1
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertEqual(self.rows(), 1)
        self.assertEqual(len(self.transport.handoffs), 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM live_consent_prompts").fetchone()[0], 1)
        self.assertEqual(self.suppressed(), {})

    def test_route_learning_requotes_the_original_request_without_repeating_the_command(self):
        event = self.dm("REG")
        self.transport.overrides = {"refusal": "unknown route"}
        with patch.object(self.cmd, "dispatch", wraps=self.cmd.dispatch) as dispatch:
            self.assertEqual(self.live.handle(event), "DEFERRED")
            self.assertEqual(self.rows(), 0)
            self.assertFalse(self.transport.handoffs)
            # The reply stands by to be flooded. The station learns the route and refuses the flood.
            self.transport.overrides = {}
            self.transport.flood_refusal = "direct route available"
            self.transport.result = dict(DECLINED, reason="quote changed")
            self.now += 1
            self.assertEqual(self.resume(), "DEFERRED")
            self.assertEqual([ident for ident, _ in self.transport.floods], [flood_fallback_id(event["request_id"])])
            self.assertFalse(self.transport.handoffs)
            self.now += 1
            self.assertEqual(self.resume(), "DEFERRED")
            self.assertEqual(len(self.transport.handoffs), 1)
            self.assertEqual(self.rows(), 0)
            self.assertFalse(self.gov.ack_waits)
            self.assertEqual(self.transport.last_request, event["request_id"])
            self.transport.result = {}
            self.now += 1
            self.assertEqual(self.resume(), "IN_FLIGHT")
            self.assertEqual(self.transport.last_request, event["request_id"])
            self.assertEqual({text for _, text, _ in self.transport.quoted}, {text for _, text in self.transport.floods})
            self.assertEqual(len(self.transport.floods), 1)
            dispatch.assert_called_once()
        self.assertEqual(self.rows(), 1)
        self.assertEqual(self.live.handle(event), "duplicate request")
        self.assertTrue(self.live.acknowledge(self.now))

    def test_waiting_for_a_route_never_renews_the_original_deadline(self):
        self.transport.overrides = {"refusal": "unknown contact"}
        self.assertEqual(self.live.handle(self.dm("HELP")), "unknown contact")
        self.assertIsNone(self.gov.deferred)
        self.transport.overrides = {"refusal": "unknown route"}
        self.assertEqual(self.live.handle(self.dm("HELP")), "DEFERRED")
        self.now += DEFER_SECONDS - 1
        self.assertEqual(self.resume(), "DEFERRED")
        self.now += 1
        # The directed quote is asked once more, then the flood, and neither gets more time.
        self.assertEqual(self.resume(), "DEFERRED")
        self.assertEqual(self.resume(), "receipt pending")
        self.assertIsNone(self.gov.deferred)
        self.assertIsNone(self.gov.standby)
        self.assertEqual((len(self.transport.quoted), len(self.transport.floods)), (3, 2))
        self.assertFalse(self.transport.handoffs)
        self.assertEqual(self.rows(), 0)

    def test_send_declined_until_the_window_closes_is_counted_by_reason(self):
        self.transport.result = dict(DECLINED)
        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
        last = None
        for _ in range(int(DEFER_SECONDS) + 2):
            self.now += 1
            last = self.resume() or last
        self.assertEqual(last, "declined before transmit")
        self.assertEqual(self.rows(), 0)
        self.assertEqual(self.suppressed(), {"declined before transmit": 1})

    def test_uncertain_send_is_charged_counted_and_never_repeated(self):
        for result, label in (({"sent": False}, "transport declined send"),
                              ({"sent": False, "reason": "quote changed"}, "quote changed"),
                              ({"sent": False, "reason": "handoff unconfirmed"}, "handoff unconfirmed"),
                              ({"is_flood": True}, "handoff uncertain")):
            with self.subTest(result=result):
                self.now += 601
                self.transport.result = result
                before = len(self.transport.handoffs)
                self.assertEqual(self.live.handle(self.dm("MESH")), "UNKNOWN_DELIVERY")
                self.assertIsNone(self.gov.deferred)
                self.now += 5
                self.assertIsNone(self.resume())
                self.assertEqual(len(self.transport.handoffs), before + 1)
                self.assertEqual(self.suppressed()[label], 1)
                # The debit stands: the next command waits out the spacing it started.
                self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
                self.assertEqual(self.gov.deferred["cause"], "user cooldown")
                self.gov.drop_deferred("test")

    def test_a_command_inside_the_spacing_is_answered_when_the_spacing_ends(self):
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(self.now))
        first = self.now
        self.now = first + 2                       # two seconds after the reply, 58 s to go
        self.assertEqual(self.live.handle(self.dm("LINK HIST")), "DEFERRED")
        self.now = first + 59
        self.assertIsNone(self.resume())
        self.assertEqual(len(self.transport.quoted), 1)   # the station is asked nothing while it waits
        self.now = first + 60
        self.assertEqual(self.resume(), "IN_FLIGHT")
        created = [r[0] for r in self.db.execute("SELECT created FROM delivery_transactions ORDER BY created")]
        self.assertEqual(created, [first, first + 60])
        self.assertEqual(self.suppressed(), {})
        self.assertEqual(self.gov.retries, {"deferred": 1, "sent_after_wait": 1, "gave_up": 0})

    def test_only_the_newest_of_several_commands_inside_the_spacing_is_answered(self):
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(self.now))
        first = self.now
        for seconds, text in ((5, "LINK HIST"), (10, "HELP LINK"), (15, "HELP MESH")):
            self.now = first + seconds
            self.assertEqual(self.live.handle(self.dm(text)), "DEFERRED")
        self.now = first + 60
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertEqual(len(self.transport.handoffs), 2)
        self.assertIn("MESH =", self.transport.handoffs[1][1])
        self.assertEqual(self.suppressed(), {"superseded by a newer request": 2})

    def test_a_spacing_longer_than_the_hold_still_drops_an_early_command(self):
        self.cfg.cooldown_seconds = 120
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(self.now))
        first = self.now
        self.now = first + 30                      # 90 s to go: longer than the hold, so it is dropped
        self.assertEqual(self.live.handle(self.dm("MESH")), "user cooldown")
        self.assertIsNone(self.gov.deferred)
        self.now = first + 50                      # 70 s to go: answered when the spacing ends
        self.assertEqual(self.live.handle(self.dm("LINK HIST")), "DEFERRED")
        self.now = first + 120
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertEqual(self.suppressed(), {"user cooldown": 1})

    def test_a_stored_reply_asked_for_inside_the_spacing_is_delivered_when_it_ends(self):
        self.hold_one()
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(self.now))
        self.now += 5
        self.assertEqual(self.live.handle(self.dm("?")), "DEFERRED")
        self.assertEqual(self.db.execute("SELECT state FROM held_messages").fetchone()[0], "HELD")
        self.now += 55
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertIn("call me", self.transport.handoffs[-1][1])
        self.assertEqual(self.db.execute("SELECT state FROM held_messages").fetchone()[0], "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(self.now))
        self.assertEqual(self.cmd.aggregates()["held"], 0)

    def test_a_stored_reply_that_expired_while_its_delivery_waited_is_not_sent(self):
        self.hold_one()
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(self.now))
        self.now += 5
        self.assertEqual(self.live.handle(self.dm("?")), "DEFERRED")
        self.db.execute("UPDATE held_messages SET expires=?", (self.now + 10,))
        self.now += 55
        self.assertEqual(self.resume(), "held reply unavailable")
        self.assertFalse(any("call me" in entry[1] for entry in self.transport.handoffs))

    def test_clear_ends_a_delivery_that_was_waiting_and_its_own_confirmation_waits_instead(self):
        self.hold_one()
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(self.now))
        self.now += 5
        self.assertEqual(self.live.handle(self.dm("?")), "DEFERRED")
        self.assertEqual(self.live.handle(self.dm("CLEAR")), "DEFERRED")
        self.assertEqual(self.db.execute("SELECT count(*) FROM held_messages").fetchone()[0], 0)
        self.now += 55
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertIn("cleared", self.transport.handoffs[-1][1])
        self.assertFalse(any("call me" in entry[1] for entry in self.transport.handoffs))

    def hold_one(self):
        """One stored channel reply for the handset, with the spacing clear afterwards."""
        self.assertIn("YES", self.send("REG"))
        self.now += 61
        self.send("YES")
        self.assertEqual(self.cmd.collect(dict(
            type="channel", channel="#austin", public_channel=True, sender="Alex", public_key=HANDSET,
            recipient_key=CONSOLE, packet_id="4c" * 32, text="@[Tester] !hold call me", timestamp=self.now)), "held")
        self.now += 601

    def test_newer_request_replaces_the_waiting_reply(self):
        self.busy()
        self.assertEqual(self.live.handle(self.dm("LINK")), "DEFERRED")
        self.busy(False)
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        self.assertIsNone(self.gov.deferred)
        self.now += 2
        self.assertIsNone(self.resume())
        self.assertEqual(len(self.transport.handoffs), 1)
        self.assertIn("Local RX", self.transport.handoffs[0][1])
        self.assertEqual(self.suppressed(), {"superseded by a newer request": 1})

    def test_opt_out_kill_and_disconnect_drop_the_waiting_reply(self):
        self.busy()
        self.assertEqual(self.live.handle(self.dm("LINK HIST")), "DEFERRED")
        # LINK OFF is handled locally even when its own reply cannot be sent.
        self.assertEqual(self.live.handle(self.dm("LINK OFF"), local_only=True),
                         "superseded during request grace")
        self.assertIsNone(self.gov.deferred)

        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
        self.live.disconnected()
        self.assertIsNone(self.gov.deferred)

        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
        self.gov.kill()
        self.busy(False)
        self.now += 1
        self.assertEqual(self.resume(), "kill switch")
        self.live.arm()
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        self.assertEqual(len(self.transport.handoffs), 1)

    def test_request_armed_before_a_rearm_is_not_answered_after_it(self):
        self.busy()
        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
        self.gov.kill()
        self.live.arm()
        self.busy(False)
        self.now += 1
        self.assertEqual(self.resume(), "kill switch")
        self.assertIsNone(self.resume())
        self.assertFalse(self.transport.handoffs)

    def test_held_reply_goes_back_on_the_shelf_when_the_send_was_declined(self):
        self.assertIn("YES", self.send("REG"))
        self.now += 61
        self.send("YES")
        self.assertEqual(self.cmd.collect(dict(
            type="channel", channel="#austin", public_channel=True, sender="Alex", public_key=HANDSET,
            recipient_key=CONSOLE, packet_id="4c" * 32, text="@[Tester] !hold call me", timestamp=self.now)), "held")
        self.now += 601
        self.transport.result = dict(DECLINED)
        self.assertEqual(self.live.handle(self.dm("?")), "DEFERRED")
        self.assertEqual(self.db.execute("SELECT state FROM held_messages").fetchone()[0], "HELD")
        self.transport.result = {}
        self.now += 1
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertEqual(self.db.execute("SELECT state FROM held_messages").fetchone()[0], "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(self.now))
        self.assertEqual(self.cmd.aggregates()["held"], 0)

    def send(self, text):
        self.assertEqual(self.live.handle(self.dm(text)), "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(self.now))
        return self.transport.handoffs[-1][1]

    def test_a_lost_ack_holds_the_next_reply_for_seconds_not_minutes(self):
        self.cfg.cooldown_seconds = 0
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")      # its ACK never arrives
        self.now += 5
        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
        self.now += ACK_WINDOW - 5
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertLessEqual(ACK_WINDOW, 30)
        states = [r[0] for r in self.db.execute("SELECT state FROM delivery_transactions ORDER BY created")]
        self.assertEqual(states, ["UNKNOWN_DELIVERY", "IN_FLIGHT"])

    def test_the_ack_wait_follows_the_route_and_is_never_under_the_floor(self):
        from mesh_edge.live_help import ACK_WINDOW_MAX, ack_wait
        for quote, want in ((None, ACK_WINDOW), ({}, ACK_WINDOW), ({"timeout_ms": 3500}, ACK_WINDOW),
                            ({"timeout_ms": 27_700}, 27.7), ({"timeout_ms": 10 ** 9}, ACK_WINDOW_MAX),
                            ({"timeout_ms": float("nan")}, ACK_WINDOW), ({"timeout_ms": float("inf")}, ACK_WINDOW),
                            ({"timeout_ms": -5}, ACK_WINDOW), ({"timeout_ms": 0}, ACK_WINDOW),
                            ({"timeout_ms": True}, ACK_WINDOW), ({"timeout_ms": "30000"}, ACK_WINDOW)):
            self.assertEqual(ack_wait(quote), want, quote)
        self.cfg.cooldown_seconds = 0

        def state():
            return self.db.execute("SELECT state FROM delivery_transactions ORDER BY created DESC").fetchone()[0]

        # Six hops and more: the firmware waits longer than the ACK_WINDOW floor for this ACK, so the worker does too.
        self.transport.overrides = {"timeout_ms": 27_700}
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        tag = self.transport.handoffs[-1][2]
        self.now += 25
        self.gov.prune()
        self.assertEqual(state(), "IN_FLIGHT")
        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")   # the slot is still taken
        self.assertTrue(self.live.acknowledge(tag))
        self.assertEqual(state(), "ACKNOWLEDGED")
        self.gov.drop_deferred("test")
        # Past the route's own time the reply is unconfirmed, and the slot is free again.
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        tag = self.transport.handoffs[-1][2]
        self.now += 28
        self.gov.prune()
        self.assertEqual(state(), "UNKNOWN_DELIVERY")
        self.assertFalse(self.live.acknowledge(tag))
        # A short route keeps the ACK_WINDOW floor, whatever smaller time the station reports.
        self.transport.overrides = {"timeout_ms": 3500}
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        tag = self.transport.handoffs[-1][2]
        self.now += ACK_WINDOW - 1
        self.gov.prune()
        self.assertEqual(state(), "IN_FLIGHT")
        self.now += 2
        self.assertFalse(self.live.acknowledge(tag))
        self.assertEqual(state(), "UNKNOWN_DELIVERY")
        self.assertEqual(self.gov.ack_waits, {})

    def test_newer_request_in_its_first_second_keeps_the_held_reply_waiting(self):
        tick = [1000.0]
        session = PilotSession(self.transport, self.live)
        session.generation, session.connected = 1, True

        def advance(seconds):
            tick[0] += seconds
            self.now += seconds

        with patch("mesh_edge.pilot.time.monotonic", side_effect=lambda: tick[0]):
            self.busy()
            session.events.put_nowait((1, tick[0], self.dm("LINK")))
            session.drain()
            advance(1.0)
            session.drain()
            self.assertEqual(session.last_decision, "DEFERRED")
            advance(0.9)
            session.drain()
            self.busy(False)                                 # the radio is free again
            advance(0.05)
            session.events.put_nowait((1, tick[0], self.dm("MESH")))   # and the sender asks something else
            session.drain()
            advance(0.2)
            session.drain()
            self.assertFalse(self.transport.handoffs)        # the older reply does not jump in ahead of it
            self.assertIsNotNone(self.gov.deferred)
            advance(0.9)
            session.drain()
            self.assertEqual(session.last_decision, "IN_FLIGHT")
            self.assertFalse(session.retrying)
        self.assertEqual([entry[1] for entry in self.transport.handoffs], ["Local RX 6/min."])
        self.assertEqual(self.suppressed(), {"superseded by a newer request": 1})

    def test_a_held_reply_that_stood_aside_past_its_time_is_dropped(self):
        self.busy()
        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
        self.busy(False)
        # Nothing resumed it meanwhile, as when a newer request was still being decided.
        self.now += DEFER_SECONDS + 2
        self.assertEqual(self.resume(), BUSY)
        self.assertFalse(self.transport.handoffs)
        self.assertEqual(self.gov.retries["gave_up"], 1)
        self.assertEqual(self.suppressed(), {BUSY: 1})

    def test_a_reply_due_at_the_very_end_of_the_hold_is_still_sent_a_moment_late(self):
        self.cfg.cooldown_seconds = 120
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(self.now))
        self.now += self.cfg.cooldown_seconds - DEFER_SECONDS   # the spacing ends exactly as this one's hold does
        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
        self.now += DEFER_SECONDS + 0.5                          # the main loop gets to it half a second late
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertEqual(len(self.transport.handoffs), 2)

    def test_operator_deletion_discards_the_reply_waiting_for_that_person(self):
        self.busy()
        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
        self.cmd.delete_user("c3" * 32)                      # someone else's deletion leaves it alone
        self.assertIsNotNone(self.gov.deferred)
        self.cmd.delete_user(HANDSET)
        self.assertIsNone(self.gov.deferred)
        self.busy(False)
        self.now += 1
        self.assertIsNone(self.resume())
        self.assertFalse(self.transport.handoffs)
        self.assertEqual(self.suppressed(), {"deleted before reply": 1})
        # The revoke operation makes the same call from inside its own transaction.
        self.busy()
        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
        with self.cmd.atomic():
            self.assertFalse(self.gov.discard_reply_for("c3" * 32))
            self.assertTrue(self.gov.discard_reply_for(HANDSET))
            self.assertTrue(self.db.in_transaction)          # the caller's transaction is still its own
        self.assertIsNone(self.gov.deferred)
        self.assertEqual(self.suppressed(), {"deleted before reply": 2})
        # With no transaction open it leaves none open, so the next reply can start its own.
        self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
        self.assertFalse(self.db.in_transaction)
        self.assertTrue(self.gov.discard_reply_for(HANDSET))
        self.assertFalse(self.db.in_transaction)
        self.busy(False)
        self.assertEqual(self.live.handle(self.dm("MESH")), "IN_FLIGHT")
        self.assertEqual(self.suppressed(), {"deleted before reply": 3})

    def test_session_resumes_on_later_passes_and_reports_the_outcome(self):
        session = PilotSession(self.transport, self.live)
        session.generation, session.connected = 1, True
        self.busy()
        session.events.put_nowait((1, time.monotonic() - 1, self.dm("MESH")))
        session.drain()
        self.assertEqual(session.status()["last_decision"], "DEFERRED")
        self.assertTrue(session.retrying)
        session.drain()
        self.assertEqual(len(self.transport.quoted), 1)
        self.busy(False)
        self.now += 1
        session.drain()
        self.assertEqual(session.status()["last_decision"], "IN_FLIGHT")
        self.assertFalse(session.retrying)
        session.events.put_nowait((1, time.monotonic(), {"type": "ack", "tag": self.now}))
        session.drain()
        self.assertEqual(session.status()["last_decision"], "ACKNOWLEDGED")
        self.assertEqual(len(self.transport.handoffs), 1)

    def test_session_stops_asking_once_the_waiting_reply_is_gone(self):
        session = PilotSession(self.transport, self.live)
        session.generation, session.connected = 1, True
        self.busy()
        session.events.put_nowait((1, time.monotonic() - 1, self.dm("MESH")))
        session.drain()
        self.assertTrue(session.retrying)
        session.connected = False
        session.drain()
        self.assertIsNone(self.gov.deferred)
        self.assertFalse(session.retrying)
        self.assertEqual(self.suppressed(), {"disconnected before reply": 1})

    def test_stale_and_expired_requests_are_counted(self):
        session = PilotSession(self.transport, self.live)
        session.generation, session.connected = 1, True
        session.events.put_nowait((1, time.monotonic() - 6, self.dm("MESH")))
        session.drain()
        self.assertEqual(self.suppressed(), {"stale before handling": 1})
        self.assertFalse(self.transport.quoted)

    def test_one_failed_pass_does_not_stop_the_service(self):
        import sqlite3
        import tempfile
        from pathlib import Path

        from mesh_edge.service import serve

        class Stop(BaseException):
            pass

        platform = Mock()
        platform.config.interval = 60
        platform.pilot.drain.side_effect = [sqlite3.OperationalError("database is locked"), None, Stop]
        with tempfile.TemporaryDirectory() as folder:
            private = Path(folder) / "ipc"
            private.mkdir(mode=0o700)
            with self.assertRaises(Stop):
                serve(platform, private / "edge.sock")
        self.assertEqual(platform.pilot.drain.call_count, 3)
        self.assertEqual(platform.error, "OperationalError")
        platform.db.rollback.assert_called_once()
        platform.pilot.close.assert_called_once()


# What the station is asked for one message whose reply it floods in place of the directed
# packet, and then for the flood that follows when no receipt came.
FLOODED = [("quote", "directed"), ("quote", "flood"), ("send", "flood")]
AGAIN = [("quote", "second flood"), ("send", "second flood")]


class TwiceAtMost(unittest.TestCase):
    """A reply goes out twice at most: as a directed packet and then one flood, or as a flood in
    its place and then, to a radio six or more relays away, one more. The second transmission
    follows a first that got no receipt."""

    def setUp(self):
        self.bench()

    def bench(self):
        ReplyRetryTests.setUp(self)
        # No spacing between replies, as at the station where the far radios were measured.
        # The shipped spacing has a test of its own.
        self.cfg.dm_cooldown_seconds = 0
        self.transport = FloodingTransport(self.clock)
        # The person's radio is far away, so the station's quote for a first flood says that
        # one more may follow it. A nearer radio has a test of its own.
        self.transport.far = True
        self.live = LiveHelp(self.gov, self.transport, CONSOLE, mesh_summary=lambda: "Local RX 6/min.")
        self.live.arm()

    dm, rows, suppressed, resume = (ReplyRetryTests.dm, ReplyRetryTests.rows, ReplyRetryTests.suppressed,
                                    ReplyRetryTests.resume)

    def first(self, text="MESH", *, flooded=True, after=0, **carries):
        """One message whose reply has just gone out for the first time. Returns the message.

        flooded: the station holds no directed way back, so the reply is flooded in place of
        the directed packet, `after` seconds on. Otherwise it goes out directed, at once.
        carries: what the message carries besides its words, as the practice command carries
        its token.
        """
        self.transport.overrides = {"refusal": "unknown route"} if flooded else {}
        event = self.dm(text, **carries)
        if not flooded:
            self.assertEqual(self.live.handle(event), "IN_FLIGHT")
            return event
        self.assertEqual(self.live.handle(event), "DEFERRED")
        self.now += after
        self.assertEqual(self.resume(), "IN_FLIGHT")
        return event

    def asked(self, event):
        """What the station was asked for this message, in order: (operation, which transmission)."""
        origin = event["request_id"]
        names = {origin: "directed", flood_fallback_id(origin): "flood", flood_retry_id(origin): "second flood"}
        calls = [call for call in self.transport.asked if call[1] in names]
        # Only what is asked under one of the two flood ids is asked as a flood.
        self.assertEqual([flooded for _, _, flooded in calls], [ident != origin for _, ident, _ in calls])
        return [(operation, names[ident]) for operation, ident, _ in calls]

    def states(self):
        return [row[0] for row in self.db.execute("SELECT state FROM delivery_transactions ORDER BY created")]

    def floods(self):
        """How many floods the worker counts against the station's limit for ten minutes."""
        row = self.db.execute("SELECT value FROM settings WHERE key='reply_floods'").fetchone()
        return sum(self.now - at < FLOOD_WINDOW for at, _ in json.loads(row[0])) if row else 0

    def trials(self):
        """The practice trials that are open, each as its whole record: whose it is, the request
        that opened it, its token, and the ten minutes from the message in which it can be used."""
        return [tuple(row) for row in self.db.execute("SELECT * FROM channel_trial_grants")]

    def nothing_follows(self, seconds=3 * int(DEFER_SECONDS)):
        """However long it is left, and whichever receipt turns up after its time, the station
        is asked for nothing more."""
        asked, handed = len(self.transport.asked), len(self.transport.handoffs)
        for _ in range(seconds):
            self.now += 1
            self.gov.prune()
            self.assertIsNone(self.resume())
        for index in range(handed):
            self.assertFalse(self.live.acknowledge(self.transport.tag(index)))
            self.assertIsNone(self.resume())
        self.assertEqual((len(self.transport.asked), len(self.transport.handoffs)), (asked, handed))
        self.assertIsNone(self.gov.standby)
        self.assertIsNone(self.gov.deferred)

    def test_a_directed_reply_without_a_receipt_is_flooded_once_and_nothing_follows_that_flood(self):
        # As it was before a reply could be flooded first: the flood that follows a directed
        # reply is the reply's second transmission, and its last.
        event = self.first(flooded=False)
        self.now += ACK_WINDOW - 1
        self.assertIsNone(self.resume())                # the receipt still has a second to come
        self.now += 1
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertEqual(self.asked(event), [("quote", "directed"), ("send", "directed"),
                                             ("quote", "flood"), ("send", "flood")])
        (_, words, stamp, _), (_, again, same, _) = self.transport.handoffs
        self.assertEqual((again, same), (words, stamp))
        # Nothing stands by behind that flood, and nothing is held for another try.
        self.assertIsNone(self.gov.standby)
        self.assertIsNone(self.gov.deferred)
        self.nothing_follows()
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        self.assertEqual((self.rows(), self.floods()), (2, 1))
        self.assertEqual(self.suppressed(), {})

    def test_a_reply_flooded_in_place_of_the_directed_packet_is_flooded_once_more_and_never_a_third_time(self):
        event = self.first(after=1)
        first, origin = self.transport.tag(), event["request_id"]
        self.assertEqual(self.asked(event), FLOODED)
        # The same reply stands by, as the second flood, until the first one's receipt time is up.
        self.now += ACK_WINDOW - 1
        self.assertIsNone(self.resume())
        self.assertEqual(self.states(), ["IN_FLIGHT"])
        self.now += 1
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertEqual(self.asked(event), FLOODED + AGAIN)
        # The same words with the same timestamp, as a companion radio sends a message again.
        (_, words, stamp, _), (_, again, same, _) = self.transport.handoffs
        self.assertEqual((again, same), (words, stamp))
        # Each flood is a reply in the ledger under its own request, with its own receipt, and
        # each counts against the station's floods.
        ledger = self.db.execute("""SELECT t.request,t.state,r.ack_tag FROM delivery_transactions t
                                    JOIN live_help_receipts r USING(token) ORDER BY t.created""")
        self.assertEqual([tuple(row) for row in ledger], [
            (request_digest(HANDSET, flood_fallback_id(origin)), "UNKNOWN_DELIVERY", first),
            (request_digest(HANDSET, flood_retry_id(origin)), "IN_FLIGHT", self.transport.tag())])
        self.assertEqual((self.floods(), self.gov.reply_budget()["used"]), (2, 2))
        # It is the second transmission: nothing stands by behind it, and nothing is held.
        self.assertIsNone(self.gov.standby)
        self.assertIsNone(self.gov.deferred)
        self.assertEqual(self.live.handle(event), "duplicate request")
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED + AGAIN)
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        self.assertEqual(self.suppressed(), {})


    def test_a_reply_flooded_first_is_flooded_once_more_only_when_the_stations_quote_says_so(self):
        # The station keeps a second flood only for a radio six or more relays away, and says
        # so in its quote for the first flood (flood_again). Without exactly that the worker
        # keeps none, and the reply goes out once, as it did before a flood could be repeated.
        for said, kept in ((True, True), (None, False), (False, False), (1, False), ("true", False)):
            with self.subTest(flood_again=said):
                self.bench()
                self.transport.far = False
                self.transport.flood = {} if said is None else {"flood_again": said}
                event = self.first(after=1)
                self.assertEqual(self.gov.standby is not None, kept)
                self.now += ACK_WINDOW
                self.assertEqual(self.resume(), "IN_FLIGHT" if kept else None)
                # The station says it with every flood quote here, the second one's too: the
                # worker still keeps nothing behind a second transmission.
                self.nothing_follows()
                self.assertEqual(self.asked(event), FLOODED + (AGAIN if kept else []))
                self.assertEqual((self.rows(), self.floods()), (2, 2) if kept else (1, 1))

    def test_a_receipt_in_time_for_either_flood_confirms_the_reply_and_ends_it(self):
        # For the first flood: what stood by to follow it is dropped.
        event = self.first(after=1)
        self.assertEqual(self.gov.standby["event"]["request_id"], flood_retry_id(event["request_id"]))
        self.now += ACK_WINDOW - 1
        self.assertTrue(self.live.acknowledge(self.transport.tag()))
        self.assertIsNone(self.gov.standby)
        self.nothing_follows()
        self.assertEqual((self.asked(event), self.states()), (FLOODED, ["ACKNOWLEDGED"]))
        # For the second flood: the reply is confirmed by the copy that arrived.
        self.now += 601
        event = self.first(after=1)
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.now += ACK_WINDOW - 1
        self.assertTrue(self.live.acknowledge(self.transport.tag()))
        self.assertEqual(self.live.status()["last_delivery_state"], "ACKNOWLEDGED")
        self.nothing_follows()
        self.assertEqual((self.asked(event), self.states()),
                         (FLOODED + AGAIN, ["ACKNOWLEDGED", "UNKNOWN_DELIVERY", "ACKNOWLEDGED"]))
        # A receipt that comes while the first flood is still being handed over: nothing is kept to follow it.
        self.now += 601
        self.transport.overrides = {"refusal": "unknown route"}
        self.transport.on_send = lambda: self.assertTrue(self.live.acknowledge(self.transport.tag()))
        event = self.dm("MESH")
        self.assertEqual(self.live.handle(event), "DEFERRED")
        self.assertEqual(self.resume(), "ACKNOWLEDGED")
        self.transport.on_send = None
        self.assertIsNone(self.gov.standby)
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED)

    def test_a_late_receipt_for_the_first_flood_withdraws_the_second_and_confirms_nothing(self):
        # While the second flood stands by: the time was up at that moment, and the main loop
        # had not got to it.
        event = self.first(after=1)
        first = self.transport.tag()
        self.now += ACK_WINDOW
        self.assertFalse(self.live.acknowledge(first))
        self.assertIsNone(self.gov.standby)
        self.nothing_follows()
        self.assertEqual((self.asked(event), self.states()), (FLOODED, ["UNKNOWN_DELIVERY"]))
        # While it waits in the deferred slot, for the station. (It never waits there for the
        # spacing between replies: test_at_the_shipped_spacing_...)
        self.now += 601
        event = self.first(after=1)
        first = self.transport.tag()
        self.transport.refusals = ["receipt pending"]
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "DEFERRED")
        self.assertEqual((self.gov.deferred["cause"], self.gov.deferred["event"]["request_id"]),
                         ("receipt pending", flood_retry_id(event["request_id"])))
        self.now += 2
        self.assertFalse(self.live.acknowledge(first))
        self.assertIsNone(self.gov.deferred)
        self.nothing_follows()
        self.assertNotIn(("send", "second flood"), self.asked(event))
        # What was settled without a receipt stays so: nothing is confirmed after the fact.
        self.assertEqual(self.states()[-1], "UNKNOWN_DELIVERY")
        self.assertEqual(self.rows(), 2)

    def test_a_receipt_for_another_reply_withdraws_nothing(self):
        # Two earlier replies: one that was acknowledged, and one that went out directed and
        # then as a flood without a receipt for either.
        self.assertEqual(self.live.handle(self.dm("HELP")), "IN_FLIGHT")
        self.assertTrue(self.live.acknowledge(self.transport.tag()))
        self.now += 601
        self.first(flooded=False)
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "IN_FLIGHT")
        earlier = [self.transport.tag(index) for index in range(3)]
        self.now += 601
        event = self.first(after=1)
        self.now += ACK_WINDOW
        # A late receipt for each of them, and one with a tag that no reply here has.
        for tag in (*earlier, self.transport.tag() + 1):
            self.assertFalse(self.live.acknowledge(tag))
        self.assertEqual(self.gov.standby["event"]["request_id"], flood_retry_id(event["request_id"]))
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertEqual(self.asked(event), FLOODED + AGAIN)
        self.assertEqual(self.states(), ["ACKNOWLEDGED", "UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY",
                                         "IN_FLIGHT"])

    def test_a_newer_message_a_disconnect_and_the_stop_switch_each_end_the_second_flood(self):
        # A newer message: its reply is the one the person is waiting for now.
        event = self.first(after=1)
        self.transport.overrides = {}
        self.now += 2
        self.assertEqual(self.live.handle(self.dm("HELP")), "DEFERRED")     # behind the flood still in flight
        self.assertIsNone(self.gov.standby)
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertIn("Send HELP and a topic", self.transport.handoffs[-1][1])
        self.assertTrue(self.live.acknowledge(self.transport.tag()))
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED)
        # A disconnect: the station's opportunities ended with the connection.
        self.now += 601
        event = self.first(after=1)
        self.live.disconnected()
        self.assertIsNone(self.gov.standby)
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED)
        # The stop switch, and arming again: what stood by under the earlier arming is not sent.
        self.now += 601
        event = self.first(after=1)
        self.gov.kill()
        self.live.arm()
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "kill switch")
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED)
        # Stopped and armed again while the first flood was being handed over: nothing is kept.
        self.now += 601
        self.transport.on_send = lambda: (self.gov.kill(), self.live.arm())
        event = self.first(after=1)
        self.transport.on_send = None
        self.assertIsNone(self.gov.standby)
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED)
        self.assertEqual(self.suppressed(), {"kill switch": 1})

    def test_deleting_what_is_kept_about_a_person_ends_their_second_flood_and_nobody_elses(self):
        # Nothing still waiting to be said to a person is said after their data is gone.
        event = self.first(after=1)
        self.gov.discard_reply_for("c3" * 32)
        self.assertIsNotNone(self.gov.standby)
        self.gov.discard_reply_for(HANDSET)
        self.assertIsNone(self.gov.standby)
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED)
        # The same while the station is putting the second flood off.
        self.now += 601
        event = self.first(after=1)
        self.transport.refusals = ["receipt pending"]
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "DEFERRED")
        self.assertTrue(self.gov.discard_reply_for(HANDSET))
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED + [("quote", "second flood")])
        self.assertEqual(self.suppressed(), {"deleted before reply": 1})

    def test_no_second_flood_is_kept_that_would_be_due_after_the_hold(self):
        # When the first flood went out, in seconds after the message. The receipt wait the
        # station quoted for it, or None for the worker's own ten seconds. Whether a second is kept.
        for handed, wait_ms, kept in ((65, None, True), (66, None, False), (1, 74_000, True), (1, 75_000, False)):
            with self.subTest(handed=handed, wait_ms=wait_ms):
                self.now += 601
                self.transport.flood = {"timeout_ms": wait_ms} if wait_ms else {}
                event = self.first(after=handed)
                arrived = event["received_at"]
                self.assertEqual(self.gov.standby is not None, kept)
                self.now = arrived + DEFER_SECONDS - 1
                self.assertIsNone(self.resume())
                # One that is kept is due at the latest when the hold ends, and is still sent then.
                self.now = arrived + DEFER_SECONDS
                self.assertEqual(self.resume(), "IN_FLIGHT" if kept else None)
                self.nothing_follows()
                self.assertEqual(self.asked(event), FLOODED + AGAIN if kept else FLOODED)
        self.assertEqual(self.suppressed(), {})

    def test_a_second_flood_the_main_loop_could_not_get_to_before_the_hold_ended_is_dropped(self):
        event = self.first(after=1)
        # Due eleven seconds after the message. Nothing asked for it until the hold was over.
        self.now = event["received_at"] + DEFER_SECONDS + 2
        self.assertEqual(self.resume(), "flood fallback expired")
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED)
        self.assertEqual((self.suppressed(), self.gov.retries["gave_up"]), ({"flood fallback expired": 1}, 1))

    def test_no_second_flood_is_kept_or_sent_once_the_floods_for_ten_minutes_are_used(self):
        def others(count):
            with self.db:
                for n in range(count):
                    mark_reply_flood(self.db, self.now, f"another reply {n}")

        # Eleven floods by others: the first flood is the twelfth and last, and none is kept to follow it.
        others(FLOODS_ALL - 1)
        event = self.first(after=1)
        self.assertEqual(self.floods(), FLOODS_ALL)
        self.assertIsNone(self.gov.standby)
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED)
        # The count fills while the second flood stands by: it is dropped, and the station is not asked.
        self.now += FLOOD_WINDOW
        others(FLOODS_ALL - 2)
        event = self.first(after=1)
        self.assertIsNotNone(self.gov.standby)
        others(1)
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "command cooldown")
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED)
        self.assertEqual(self.suppressed(), {"command cooldown": 1})

    def test_a_second_flood_the_station_refuses_is_counted_once_and_never_asked_for_again(self):
        # The radio has had its floods for now, or the opportunity is gone. The third is never
        # the station's answer to a second flood, and if it were: no directed packet follows a flood.
        for refusal in ("flood fallback unavailable", "authenticated command consumed or expired",
                        "direct route available"):
            with self.subTest(refusal=refusal):
                self.now += 601
                event = self.first(after=1)
                self.transport.refusals = [refusal]
                self.now += ACK_WINDOW
                self.assertEqual(self.resume(), refusal)
                self.nothing_follows()
                self.assertEqual(self.asked(event), FLOODED + [("quote", "second flood")])
                self.assertEqual(self.suppressed()[refusal], 1)
        # Nothing was charged for a flood that did not go out.
        self.assertEqual(self.rows(), 3)

    def test_a_second_flood_whose_receipt_could_not_be_told_from_the_first_floods_is_not_sent(self):
        # The station gives the second transmission of a reply the next attempt number, and so a
        # receipt tag of its own. A quote that names the first flood's tag again is not used.
        event = self.first(after=1)
        self.transport.tags -= 1
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "ambiguous ACK tag")
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED + [("quote", "second flood")])
        self.assertEqual((self.rows(), self.floods()), (1, 1))

    def test_a_second_flood_a_busy_radio_keeps_back_is_asked_for_until_the_hold_ends_and_then_dropped(self):
        event = self.first(after=1)
        arrived = event["received_at"]
        self.transport.refusals = [BUSY] * 200
        decisions = []
        for second in range(1 + ACK_WINDOW, 2 * int(DEFER_SECONDS)):
            self.now = arrived + second
            decisions.append((second, self.resume()))
        # Asked for once a second from the end of the receipt wait to the end of the hold, 75 s
        # after the message. Then it is counted as dropped, and the station is asked no more.
        tried = [(second, decision) for second, decision in decisions if decision is not None]
        self.assertEqual(tried, [(second, "DEFERRED") for second in range(11, 75)] + [(75, BUSY)])
        self.assertEqual(self.asked(event), FLOODED + [("quote", "second flood")] * 65)
        self.assertEqual((self.suppressed(), self.gov.retries["gave_up"]), ({BUSY: 1}, 1))
        self.assertEqual((self.rows(), self.floods()), (1, 1))
        self.transport.refusals = []
        self.nothing_follows()
        self.assertEqual(len(self.transport.handoffs), 1)

    def test_at_the_shipped_spacing_a_directed_replys_flood_waits_and_a_second_flood_is_not_kept(self):
        self.cfg.dm_cooldown_seconds = None
        self.assertEqual(self.cfg.effective_dm_cooldown, 60)      # as shipped: a minute between replies to one radio
        # The flood that follows a directed reply waits out the spacing, as it always did. When
        # the reply first went out and when its flood goes out, in seconds after the message.
        # The hold ends 75 s after the message, and nothing is sent later.
        for first, second in ((1, 61), (15, 75), (16, None), (20, None)):
            with self.subTest(flooded=False, first=first):
                self.now += 601
                # Kept back a moment before it first goes out, by a busy radio.
                self.transport.overrides = {"learned_directed": False, "refusal": BUSY}
                event = self.dm("MESH")
                arrived = self.now
                self.assertEqual(self.live.handle(event), "DEFERRED")
                self.transport.overrides = {}
                self.now = arrived + first
                self.assertEqual(self.resume(), "IN_FLIGHT")
                # No receipt. The flood that follows is one more reply to this radio inside the minute.
                self.now = arrived + first + ACK_WINDOW
                if second is None:
                    self.assertEqual(self.resume(), "user cooldown")
                else:
                    self.assertEqual(self.resume(), "DEFERRED")
                    asked = len(self.transport.asked)
                    self.now = arrived + second - 1
                    self.assertIsNone(self.resume())
                    self.assertEqual(len(self.transport.asked), asked)    # the station is asked nothing meanwhile
                    self.now = arrived + second
                    self.assertEqual(self.resume(), "IN_FLIGHT")
                created = [row[0] - arrived for row in self.db.execute(
                    "SELECT created FROM delivery_transactions WHERE created>=? ORDER BY created", (arrived,))]
                self.assertEqual(created, [first] if second is None else [first, second])
                self.nothing_follows()
        self.assertEqual(self.suppressed(), {"user cooldown": 2})
        # A reply that was flooded first gets no second flood here. Its time would come inside
        # the minute, and a flood kept back for the spacing would hold the one place in which
        # a reply can wait, and every visitor's reply behind it, for the rest of that minute.
        for first in (1, 15, 20):
            with self.subTest(flooded=True, first=first):
                self.now += 601
                # Kept back a moment before it first goes out, until the station lets the flood go.
                self.transport.overrides = {"refusal": "unknown route"}
                event = self.dm("MESH")
                arrived = self.now
                self.assertEqual(self.live.handle(event), "DEFERRED")
                self.now = arrived + first
                self.assertEqual(self.resume(), "IN_FLIGHT")
                # Nothing stands by behind the flood.
                self.assertIsNone(self.gov.standby)
                self.assertIsNone(self.gov.deferred)
                self.nothing_follows()
                self.assertEqual(self.asked(event), FLOODED)
                created = [row[0] - arrived for row in self.db.execute(
                    "SELECT created FROM delivery_transactions WHERE created>=? ORDER BY created", (arrived,))]
                self.assertEqual(created, [first])
        # And nothing is counted as refused for a flood that was never due.
        self.assertEqual(self.suppressed(), {"user cooldown": 2})

    def test_a_second_flood_is_kept_when_the_spacing_has_run_out_by_its_time(self):
        # The receipt wait here is ACK_WINDOW. A spacing that ends with it, or before it, is no
        # obstacle. One that ends a second later is.
        for spacing, kept in ((0, True), (ACK_WINDOW - 1, True), (ACK_WINDOW, True), (ACK_WINDOW + 1, False)):
            with self.subTest(spacing=spacing):
                self.now += 601
                self.cfg.dm_cooldown_seconds = spacing
                event = self.first(after=1)
                self.assertEqual(self.gov.standby is not None, kept)
                self.now += ACK_WINDOW
                self.assertEqual(self.resume(), "IN_FLIGHT" if kept else None)
                self.assertEqual(self.asked(event), FLOODED + AGAIN if kept else FLOODED)
                self.nothing_follows()
        self.assertEqual(self.suppressed(), {})

    def test_a_second_flood_the_spacing_stops_at_its_time_is_dropped_and_never_parked(self):
        # The operator lengthens the spacing while the second flood stands by.
        event = self.first(after=1)
        self.assertIsNotNone(self.gov.standby)
        self.cfg.dm_cooldown_seconds = 60
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "user cooldown")
        self.assertIsNone(self.gov.standby)
        self.assertIsNone(self.gov.deferred)
        self.nothing_follows()
        self.assertEqual((self.asked(event), self.suppressed()), (FLOODED, {"user cooldown": 1}))

    def test_a_second_flood_the_station_put_off_is_dropped_as_well_once_the_spacing_stops_it(self):
        # It is already waiting in the deferred slot, for the station to be ready for it, when
        # the operator sets a spacing. On its next try it is dropped all the same. It does not
        # stay in that slot for the spacing, where every other reply would wait behind it.
        event = self.first(after=1)
        self.transport.refusals = ["receipt pending"]
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "DEFERRED")
        self.assertEqual(self.gov.deferred["cause"], "receipt pending")
        # As the service applies a change: a new configuration in place of the old one.
        self.cfg = self.gov.config = self.cfg.updated({"dm_cooldown_seconds": 60})
        self.now += 1
        self.assertEqual(self.resume(), "user cooldown")
        self.assertIsNone(self.gov.standby)
        self.assertIsNone(self.gov.deferred)
        self.nothing_follows()
        # The station was asked for it once, before the change, and never handed it.
        self.assertEqual(self.asked(event), FLOODED + [("quote", "second flood")])
        self.assertEqual((self.suppressed(), self.rows(), self.floods()), ({"user cooldown": 1}, 1, 1))
        self.assertEqual(self.gov.retries["sent_after_wait"], 0)

    def test_a_second_flood_that_was_never_kept_is_counted_nowhere_and_one_the_spacing_stops_is_counted_once(self):
        nothing = {"deferred": 0, "sent_after_wait": 0, "gave_up": 0}
        # At the shipped spacing none is kept. There is nothing to refuse when its time would
        # have come, so the operator's counts show one reply, flooded once, and no refusal.
        self.cfg.dm_cooldown_seconds = None
        event = self.first(after=1)
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED)
        self.assertEqual((self.suppressed(), self.gov.retries, self.live.status()["reply_retries"]),
                         ({}, nothing, nothing))
        self.assertEqual((self.rows(), self.floods(), self.gov.reply_budget()["used"]), (1, 1, 1))
        # With no spacing one is kept. The operator sets a minute between replies while it
        # stands by, and the spacing stops it at its time. That is one refusal, counted once
        # under the spacing's own name. It was not held for another try, so it is none of the
        # replies that waited. Nothing was charged for it, and it is none of the station's floods.
        self.bench()
        event = self.first(after=1)
        self.assertIsNotNone(self.gov.standby)
        self.cfg.dm_cooldown_seconds = 60
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "user cooldown")
        self.assertEqual(self.suppressed(), {"user cooldown": 1})
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED)
        self.assertEqual((self.suppressed(), self.gov.retries, self.live.status()["reply_retries"]),
                         ({"user cooldown": 1}, nothing, nothing))
        self.assertEqual((self.rows(), self.floods(), self.gov.reply_budget()["used"]), (1, 1, 1))

    def test_the_spacing_is_set_against_the_moment_the_second_flood_would_be_due(self):
        # The second flood would be due when the first one's receipt wait ends: the wait the
        # station quoted, counted from the handoff. The spacing runs from the moment the first
        # flood was put in the ledger, just before the handoff. One is kept only where the
        # spacing is over by then, and whatever is kept goes out at that moment.
        # The spacing (None: as shipped). The wait the station quotes, in ms (None: the
        # worker's own ten seconds). The seconds the radio took to take the flood. Whether a
        # second flood is kept.
        cases = ((30, 30_000, 0, True), (30, 29_000, 0, False), (30, 29_000, 1, True),
                 (ACK_WINDOW + 2, None, 2, True), (ACK_WINDOW + 3, None, 2, False),
                 # The longest wait the station quotes by distance is 45 s (FLOOD_WAIT_MAX_MS in
                 # deploy/live/pilot_requests.py), so with the shipped minute none is kept. One
                 # would be kept only for a radio whose own flood time is a minute or more.
                 (None, 45_000, 0, False), (None, 59_000, 0, False), (None, 60_000, 0, True))
        for spacing, wait_ms, took, kept in cases:
            with self.subTest(spacing=spacing, wait_ms=wait_ms, took=took):
                self.now += 601
                self.cfg.dm_cooldown_seconds = spacing
                self.transport.flood = {"timeout_ms": wait_ms} if wait_ms else {}
                self.transport.on_send = lambda: setattr(self, "now", self.now + took)
                event = self.first(after=1)
                self.transport.on_send = None
                handed, wait = self.now, wait_ms // 1000 if wait_ms else ACK_WINDOW
                self.assertEqual(self.gov.standby is not None, kept)
                self.assertIsNone(self.gov.deferred)
                self.now = handed + wait - 1
                self.assertIsNone(self.resume())
                self.now = handed + wait
                self.assertEqual(self.resume(), "IN_FLIGHT" if kept else None)
                self.assertEqual(self.asked(event), FLOODED + AGAIN if kept else FLOODED)
                self.nothing_follows()
        self.assertEqual(self.suppressed(), {})

    def test_the_answer_to_a_yes_goes_out_inside_the_spacing_and_gets_a_second_flood_only_where_no_spacing_runs(self):
        # The answer to a YES is the one reply that is not held to the spacing between replies
        # (send_live_help): the question asked for it, and people answer inside the minute.
        # Its second flood is decided like every other one: where the spacing between replies
        # is still running when it would be due, none is kept. Nothing would hold that flood
        # back, but it would be one more of the person's replies in ten minutes for the same
        # words, and with the shipped three the person's next message would get none.
        for spacing in (None, 3600, 0):                 # as shipped, an hour, none
            for receipt in (True, False):               # whether the question's receipt came
                with self.subTest(spacing=spacing, receipt=receipt):
                    self.bench()
                    self.cfg.dm_cooldown_seconds = spacing
                    question = self.first("REG", after=1)
                    self.assertIn("YES?", self.transport.handoffs[-1][1])
                    # The question is an ordinary reply. Its own second flood stands by only
                    # where no spacing runs, and its receipt or the person's next message ends it.
                    self.assertEqual(self.gov.standby is not None, spacing == 0)
                    if receipt:
                        self.now += ACK_WINDOW - 5
                        self.assertTrue(self.live.acknowledge(self.transport.tag()))
                        self.now += 1
                    else:
                        self.now += ACK_WINDOW + 2
                    # The answer is flooded in place of the directed packet as well, seconds
                    # after the question and far inside the spacing.
                    answer = self.first("YES", after=1)
                    words = self.transport.handoffs[-1][1]
                    self.assertIn("You are signed up." if receipt else "Your YES came before", words)
                    if spacing == 0:
                        self.assertEqual(self.gov.standby["event"]["request_id"], flood_retry_id(answer["request_id"]))
                        self.now += ACK_WINDOW - 1
                        self.assertIsNone(self.resume())
                        self.now += 1
                        self.assertEqual(self.resume(), "IN_FLIGHT")
                        self.assertEqual(self.transport.handoffs[-1][1], words)
                    else:
                        # None stands by, and none is asked for at its time or later.
                        self.assertIsNone(self.gov.standby)
                    self.nothing_follows()
                    self.assertEqual(self.asked(answer), FLOODED + AGAIN if spacing == 0 else FLOODED)
                    self.assertEqual((self.asked(question), self.rows()), (FLOODED, 3 if spacing == 0 else 2))
                    self.assertEqual(self.suppressed(), {})
        # A YES that answers no question gets an ordinary reply, and with the shipped spacing
        # no second flood is kept for that one either.
        self.bench()
        self.cfg.dm_cooldown_seconds = None
        stray = self.first("YES", after=1)
        self.assertIn("No question is open for your YES", self.transport.handoffs[-1][1])
        self.assertIsNone(self.gov.standby)
        self.nothing_follows()
        self.assertEqual((self.asked(stray), self.rows(), self.suppressed()), (FLOODED, 1, {}))

    def test_a_reply_recorded_without_its_sender_counts_for_the_spacing_of_its_second_flood(self):
        def ledger():
            return [tuple(row) for row in self.db.execute(
                "SELECT request,public_key FROM delivery_transactions ORDER BY created")]

        # The confirmation of LEAVE is recorded without the radio's key, and a row without a
        # key counts for the spacing of every radio (_reason). It has to count the same when
        # the second flood of that confirmation is decided. Otherwise one would be kept that
        # the spacing then stops at its time.
        for spacing, kept in ((ACK_WINDOW, True), (ACK_WINDOW + 1, False), (None, False)):
            with self.subTest(spacing=spacing):
                self.bench()
                self.cfg.dm_cooldown_seconds = spacing
                event = self.first("LEAVE", after=1)
                handed = self.now
                self.assertEqual(ledger(), [(None, None)])
                self.assertEqual(self.gov.standby is not None, kept)
                self.assertIsNone(self.gov.deferred)
                self.now += ACK_WINDOW
                self.assertEqual(self.resume(), "IN_FLIGHT" if kept else None)
                self.assertEqual(self.asked(event), FLOODED + AGAIN if kept else FLOODED)
                # The second flood is recorded without the key as well.
                self.assertEqual(ledger(), [(None, None)] * (2 if kept else 1))
                if not kept:
                    # An ordinary reply to the same radio at this moment is held back by that
                    # row until the spacing ends. So would the second flood have been.
                    self.transport.overrides = {}
                    self.assertEqual(self.live.handle(self.dm("MESH")), "DEFERRED")
                    self.assertEqual((self.gov.deferred["cause"], self.gov.deferred["due"]),
                                     ("user cooldown", handed + self.cfg.effective_dm_cooldown))
                    self.now = handed + self.cfg.effective_dm_cooldown
                    self.assertEqual(self.resume(), "IN_FLIGHT")
                    self.assertTrue(self.live.acknowledge(self.transport.tag()))
                self.nothing_follows()
                self.assertEqual(self.suppressed(), {})

    def test_at_the_shipped_spacing_a_flooded_reply_and_a_directed_one_after_the_other_each_keep_to_their_rule(self):
        def tried(until):
            """Once a second up to that moment: when a reply was tried, and what came of it."""
            log = []
            while self.now < start + until:
                self.now += 1
                outcome = self.resume()
                if outcome is not None:
                    log.append((self.now - start, outcome))
            return log

        def created():
            return [row[0] - start for row in self.db.execute(
                "SELECT created FROM delivery_transactions ORDER BY created")]

        directed = [("quote", "directed"), ("send", "directed"), ("quote", "flood"), ("send", "flood")]
        # As shipped: a minute between replies to one radio, and three replies to it in ten minutes.
        self.cfg.dm_cooldown_seconds = None
        self.assertEqual((self.cfg.effective_dm_cooldown, self.cfg.user_per_10m), (60, 3))
        # A reply that is flooded first, and 50 s after its message one that goes out directed.
        start = self.now
        far = self.first("MESH", after=1)
        self.assertIsNone(self.gov.standby)
        self.assertEqual(tried(50), [])                 # nothing of the first reply was tried again
        self.transport.overrides = {}
        near = self.dm("HELP")
        self.assertEqual(self.live.handle(near), "DEFERRED")
        self.assertEqual((self.gov.deferred["cause"], self.gov.deferred["due"] - start), ("user cooldown", 61))
        # It goes out when the minute after the flood is over. Its own flood, ten seconds
        # later, is one more reply inside the next minute: it waits that minute out in the
        # deferred slot, as the flood after a directed reply always did, and goes out when
        # the minute ends. That is still within 75 s of its message.
        self.assertEqual(tried(140), [(61, "IN_FLIGHT"), (71, "DEFERRED"), (121, "IN_FLIGHT")])
        self.assertEqual((self.asked(far), self.asked(near), created()), (FLOODED, directed, [1, 61, 121]))
        self.nothing_follows()
        self.assertEqual(self.suppressed(), {})
        # The other way round: a directed reply, and 65 s after its message one that is flooded first.
        self.bench()
        self.cfg.dm_cooldown_seconds = None
        start = self.now
        near = self.first("HELP", flooded=False)
        self.assertEqual(tried(65), [(10, "DEFERRED"), (60, "IN_FLIGHT")])
        self.transport.overrides = {"refusal": "unknown route"}
        far = self.dm("MESH")
        self.assertEqual(self.live.handle(far), "DEFERRED")         # behind the flood that is still in flight
        tried(70)
        # That flood's receipt time is over. The newer reply now waits out the minute after it.
        self.assertEqual((self.gov.deferred["cause"], self.gov.deferred["due"] - start), ("user cooldown", 120))
        # Then the station has no directed way for it, and it is flooded in place of the
        # directed packet. Nothing stands by behind that flood.
        self.assertEqual([entry for entry in tried(121) if entry[1] != "DEFERRED"], [(121, "IN_FLIGHT")])
        self.assertIsNone(self.gov.standby)
        self.assertIsNone(self.gov.deferred)
        self.assertEqual((self.asked(near), self.asked(far), created()), (directed, FLOODED, [0, 60, 121]))
        self.nothing_follows()
        self.assertEqual(self.suppressed(), {})

    def test_a_late_receipt_for_a_directed_reply_withdraws_its_flood_while_that_waits_out_the_spacing(self):
        # The flood after a directed reply is the one transmission that still waits for the
        # spacing in the deferred slot. A receipt that turns up meanwhile, too late to confirm
        # anything, shows that the reply arrived, and the flood is withdrawn from there as well.
        self.cfg.dm_cooldown_seconds = None
        event = self.first(flooded=False)
        directed = self.transport.tag()
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "DEFERRED")
        self.assertEqual((self.gov.deferred["cause"], self.gov.deferred["event"]["request_id"]),
                         ("user cooldown", flood_fallback_id(event["request_id"])))
        self.now += 20
        self.assertFalse(self.live.acknowledge(directed))
        self.assertIsNone(self.gov.deferred)
        self.nothing_follows()
        self.assertEqual(self.asked(event), [("quote", "directed"), ("send", "directed")])
        self.assertEqual((self.states(), self.floods(), self.suppressed()), (["UNKNOWN_DELIVERY"], 0, {}))

    def test_a_practice_trial_nobody_has_used_is_left_exactly_as_it_was_by_the_second_copy_of_the_reply(self):
        token = "18" * 8
        post = dict(type="channel", public_channel=True, channel="#testing", sender="Tester", public_key=HANDSET,
                    recipient_key=CONSOLE, trial_token=token, text=f"@[Tester] WYWO {token}")
        for flooded in (False, True):
            with self.subTest(flooded=flooded):
                self.bench()
                self.cfg.trial_channel = "#testing"
                event = self.first("WYWO TEST #testing", flooded=flooded, trial_token=token)
                asked = event["received_at"]
                # The first transmission opened the trial: this token, for ten minutes from the message.
                opened = self.trials()
                self.assertEqual([(row[0], row[2:]) for row in opened], [(HANDSET, (token, asked, asked + 600))])
                # No receipt, and no practice post yet. The second copy of the reply goes out
                # and opens nothing: the trial is the one record it was, not one opened afresh
                # for the copy.
                self.now += ACK_WINDOW
                self.assertEqual(self.resume(), "IN_FLIGHT")
                self.assertEqual(len(self.transport.handoffs), 2)
                self.assertEqual(self.trials(), opened)
                # And it is still one trial: the practice post is taken once.
                self.now += 5
                self.assertEqual(self.cmd.collect(post | dict(packet_id="4c" * 32, timestamp=self.now)), "held")
                self.assertEqual(self.trials(), [])
                self.assertEqual(self.cmd.collect(post | dict(packet_id="4d" * 32, timestamp=self.now)),
                                 "no matching channel trial")
                self.nothing_follows()
                self.assertEqual(self.trials(), [])

    def test_the_practice_trial_opens_with_the_first_transmission_that_goes_out_and_with_no_later_one(self):
        token = "18" * 8
        post = dict(type="channel", public_channel=True, channel="#testing", sender="Tester", public_key=HANDSET,
                    recipient_key=CONSOLE, trial_token=token, text=f"@[Tester] WYWO {token}")
        for flooded in (False, True):
            with self.subTest(flooded=flooded):
                self.bench()
                self.cfg.trial_channel = "#testing"
                # The radio turns the reply away before it transmits. Nothing went out, so
                # nothing is charged and no trial is open.
                self.transport.overrides = {"refusal": "unknown route"} if flooded else {}
                self.transport.result = dict(DECLINED)
                event = self.dm("WYWO TEST #testing", trial_token=token)
                asked = self.now
                self.assertEqual(self.live.handle(event), "DEFERRED")
                if flooded:
                    self.assertEqual(self.resume(), "DEFERRED")
                self.assertEqual((len(self.transport.handoffs), self.rows(), self.trials()), (1, 0, []))
                # The next try goes out. It is the reply's first transmission, directed or as
                # a flood in its place, and it opens the trial.
                self.transport.result = {}
                self.now += 1
                if flooded:
                    self.assertEqual(self.resume(), "DEFERRED")         # the directed way is asked for first again
                self.assertEqual(self.resume(), "IN_FLIGHT")
                handed = self.now
                self.assertEqual([row[2:] for row in self.trials()], [(token, asked, asked + 600)])
                # The person posts the practice line, and the trial is used.
                self.now += 5
                self.assertEqual(self.cmd.collect(post | dict(packet_id="4c" * 32, timestamp=self.now)), "held")
                self.assertEqual(self.trials(), [])
                # No receipt came. The second copy of the reply is turned away once as well and
                # goes out on its next try. Neither try opens a trial again.
                self.transport.result = dict(DECLINED)
                self.now = handed + ACK_WINDOW
                self.assertEqual(self.resume(), "DEFERRED")
                self.assertEqual(self.trials(), [])
                self.transport.result = {}
                self.now += 1
                self.assertEqual(self.resume(), "IN_FLIGHT")
                self.assertEqual((len(self.transport.handoffs), self.rows(), self.trials()), (4, 2, []))
                self.assertEqual(self.asked(event)[-2:], AGAIN if flooded else [("quote", "flood"), ("send", "flood")])
                self.now += 5
                self.assertEqual(self.cmd.collect(post | dict(packet_id="4d" * 32, timestamp=self.now)),
                                 "no matching channel trial")
                self.assertEqual(self.db.execute("SELECT count(*) FROM held_messages").fetchone()[0], 1)
                self.nothing_follows()
                self.assertEqual(self.trials(), [])

    def test_at_the_shipped_spacing_the_flood_a_minute_after_the_practice_reply_opens_no_trial_again(self):
        # With a minute between replies the flood that follows the directed practice reply
        # goes out a minute after it. By then the person has had every chance to post the
        # practice line, which is how a second copy came to open a used trial again.
        token = "18" * 8
        post = dict(type="channel", public_channel=True, channel="#testing", sender="Tester", public_key=HANDSET,
                    recipient_key=CONSOLE, trial_token=token, text=f"@[Tester] WYWO {token}")
        self.cfg.dm_cooldown_seconds = None
        self.cfg.trial_channel = "#testing"
        event = self.first("WYWO TEST #testing", flooded=False, trial_token=token)
        self.assertEqual(len(self.trials()), 1)
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "DEFERRED")             # no receipt: the flood waits out the minute
        self.now += 20
        self.assertEqual(self.cmd.collect(post | dict(packet_id="4c" * 32, timestamp=self.now)), "held")
        self.assertEqual(self.trials(), [])
        self.now = event["received_at"] + self.cfg.effective_dm_cooldown
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertEqual((len(self.transport.handoffs), self.trials()), (2, []))
        self.now += 5
        self.assertEqual(self.cmd.collect(post | dict(packet_id="4d" * 32, timestamp=self.now)),
                         "no matching channel trial")
        self.assertEqual(self.db.execute("SELECT count(*) FROM held_messages").fetchone()[0], 1)
        self.nothing_follows()

    def test_a_second_flood_the_station_is_not_ready_for_is_asked_for_again_a_second_later(self):
        event = self.first(after=1)
        handed = self.now
        # The station counts the receipt time from its own handoff, a moment after the worker's.
        self.transport.refusals = ["receipt pending"]
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "DEFERRED")
        self.assertIsNone(self.resume())                # not due yet
        self.now += 1
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertEqual(self.asked(event), FLOODED + [("quote", "second flood")] + AGAIN)
        (_, words, stamp, _), (_, again, same, _) = self.transport.handoffs
        self.assertEqual((again, same), (words, stamp))
        created = [row[0] for row in self.db.execute("SELECT created FROM delivery_transactions ORDER BY created")]
        self.assertEqual(created, [handed, handed + ACK_WINDOW + 1])
        self.assertEqual(self.gov.retries, {"deferred": 1, "sent_after_wait": 1, "gave_up": 0})
        self.nothing_follows()
        self.assertEqual(self.suppressed(), {})

    def test_a_flood_waits_for_its_receipt_as_long_as_the_stations_quote_says(self):
        # On December 23 the receipts of floods over six to eight relays took 12.5 to 27.6 s, and
        # each was counted as lost after ten. The station now quotes a wait that grows with the relays.
        self.transport.flood = {"timeout_ms": 30_000}
        event = self.first(after=1)
        handed, first = self.now, self.transport.tag()
        self.now = handed + 25
        self.gov.prune()
        self.assertEqual(self.states(), ["IN_FLIGHT"])
        self.assertIsNone(self.resume())
        self.assertTrue(self.live.acknowledge(first))
        self.assertEqual(self.states(), ["ACKNOWLEDGED"])
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED)
        # Without a receipt the second flood is due 30 s after the handoff, not 10 s after it,
        # and not 30 s after the reply was put in the ledger.
        self.now += 601
        self.transport.on_send = lambda: setattr(self, "now", self.now + 2)     # the radio took two seconds
        event = self.first(after=1)
        self.transport.on_send = None
        handed = self.now
        for second in range(1, 30):
            self.now = handed + second
            self.gov.prune()
            self.assertIsNone(self.resume(), second)
        self.assertEqual(self.states(), ["ACKNOWLEDGED", "IN_FLIGHT"])
        self.now = handed + 30
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertEqual(self.asked(event), FLOODED + AGAIN)
        # The second flood waits as long, and a receipt inside that time counts.
        self.now += 29
        self.gov.prune()
        self.assertTrue(self.live.acknowledge(self.transport.tag()))
        self.assertEqual(self.states(), ["ACKNOWLEDGED", "UNKNOWN_DELIVERY", "ACKNOWLEDGED"])

    def hold(self, words):
        """Sign the handset up and store one channel reply for it, with the limits clear afterwards."""
        self.transport.overrides = {}
        for text in ("REG", "YES"):
            self.assertEqual(self.live.handle(self.dm(text)), "IN_FLIGHT")
            self.assertTrue(self.live.acknowledge(self.transport.tag()))
            self.now += 61
        self.assertEqual(self.cmd.collect(dict(
            type="channel", channel="#austin", public_channel=True, sender="Alex", public_key=HANDSET,
            recipient_key=CONSOLE, packet_id="4c" * 32, text="@[Tester] !hold " + words, timestamp=self.now)), "held")
        self.now += 601

    def test_a_stored_reply_sent_twice_stays_on_the_shelf_until_a_copy_of_it_is_acknowledged(self):
        def shelf():
            return self.db.execute("SELECT state,quote_offset FROM held_messages").fetchone()[:]

        # However the page first went out, one flood follows it, and the stored reply is treated alike.
        for flooded in (False, True):
            for receipt in ("for the second copy", "for the first copy, too late", "for neither"):
                with self.subTest(flooded=flooded, receipt=receipt):
                    self.bench()
                    self.hold("the ridge road is closed past the water tank, so come up the east side " * 3)
                    self.first("?", flooded=flooded)
                    first = self.transport.tag()
                    self.assertEqual(shelf(), ("IN_FLIGHT", 0))
                    self.now += ACK_WINDOW
                    self.assertEqual(self.resume(), "IN_FLIGHT")           # no receipt: the same page once more
                    page = self.transport.handoffs[-1][1]
                    self.assertEqual((page.endswith("…” M"), self.transport.handoffs[-2][1]), (True, page))
                    self.assertEqual(shelf(), ("IN_FLIGHT", 0))
                    if receipt == "for the second copy":
                        self.assertTrue(self.live.acknowledge(self.transport.tag()))
                        state, offset = shelf()
                        self.assertEqual(state, "HELD")
                        self.assertGreater(offset, 0)
                    else:
                        if receipt == "for the first copy, too late":
                            # It shows that the page arrived, and still confirms nothing after the fact.
                            self.assertFalse(self.live.acknowledge(first))
                            self.assertEqual(shelf(), ("IN_FLIGHT", 0))
                        self.now += ACK_WINDOW
                        self.gov.prune()
                        self.assertEqual(shelf(), ("UNKNOWN_DELIVERY", 0))
                    self.nothing_follows()
                    # Asked again, the person gets what comes after a page that was confirmed, or the same page.
                    self.now += 601
                    self.transport.overrides = {}
                    self.assertEqual(self.live.handle(self.dm("M")), "IN_FLIGHT")
                    self.assertEqual(self.transport.handoffs[-1][1] == page, receipt != "for the second copy")

    def test_a_second_flood_the_radio_did_not_take_is_tried_again_and_an_uncertain_one_is_not(self):
        event = self.first(after=1)
        self.transport.result = dict(DECLINED)
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "DEFERRED")
        # Not charged and not counted as a flood. What waits is still the second flood: no
        # directed packet takes its place.
        self.assertEqual((self.rows(), self.floods()), (1, 1))
        self.assertEqual(self.gov.deferred["event"]["request_id"], flood_retry_id(event["request_id"]))
        self.transport.result = {}
        self.now += 1
        self.assertEqual(self.resume(), "IN_FLIGHT")
        self.assertEqual(self.asked(event), FLOODED + AGAIN + AGAIN)
        self.assertEqual((self.rows(), self.floods()), (2, 2))
        self.nothing_follows()
        # A handoff that may have reached the radio is charged, counted and never repeated.
        self.now += 601
        event = self.first(after=1)
        self.transport.result = {"sent": False, "reason": "handoff unconfirmed"}
        self.now += ACK_WINDOW
        self.assertEqual(self.resume(), "UNKNOWN_DELIVERY")
        self.transport.result = {}
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED + AGAIN)
        # The same for the first flood: nothing is kept to follow a flood that may not have gone out.
        self.now += 601
        self.transport.overrides = {"refusal": "unknown route"}
        self.transport.result = {"sent": False, "reason": "handoff unconfirmed"}
        event = self.dm("MESH")
        self.assertEqual(self.live.handle(event), "DEFERRED")
        self.assertEqual(self.resume(), "UNKNOWN_DELIVERY")
        self.transport.result = {}
        self.assertIsNone(self.gov.standby)
        self.nothing_follows()
        self.assertEqual(self.asked(event), FLOODED)

    def test_the_session_reads_a_waiting_receipt_before_it_floods_the_reply_again(self):
        session = PilotSession(self.transport, self.live)
        session.generation, session.connected = 1, True
        # The receipt of the first flood arrived a second before its time was up, or a second
        # after, and waited in the queue while the main loop was busy.
        for late in (False, True):
            with self.subTest(late=late):
                self.now += 601
                self.transport.overrides = {"refusal": "unknown route"}
                event = self.dm("MESH")
                session.events.put_nowait((1, time.monotonic() - 1, event))
                session.drain()
                self.assertEqual(session.status()["last_decision"], "IN_FLIGHT")
                handed, tag = self.now, self.transport.tag()
                arrived = handed + ACK_WINDOW + (1 if late else -1)
                session.queue_receipt(dict(type="ack", tag=tag, received_at=arrived))
                self.now = handed + ACK_WINDOW + 2
                session.drain()
                # In time it confirms the reply. Late it confirms nothing. Either way the reply
                # arrived, and it is not flooded again.
                self.assertEqual(self.states()[-1], "UNKNOWN_DELIVERY" if late else "ACKNOWLEDGED")
                self.assertIsNone(self.gov.standby)
                for _ in range(2 * ACK_WINDOW):
                    self.now += 1
                    session.drain()
                self.assertEqual(self.asked(event), FLOODED)
                self.assertFalse(session.retrying)


class LinkTestRetry(unittest.TestCase):
    """The link-test reply uses the same handoff, so it gets the same second chance."""

    def test_admitted_callback_fires_once_when_the_deferred_reply_is_handed_off(self):
        from tests.test_linktest_egress import LinkTestEgress, STATION

        base = LinkTestEgress("test_native_correlation_dm_only_and_unknown_multi")
        base.setUp()
        self.addCleanup(base.doCleanups)
        base.boot("dm")
        refusals = [True]

        def post(body, endpoint=None):
            base.calls.append((endpoint, body.copy()))
            if body["operation"] == "quote" and refusals:
                refusals.pop()
                return {"sent": False, "reason": BUSY}
            return dict(sender_public_key=STATION, recipient_public_key="ac" * 32, is_flood=False,
                        expected_ack=base.now, sent=body["operation"] == "send", queue_clear=True,
                        estimated_ms=315.5, local_tx_pct=0.1, observed_at=base.now, quote_token="2a" * 16)

        base.transport._post = post
        admitted = Mock()
        session = PilotSession(base.transport, LiveHelp(base.g, base.transport, STATION),
                               linktest_live=lambda e: "Pong", linktest_admitted=admitted)
        session.connected, session.generation, session.live_negotiated = True, 1, "dm"
        event = base.transport._event(base.raw("dm"))
        with patch("mesh_edge.pilot.time.monotonic", side_effect=lambda: base.tick):
            session.events.put((1, base.tick, event))
            session.drain()
            base.advance(1)
            session.drain()
            self.assertEqual(session.status()["last_linktest_decision"], "DEFERRED")
            admitted.assert_not_called()
            base.advance(1)
            session.drain()
            self.assertEqual(session.status()["last_linktest_decision"], "IN_FLIGHT")
            admitted.assert_called_once_with(event, "Pong")
            session.drain()
            admitted.assert_called_once()
        self.assertEqual([b["operation"] for _, b in base.calls], ["quote", "quote", "send"])


if __name__ == "__main__":
    unittest.main()
