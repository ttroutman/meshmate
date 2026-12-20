"""A reply the radio cannot take right away is answered late, not never. In memory only."""

import time
import unittest
from unittest.mock import Mock, patch

from mesh_edge.commands import Commands
from mesh_edge.config import Config
from mesh_edge.governor import AIRTIME, DEFER_SECONDS, Governor
from mesh_edge.live_help import ACK_WINDOW, BUSY, STRAINED, LiveHelp, flood_fallback_id, quote_reason
from mesh_edge.pilot import PilotSession
from mesh_edge.storage import connect
from tests.test_live_commands import RequestTransport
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
