"""Offline decisions for llm link tests. No transport, database or model client."""

from dataclasses import dataclass
import re
import time

import meshdiag_prompt as prompt

from .commands import parse_command
from .linktest_facts import COMPACT_LIMIT, FAR_LIMIT, build_facts, compact_ping, far, unread
from .wywo import printable


def _example_name(text):
    return any(name.casefold() in text.casefold() for name in prompt.EXAMPLE_NAMES)


def _safe_name(name):
    # Channel mentions must remain exactly one field, including for Unicode aliases.
    return (printable(name, 150) and name == name.strip()
            and not any(c in name for c in "[]|") and not _example_name(name))


def _scoped_note(raw, lines):
    """Free-form wording cannot prove whose signal it describes on a relayed packet."""
    if not isinstance(raw, str):
        return None
    link = next((line for line in lines if line.startswith("link: ")), "")
    if link.startswith("link: direct;"):
        return raw
    note = prompt.tidy(raw)
    if note == "Your direct signal is unknown.":
        return note
    measured = any(line.startswith("snr: ") and line != "snr: none" for line in lines)
    final_hop = "SNR is the final hop" in link or "SNR is the last hop" in link
    if measured and final_hop and note == "Only the last hop was measured.":
        return note
    return None


@dataclass(frozen=True)
class Preview:
    action: str
    command: str = ""
    text: str = ""
    facts: str = ""
    reason: str = ""
    note_room: int = 0


# What a plain question was understood to be about, said at the start of its answer.
# The messages answer arrives with its own opening: it is also what explains the service.
LEAD = {"mesh": "", "history": "History: ", "advice": "Advice: ", "messages": ""}


