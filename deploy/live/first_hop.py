"""Get a flood that starts at this station over its first hop.

Later relays have many neighbours that can pass a packet on, the first hop has only ours. A repeater
that is sending does not hear us, and when none takes the packet it ends right here and nobody is
told. The packet log from 26 to 28 December 2026 has 178 floods that started at this station:

- No neighbour was heard repeating 60 of them. Of the answers to people out of direct range 16 ended
  like that, and none of the 16 was confirmed. Of the 31 other such answers 14 were.
- Of those sent without a second of silence before them 55 of 145 ended like that, of the rest 5 of 33.

So such a flood waits for a second of silence, within the time that openHop waits at random anyway.
And while no neighbour is heard repeating it, the same bytes go out again, twice at most. Repeaters
that have the packet already drop them.
"""

import asyncio
import logging
import random
import time

from openhop_core.protocol.constants import PAYLOAD_TYPE_PATH, PAYLOAD_TYPE_TXT_MSG

logger = logging.getLogger("FirstHop")

# Seconds since the last packet, another station's or our own, before a flood is sent.
SILENCE = 1.0
# Seconds to listen after a send. 113 of the 118 floods that a neighbour repeated were heard back within
# two. Three of the other five would have been heard while the next send waits for silence. The time is
# drawn between the two limits: a second station with this module that waited for the same silence sends
# at the same moment, and with a fixed time it would do so again at every repeat.
LISTEN = 2.0, 3.0
REPEATS = 2
# The longest wait for silence in seconds. openHop's random time ends there too.
PATIENCE = 5.0
# Floods listened for at once. Each one is done within half a minute, so this only bounds the memory.
WATCHED = 16


def starts_here(packet):
    """True for a flood that no relay has carried yet. Repeaters pass on no type above PATH."""
    return (packet.is_route_flood() and not packet.get_path_hash_count()
            and packet.get_payload_type() <= PAYLOAD_TYPE_PATH)


