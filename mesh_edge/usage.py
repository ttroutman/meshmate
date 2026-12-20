"""How many other people used the station, told to the approved handset alone.

Two questions, both answered from counts that code keeps (the model never sees or writes them):

- dm      how many other radios reached the companion by DM. The people answered in the last
          24 hours (visitor_known, the only per-person record, kept 24 hours as keyed hashes) and
          the DMs the station saw from radios other than the approved pair, today (UTC) and over
          the last seven UTC dates (visitor_counts "seen").
- direct  how many companion radios the repeater heard directly: distinct companion keys whose
          own adverts arrived with no relay in the last 24 hours (telemetry.DirectCompanions).

Nothing here keeps anything new about anyone. Each answer is one reply of at most 150 bytes.
"""

import re
import sqlite3
import time

_COUNT = r"(?:how many|number of|count of|# of)"
_WHO = (r"(?:users?|people|persons?|radios?|nodes?|companions?|folks|visitors?|guests?|handsets?|stations?"
        r"|contacts?|devices?|clients?|dms|messages)")
_ASKS = re.compile(rf"\b{_COUNT}\b[^.?!]{{0,40}}\b{_WHO}\b", re.I)
# Heard with no relay. "Direct message" is a DM, not this.
_DIRECT = re.compile(
    r"\bdirect(?:ly)?\b(?!\s*messag)|\bzero[- ]?hops?\b|\b0[- ]?hops?\b|\bno (?:hops?|relays?)\b|\bwithout (?:a )?relay",
    re.I)
_REPEATER = re.compile(r"\b(?:repeater|rover|g3[- ]?rover)\b", re.I)
# A DM to the companion, named as such.
_DM = re.compile(r"\b(?:dm|dms|dm'?d|dmed|dming|pms?|direct messag\w*|visitors?|guests?|g3[- ]?console|console)\b",
                 re.I)
# Or a verb aimed at the bot: "used you", "messaged the bot". "Messaged me" is about the inbox.
_TO_BOT = re.compile(
    r"\b(?:accessed|access|used|using|use|reached|contacted|talked to|chatted with|pinged|tried|messaged|texted"
    r"|wr(?:ote|itten) to)\b[^.?!]{0,24}?\b(?:you|u|the bot|this bot|the station)\b", re.I)
_PLAIN = re.compile(
    r"^\W*(?:usage|usage stats|use stats|user stats|visitor stats|visitor count|visitors|guest stats"
    r"|who(?:'s| has) been (?:using|dming|messaging) (?:you|u))\W*$", re.I)


def asks(question):
    """Which counts QUESTION asks for: a subset of {"dm", "direct"}, empty for any other message."""
    if not isinstance(question, str) or len(question) > 200:
        return frozenset()
    if _PLAIN.search(question):
        return frozenset(("dm", "direct"))
    if not _ASKS.search(question):
        return frozenset()
    parts = set()
    heard = bool(_DIRECT.search(question) or _REPEATER.search(question))
    if heard:
        parts.add("direct")
    if _DM.search(question) or (_TO_BOT.search(question) and not heard):
        parts.add("dm")
    return frozenset(parts)


def dm_counts(db, now, stage):
    """(people answered in 24 h or None, DMs seen today, DMs seen in 7 days), from the visitor tables.

    People are counted only where visitors are answered ("named" or "open"): in any other stage
    visitor_known is kept empty. DMs are counted in every stage but "off".
    """
    if stage == "off":
        return None, None, None
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    week = time.strftime("%Y-%m-%d", time.gmtime(now - 6 * 86400))
    people = seen_today = seen_week = None
    try:
        if stage in ("named", "open"):
            people = db.execute("SELECT count(*) FROM visitor_known WHERE seen>?", (now - 86400,)).fetchone()[0]
        seen_today = db.execute("SELECT coalesce(sum(n),0) FROM visitor_counts WHERE day=? AND name='seen'",
                                (today,)).fetchone()[0]
        seen_week = db.execute("SELECT coalesce(sum(n),0) FROM visitor_counts WHERE day>=? AND name='seen'",
                               (week,)).fetchone()[0]
    except sqlite3.Error:
        pass
    return people, seen_today, seen_week


def reply(parts, *, name, dm=None, direct=None):
    """One line for the approved handset. DM is dm_counts(...), DIRECT the zero-hop companion count or None."""
    lines = []
    if "dm" in parts:
        people, today, week = dm if dm is not None else (None, None, None)
        if today is None and people is None:
            lines.append(f"{name} DMs: visitor counting is off.")
        else:
            said = []
            if people is not None:
                said.append(f"{people} radio{'s' if people != 1 else ''} answered in 24h")
            if today is not None:
                said.append(f"{today} DM{'s' if today != 1 else ''} today UTC, {week} in 7 days")
            lines.append(f"{name} DMs from others: " + "; ".join(said) + ".")
    if "direct" in parts:
        if direct is None:
            lines.append("Companions heard direct: not measured yet.")
        else:
            lines.append(f"Companions heard direct by the repeater: {direct} in 24h.")
    text = " ".join(lines)
    return text if len(text.encode()) <= 150 else " ".join(lines[:1])