class LinkTest:
    """Keep one instance per replay/shadow session so limits survive successive requests.

    public_key must come from a verified DM transport event. public_channel
    denotes positive validation of the public channel, independent of its label.
    candidate_note is pre-recorded or synthetic model output. Preview never sends.

    A plain-word DM question is placed by the keyword table. topic is a label
    offered for a question the table did not place (the local model's). answers
    holds the text of topics that other services answer: mesh, history, advice,
    messages. A topic with no answer here is treated as not understood.
    """

    def __init__(self, bot_name="<bot name>", source_link="<source link>", site="G3",
                 other_bots=(), clock=time.monotonic):
        if not _safe_name(bot_name) or not _safe_name(site):
            raise ValueError("bot name and site must be printable single-line labels")
        if not printable(source_link, 150) or _example_name(source_link):
            raise ValueError("source link must fit a single line")
        if not isinstance(other_bots, (list, tuple)) or not all(_safe_name(n) for n in other_bots):
            raise ValueError("other_bots must be a list of names")
        self.bot_name = bot_name
        self.site = site
        self.source_link = source_link
        self.router = prompt.Router(bot_name, site, source_link, other_bots=other_bots, clock=clock)
        if len(self.router.about.encode()) > 150:
            raise ValueError("configured about line exceeds 150 bytes")

    def preview(self, text, *, via, sender, public_key=None, channel=None,
                public_channel=False, observation=None, context=None, candidate_note=None,
                live=False, commit=True, limit_bytes=150, dm_question=None, topic=None, answers=None,
                guess=None, table=True, delivery=None):
        # delivery: how replies to this radio fared lately, "missed", "confirmed" or None. It
        # sets how long a measured DM reply may be (linktest_facts.py, FAR_LIMIT).
        # table=False: the keyword table is not asked about a plain question. A person who is
        # chatting with the on-board model uses its words about anything (linktest_live.py).
        if type(limit_bytes) is not int or not 1 <= limit_bytes <= 150:
            raise ValueError("invalid transport byte limit")
        if not isinstance(text, str) or not text.strip() or not _safe_name(sender):
            return Preview("ignore", reason="invalid message or sender")
        if sender.casefold() in self.router.mute:
            return Preview("ignore", reason="a bot")
        if dm_question is not None and (not isinstance(dm_question, str) or via != "dm"
                                       or text.upper() != "LLM ASK"):
            return Preview("ignore", reason="unbound DM question")
        if via == "dm":
            if not isinstance(public_key, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", public_key):
                return Preview("ignore", reason="verified DM identity required")
            claimed = parse_command(text)
            if claimed:
                return Preview("claimed", claimed, reason="existing edge command")
            identity = "dm:" + public_key.lower()
            prefix, limit = "", limit_bytes
        elif via == "channel" and channel == "#bot" and public_channel is True:
            identity = "channel:" + sender.casefold()
            prefix = f"@[{sender}] "
            limit = min(limit_bytes - len(prefix.encode()),
                        150 - len((self.bot_name + ": " + prefix).encode()))
            # Public names cannot authorize private observations. Pass only
            # station and infrastructure evidence to a public reply.
            public_fields = {"rf_reference", "now", "repeaters", "repeaters_complete", "ambiguous_prefixes",
                             "station_position", "noise_dbm", "noise_median_7d_dbm",
                             "tx_airtime_pct", "tx_airtime_5m", "multi"}
            context = {k: v for k, v in (context or {}).items() if k in public_fields}
        else:
            return Preview("ignore", reason="unsupported transport or channel")

        addressed, rest = self.router._address(text)
        alive = rest.casefold() == "alive" and (addressed or via == "dm")
        routed = "llm help" if alive else text
        def route(**kwargs):
            return self.router.route(routed, via, sender, identity=identity, **kwargs)

        action, value = route(commit=False)
        if action == "ask" and dm_question is not None:
            value = prompt.question(dm_question)
        if action == "ignore":
            return Preview(action, reason=value)
        fallback = False
        facts = ""
        available = 0
        chosen = None
        explained = None
        if action == "ask":
            asked = value[3:]
            if prompt.small_talk(asked):
                return Preview("ignore", "ask", reason="an acknowledgement needs no reply")
            # "What is SNR?" is answered with what the word means, in a DM, where one
            # person asked. A question about a reading still gets the reading.
            explained = prompt.explain(asked) if via == "dm" else None
            if explained and len(explained.encode()) > limit:
                explained = None
            chosen = None if explained or table is not True else prompt.topic(asked)
            if chosen is None and topic in prompt.TOPICS and not prompt.steering(asked):
                chosen = topic
            if chosen in LEAD and not (isinstance(answers, dict) and isinstance(answers.get(chosen), str)
                                       and answers[chosen]):
                chosen = None
            if chosen == "help":
                action, value = "say", self.router.help
        short_ping = None
        if via == "dm" and action == "run" and value == "ping":
            short_ping = compact_ping(observation, limit)
        # How long the measured reply and what follows it may be (FAR_LIMIT).
        room = limit
        if short_ping:
            cmd, body = "ping", short_ping
        elif action == "say":
            body = value
            cmd = {self.router.help: "help", self.router.about: "about", prompt.BUSY: "busy"}[body]
            if cmd == "help" and via == "dm":
                body = prompt.DM_HELP
            if alive:
                cmd = "alive"
                body = ("Online. Try ping, path, health or HELP." if via == "dm"
                        else "Online. Try llm ping, llm path or llm multi.")
                if len(body.encode()) > limit:
                    body = "Online."
            if live and cmd == "help" and len(body.encode()) > limit:
                short = ((prompt.DM_HELP_SHORT, "Try ping, path, multi or health.") if via == "dm"
                         else ("Try llm ping, llm path or llm multi. More by DM.", "Try llm ping or DM help."))
                body = next((line for line in short if len(line.encode()) <= limit), short[-1])
            if live and cmd == "about" and (self.source_link == "<source link>" or len(body.encode()) > limit):
                # Chat answers (mesh_edge/chat.py) are the one thing the model writes, and each
                # is marked. Every other reply is written by code.
                body = next((line for line in (
                    f"Link-test bot at station {self.site}. Every figure is measured here. Only a reply that "
                    "starts with AI: is written by the small on-board model.",
                    f"Link-test bot at station {self.site}. Every figure is measured here. Only replies marked AI: are AI.",
                    f"Link-test bot on {self.site}. Figures are measured. Only replies marked AI: are AI.",
                ) if len(line.encode()) <= limit), "Measured link tests. Only replies marked AI: are AI.")
                if self.source_link != "<source link>":
                    short = f"Measured link tests. Only replies marked AI: are AI. Source: {self.source_link}"
                    if len(short.encode()) <= limit:
                        body = short
        elif action == "ask" and explained:
            cmd, body = "ask", explained
        elif action == "ask" and chosen in LEAD:
            # Another service owns this answer. It arrives complete, and is only labelled here,
            # unless it already opens with the label ("Advice needs ...", "Link history ...").
            cmd = "ask"
            lead = LEAD[chosen]
            if lead and lead.rstrip(": ").lower() in answers[chosen][:14].lower():
                lead = ""
            body = lead + answers[chosen]
            if len(body.encode()) > limit:
                body = answers[chosen]
        elif action == "ask" and chosen is None:
            cmd, fallback = "ask", True
            body = self.router.fallback(identity, commit=False)
            # The model leaned towards a topic without being sure of it. The pointer names that
            # topic and its command: one line from a fixed list, under the same ration.
            if (body and via == "dm" and isinstance(guess, tuple) and not prompt.steering(asked)
                    and prompt.topic(asked) is None):
                narrowed = prompt.unsure(*guess, limit=limit)
                if len(narrowed.encode()) <= limit:
                    body = narrowed
        else:
            cmd = "ask" if action == "ask" else value
            if not live and cmd in ("multi", "trace", "health") and (
                    not context or cmd not in context):
                # Exercise hypothetical probe admission and cooldowns. With
                # no result there is no answer to charge or hint to consume.
                if commit:
                    route(count_reply=False)
                return Preview("deferred", cmd, reason="measurement reserved for Phase 3")
            if via == "dm" and (cmd in ("ping", "path") or (cmd == "ask" and chosen in ("signal", "route"))):
                reading = cmd == "ping" or chosen == "signal"
                if delivery == "missed":
                    # A route that was read keeps five blocks: its repeaters are what was asked for.
                    room = min(limit, COMPACT_LIMIT if reading or unread(observation) else FAR_LIMIT)
                elif delivery != "confirmed" and (far(observation) if reading else unread(observation)):
                    # The reply has a repeater to cross, or its way back is not known, and
                    # nothing shows that a long one arrives. A route that was read keeps its
                    # length: its repeaters are what was asked for.
                    room = min(limit, FAR_LIMIT)
            shown, lines = build_facts(cmd, observation, context, limit=room, dm=via == "dm", topic=chosen)
            if action == "ask":
                lines = [value, *lines]
            if not shown:
                return Preview("ignore", cmd, reason="measurement exceeds byte budget")
            available = prompt.room(shown, room)
            facts = prompt.facts_block(cmd, available, lines, shown)
            if live:
                # One note at most, the first that applies in a fixed order of
                # usefulness. Each is a sentence code has judged true of FACTS.
                from .linktest_model import safe_options
                raw = next(iter(safe_options(facts, available)), None)
            else:
                raw = _scoped_note(candidate_note, lines)
            body = prompt.checked_reply(raw, facts, shown, available)
            if _example_name(body):
                body = shown if not _example_name(shown) else ""

        if not body or _example_name(body) or len(body.encode()) > limit:
            return Preview("ignore", cmd, facts=facts, reason="no eligible reply within budget", note_room=available)
        if commit:
            route()
            if fallback:
                self.router.fallback(identity)
        if commit or live:
            if cmd in {"about", "help"} or fallback or short_ping:
                # Skip the hint on compact pings and replies that already supply help.
                self.router.with_hint(identity, self.router.help, limit, commit=commit)
            else:
                body = self.router.with_hint(identity, body, room, commit=commit,
                                             hint=prompt.DM_HINT if via == "dm" else prompt.HINT)
        return Preview("preview", cmd, text=prefix + body, facts=facts, note_room=available)