class FirstHop:
    def __init__(self, engine):
        self.engine = engine
        self.last = 0.0      # end of the last packet on the air, another station's or our own
        self.unheard = {}    # own floods not heard back yet: packet hash -> first bytes of a DM's receipt, or None
        self.tasks = set()
        engine.dispatcher.add_raw_packet_subscriber(self.heard)

    def heard(self, packet, data, analysis):
        """openHop reports every packet the radio receives, before it drops the copies."""
        self.last = time.monotonic()
        if not self.unheard or not packet.is_route_flood():
            return
        dispatcher = self.engine.dispatcher
        key = dispatcher._seen_packet_hash(packet)
        if packet.get_path_hash_count():
            self.unheard.pop(key, None)
        if packet.get_payload_type() == PAYLOAD_TYPE_PATH and not dispatcher.packet_filter.is_duplicate(key):
            # A flooded DM's receipt is a flooded PATH with the two addresses the other way round. Copies
            # of an earlier receipt from the same radio say nothing about this DM.
            begins = bytes(packet.payload[:2])
            self.unheard = {own: receipt for own, receipt in self.unheard.items() if receipt != begins}

    async def quiet(self, limit, extra=0.0):
        """Wait until nothing has been on the air for a second, limit seconds at most."""
        # The SX1262 driver knows when a reception is running. Not every radio does.
        receiving = getattr(self.engine.dispatcher.radio, "is_receiving_packet", lambda: False)
        end = time.monotonic() + limit
        while (now := time.monotonic()) < end:
            # openHop reports a packet a moment after its end, and a damaged one never. Both count: the next
            # packet starts within a second of a damaged one 70 times in 100, of a clean one 66 times, and
            # of a random silent moment 25 times.
            if self.engine._tx_lock.locked() or receiving():
                self.last = now
            left = self.last + SILENCE + extra - now
            if left <= 0:
                break
            await asyncio.sleep(min(left, SILENCE / 20, end - now))  # Less than any packet takes here.

    async def before_send(self, packet, delay):
        """The wait before an own packet's first send, in place of openHop's random delay for a flood.

        Returns the whole wait in milliseconds, for the packet log, and the seconds of it still to come.
        """
        start = time.monotonic()
        try:
            if not starts_here(packet):
                return delay * 1000.0, delay
            # openHop's random delay is at most five airtimes times its delay factor. Keeping to that,
            # no packet leaves later than it could before. A bot's quote is only good for ten seconds,
            # the router holds back our next own packet meanwhile, and a phone in direct range waits
            # three to five seconds for its receipt: four seconds of patience would fail half of them.
            airtime = self.engine.airtime_mgr.calculate_airtime(packet.get_raw_length())
            await self.quiet(min(PATIENCE, 5 * airtime / 1000.0 * self.engine.tx_delay_factor))
            delay = 0.0
        except Exception as exc:
            logger.warning("No wait for silence: %r", exc)
        return (time.monotonic() - start + delay) * 1000.0, delay

    def after_send(self, packet, row, own):
        """The engine reports every packet that went out, own or forwarded, with its row of the packet log."""
        self.last = time.monotonic()
        try:
            if not own or not starts_here(packet) or len(self.tasks) >= WATCHED:
                return
            dispatcher = self.engine.dispatcher
            key = dispatcher._seen_packet_hash(packet)
            if key in self.unheard:
                return
            # openHop sends its copy for forwarding byte for byte, even if the region or the width of the
            # path hashes is changed in the meantime.
            again = dispatcher._copy_packet_for_forward(packet)
            is_dm = packet.get_payload_type() == PAYLOAD_TYPE_TXT_MSG
            self.unheard[key] = bytes(packet.payload[1::-1]) if is_dm else None
            task = asyncio.create_task(self._repeat(key, again, row))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        except Exception as exc:
            logger.warning("Own flood not listened for: %r", exc)

    async def _repeat(self, key, packet, row):
        """Send the packet again as long as no neighbour has been heard repeating it."""
        engine = self.engine

        def due(_packet=None):
            # A dispatcher that has stopped, as in a shutdown, hears no neighbour either.
            return (key in self.unheard and engine.dispatcher._rx_enabled
                    and engine.config.get("repeater", {}).get("mode") != "no_tx")

        try:
            airtime = engine.airtime_mgr.calculate_airtime(packet.get_raw_length())
            for n in range(1, REPEATS + 1):
                await asyncio.sleep(random.uniform(*LISTEN))
                # A little longer than a first send waits, so an answer that waits for the same silence goes
                # first. Behind a repeat its guard would find more airtime used than quoted and refuse it.
                await self.quiet(PATIENCE, extra=0.1)
                if not due():
                    return
                self.last = time.monotonic()  # Whoever waits for the same silence goes on waiting.
                # The bot's own way to the radio: one attempt, `due` asked again right before it, no send
                # while another packet has the transmitter, duty cycle and counters as for any send.
                send = await engine.schedule_retransmit(packet, 0.0, airtime, directed_guard=due)
                if await send:
                    self.last = time.monotonic()
                    self._record(packet, row, n)
        except Exception as exc:
            logger.warning("Own flood not repeated: %r", exc)
        finally:
            self.unheard.pop(key, None)

    def _record(self, packet, row, n):
        """A repeat counts as a sent packet and has a row of its own in the packet log.

        The row has the first send's hash, its own time, and as its delay the time since the first send.
        """
        self.engine.forwarded_count += 1
        logger.info("No neighbour repeated own flood %s (type %s, %s bytes): sent again, %s of %s",
                    row["packet_hash"], row["type"], row["length"], n, REPEATS)
        now, radio = time.time(), getattr(packet, "_tx_metadata", None) or {}
        row = row | {"timestamp": now, "tx_delay_ms": (now - row["timestamp"]) * 1000.0,
                     "lbt_attempts": radio.get("lbt_attempts", 0),
                     "lbt_backoff_delays_ms": radio.get("lbt_backoff_delays_ms"),
                     "lbt_channel_busy": radio.get("lbt_channel_busy", False)}
        if self.engine.storage:
            self.engine.storage.record_packet(row)
        self.engine._append_recent_packet(row)
