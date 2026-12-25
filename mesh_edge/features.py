"""What this station can do for a person, in words: one place for the tour, the help topics and chat.

Every line here is fixed text that code picks. Each fits one reply (120 bytes for a command
reply, mesh_edge/wywo.py), names only commands that exist, and leaves out a service the
operator has switched off. A plain question about one of these services is answered from
the facts below, whether AI chat is on or off, so that what a person is told about the
station comes from here and not from a language model's training.
"""

import math
import re
from collections import namedtuple

from .tour import GAP_SECONDS, TOUR_SECONDS
from .wywo import PAYLOAD_BYTES

# The most messages a tour has after its introduction. The station grants four follow-up
# replies to one message (FOLLOW_UPS in mesh_edge/tour.py), so one message is answered
# with five messages at most. Only the first of them can go out a second time, as a flood,
# when it got no receipt (deploy/live/pilot_requests.py).
TOUR_PAGES = 4


def _fits(*candidates, limit=PAYLOAD_BYTES):
    """The first wording that fits one reply, or None. Longer, plainer wordings come first."""
    return next((text for text in candidates if len(text.encode()) <= limit), None)


def kept_for(hours):
    """A retention time as people say it: "3 days", "36 hours", "1 hour"."""
    if hours % 24 == 0 and hours >= 48:
        return f"{hours // 24} days"
    return "1 day" if hours == 24 else f"{hours} hour{'' if hours == 1 else 's'}"


def services(config):
    """Which services a person can use here, read from the station's settings."""
    plain = config.linktest_live in ("dm", "#bot")
    saving = bool(config.wywo and config.hold_policy != "DISABLED" and (config.channels or config.trial_channel))
    return {"ping": plain, "link": bool(config.linkiq), "mesh": bool(config.meshdiag),
            "wywo": saving, "chat": bool(plain and config.ai)}


def tour_room(config, count):
    """Whether the operator's reply limits can carry a tour of COUNT messages after a first reply.

    Each tour message is an ordinary reply to the governor (mesh_edge/governor.py): it counts
    against the limits per person and per station, and it waits out the spacing between
    replies. So a tour is offered only where all of it can be sent:

    - the 10-minute limits cover the first reply, the tour and one more reply, so the tour
      does not leave the person unable to get an answer to what they send next;
    - at the operator's spacing the tour takes at most half the time it is given
      (TOUR_SECONDS), which leaves the rest for acknowledgements and a busy radio;
    - it uses at most a tenth of the station's replies for a day.

    Where it cannot, there is no tour: TOUR is answered with the HELP line, no welcome follows
    a first message, and no line mentions TOUR.
    """
    spacing = max(GAP_SECONDS, config.effective_dm_cooldown)
    return (min(config.user_per_10m, config.global_per_10m) >= count + 2
            and count * spacing * 2 <= TOUR_SECONDS
            and (count + 1) * 10 <= config.global_per_day)


def tour_pages(config, limit_phrase="", welcome=False):
    """The tour's messages after the introduction: at most TOUR_PAGES, numbered, each one reply.

    limit_phrase is the station's reply limit in words (mesh_edge/commands.py). The last
    message states it when it fits. welcome: these follow an ordinary answer to a new
    handset's first message and not the introduction, so the first one greets when it fits.
    Empty when the station's reply limits leave no room for a tour (tour_room).
    """
    on = services(config)
    pages = []
    if on["ping"] and on["link"]:
        pages.append(("PING tells you how well I hear you. PATH shows the route your message took. "
                      "LINK ADVICE gives tips.",))
    elif on["ping"]:
        pages.append(("PING tells you how well I hear you. PATH shows the route your message took. "
                      "HEALTH is my own status.",))
    elif on["link"]:
        pages.append(("LINK tells you how well I hear you. LINK PATH shows the route your message took. "
                      "LINK ADVICE gives tips.",
                      "LINK tells you how well I hear you. LINK PATH shows your route. LINK ADVICE gives tips."))
    if on["wywo"]:
        marked = " with !hold" if config.hold_policy == "EXPLICIT_HOLD" else ""
        kept = kept_for(config.retention_hours)
        pages.append((
            # REG only asks. The signup happens on YES (mesh_edge/commands.py), so REG starts it.
            f"Away from your radio? I hold channel replies that @mention you{marked}, up to {kept}. "
            "REG starts signup, ? reads them.",
            f"I hold channel replies that @mention you{marked}, up to {kept}. REG starts signup, ? reads them.",
            "I hold channel replies that @mention you. REG starts signup, ? reads them.",
        ))
    if on["mesh"] and on["chat"]:
        pages.append(("MESH shows how busy the mesh is around me. CHAT ON lets you talk with my small on-board AI. "
                      "CHAT OFF ends it.",
                      "MESH shows how busy the mesh is here. CHAT ON lets you talk with my small AI. CHAT OFF ends it."))
    elif on["mesh"]:
        pages.append(("MESH shows how busy the mesh is around me: packets I hear per minute and how much I transmit.",))
    elif on["chat"]:
        pages.append(("CHAT ON lets you talk with my small on-board AI. It can be wrong. CHAT OFF ends it.",))
    asking = " Or ask in plain words." if on["ping"] else ""
    limit = f" Limit: {limit_phrase}." if limit_phrase else ""
    pages.append((
        f"HELP lists commands.{asking} LEAVE deletes all I keep about you.{limit}",
        f"HELP lists commands. LEAVE deletes all I keep about you.{limit}",
        f"HELP lists the commands.{asking} LEAVE deletes all I keep about you.",
        "HELP lists the commands. LEAVE deletes all I keep about you.",
    ))
    pages = pages[-TOUR_PAGES:]
    if not tour_room(config, len(pages)):
        return []
    texts = []
    for number, wordings in enumerate(pages, 1):
        lead = f"Tour {number}/{len(pages)}: "
        greeted = tuple("Welcome! " + lead + wording for wording in wordings) if welcome and number == 1 else ()
        text = _fits(*greeted, *(lead + wording for wording in wordings))
        if text is None:
            return []       # A line that does not fit is never cut short. No tour is sent.
        texts.append(text)
    return texts


def tour_intro(config, limit_phrase=""):
    """The first message of a tour, or None when there is nothing to show."""
    count = len(tour_pages(config, limit_phrase))
    if not count:
        return None
    name = config.pilot_companion_name or "this station's bot"
    # The messages are a minute or so apart whenever the repeater has been transmitting, its
    # own replies included, because each waits for transmit time to spare (mesh_edge/tour.py).
    # Seen on the Station G3 on 2026-12-10: 60 s, 12 s, 50 s and 13 s between them. The first
    # wording promised nothing about that, and the tour was asked for again after 41 s of
    # silence, which started it over. So the introduction says how long it takes.
    if count == 1:
        following, stop = "Within a few minutes, 1 message shows", "Any message stops it."
    else:
        following, stop = f"Over a few minutes, {count} messages show", "Any message stops them."
    return _fits(
        f"Hi, I'm {name}, a bot on this repeater. {following} what I can do. {stop}",
        f"Hi, I'm {name}. {following} what I can do. {stop}",
        f"{following} what I can do. {stop}",
    )


def help_menu(config, limit_phrase="", tight=False):
    """The reply to HELP: each topic with two words on what it is for.

    When both do not fit, a tight reply limit is stated before the topics are described:
    someone who gets one reply a minute needs to know that first.
    """
    on = services(config)
    topics = [(name, purpose) for name, purpose, enabled in (
        ("PING", "link test", on["ping"]),
        ("LINK", "signal log", on["link"]),
        ("MESH", "traffic", on["mesh"]),
        ("WYWO", "missed mentions", config.wywo),
        ("CHAT", "AI", on["chat"]),
    ) if enabled]
    if not topics:
        return "Nothing is switched on at this station right now, so there are no commands to try."
    # One topic is named as the command it is. Several share the word HELP.
    lead = "Send HELP and a topic: " if len(topics) > 1 else "Send HELP "
    labelled = lead + ", ".join(f"{name} ({purpose})" for name, purpose in topics) + "."
    bare = lead + ", ".join(name for name, _ in topics) + "."
    limit = f" {limit_phrase}." if limit_phrase else ""
    if not tour_pages(config, limit_phrase):
        # No tour at this station (tour_room), so none is offered. The limit is why, and it is stated.
        return _fits(f"{labelled}{limit}", f"{bare}{limit}", labelled, bare) or bare[:PAYLOAD_BYTES]
    described = (f"{labelled} Or send TOUR.", f"{labelled} Or TOUR.")
    counted = (f"{bare} Or send TOUR.{limit}",)
    return _fits(
        f"{labelled} Or send TOUR.{limit}",
        *(counted + described if tight else described + counted),
        f"{bare} Or send TOUR.",
    ) or bare[:PAYLOAD_BYTES]


# The link-test bot's own help line (DM_HELP in meshdiag_prompt.py). A test keeps the two equal.
HELP_PING = ("PING = how well I hear you. PATH = your route. MULTI = all routes in 6 s. "
             "HEALTH = my status. Or ask: can you hear me?")
HELP_LINK = ("LINK = how I hear you. LINK PATH = route. LINK ADVICE = tips. "
             "History: LINK ON starts, LINK HIST shows, LINK OFF erases.")
HELP_MESH = ("MESH = the last 10 min here: packets I heard per minute and how much of the time I transmitted. "
             "I say when data is thin.")
HELP_CHAT = ("CHAT ON: a small AI on this station answers your plain messages, marked AI:. It can be wrong. "
             "CHAT OFF ends it.")
HELP_CHAT_OFF = "AI chat is switched off at this station. HELP lists what is on."


# Answers to plain questions about what the station offers (mesh_edge/linktest_live.py).
# Each fact is a sentence or two that is a correct answer by itself and names its command.
# Code picks the one whose keywords the question has, the particular before the general, and
# sends it as it stands. The chat model (mesh_edge/chat.py) is not asked: in trials it was
# given the right fact and still named another command in its answer about one time in four.
Fact = namedtuple("Fact", "name service asks text")

_HELD = r"(held|missed|saved|stored|waiting|my) (repl(y|ies)|mes+ages?|msgs?|posts?|mentions?)"
FACTS = tuple(Fact(name, service, re.compile(asks, re.I), text) for name, service, asks, text in (
    # While You Were Out.
    ("reg", "wywo", r"\b(sign(ing|ed)? ?up|register|registration|reg|enrol+)\b",
     "Send REG to sign up for held replies. I ask first, and you answer YES."),
    ("read", "wywo", r"\b(read|get|see|show|retrieve|check|fetch|view|find)\b.*\b" + _HELD + r"\b|\binbox\b",
     "Send ? to read a held reply. M gives more: the rest of a long reply, or the next one."),
    ("pause", "wywo",
     r"\b(pause|resume) (command|saving|holding|collecting|wywo|held|my|the (saving|holding|replies|mentions))\b"
     r"|\bwhat (is|does) (pause|resume)\b|\bhow (do|can|would) (i|we) (pause|resume)\b"
     r"|\bstop (it |you |the bot )?(from )?(saving|holding|keeping|collecting)\b",
     "Send PAUSE to stop saving new replies, and RESUME to start again."),
    ("leave", "privacy",
     r"\b(delete|erase|remove|forget|wipe)\b.*\b(my data|about me|you keep|you have|you store|you know"
     r"|everything you|all you|all my|everything of mine)\b|\b(delete|erase|remove|forget|wipe) (me|my (data|record|key))\b"
     r"|\bleave command\b|\bwhat (is|does) leave\b|\b(unsubscribe|opt ?out|sign ?out)\b"
     r"|\bwhat do (you|u) (keep|store|save|know|remember|have) (about|on) me\b|\bprivacy\b",
     "Send LEAVE and I delete everything I keep about you: sign-up, held replies and link history."),
    ("clear", "wywo",
     r"\b(clear|delete|erase|remove|wipe)\b.*\b(held|repl(y|ies)|mes+ages?|msgs?|posts?|mentions?)\b"
     r"|\bclear command\b|\bwhat (is|does) clear\b",
     "Send CLEAR to delete your held replies."),
    ("channels", "wywo",
     r"\bwatch(ed|ing|es)? (for me|for my|on my|my|which|what|channels?|#\w+)\b"
     r"|\b(which|what|add|remove|delete|my|wywo) channels?\b|\bchannels? (do|does|are|is) (you|u|it|wywo)\b",
     "Send WYWO CHANNELS to see which channels I watch for you. WYWO ADD #name adds one, WYWO DEL #name removes one."),
    ("kept", "wywo",
     r"\bhow long\b.*\b(kept|held|stored|saved)\b"
     r"|\bhow long (do|does|will|can|would) (you|u|it|wywo|the (bot|station)) (keep|hold|store|save)\b"
     r"|\bhow long\b.*\b(held )?(repl(y|ies)|mentions?)\b"
     r"|\b(kept|held|stored|saved)\b.*\b(how long|how many (days|hours))\b|\b(expire|retention)\b",
     "Held replies are kept for up to {kept}, then deleted."),
    ("marker", "wywo", r"!nohold|!hold|\bno ?hold\b", "{marker}"),
    ("trial", "wywo", r"\b(practice|trial|try (it|wywo|that) out|wywo test|test (wywo|it out|held repl(y|ies)))\b",
     "Send HELP WYWO TRIAL and I explain how to try held replies with a practice message."),
    # Link tests: one command each.
    ("multi", "ping", r"\bmulti\b",
     "Send MULTI and I list every route I hear your message on within 6 seconds."),
    ("health", "ping", r"\bhealth (command|check|report|show|shows|do|does|mean|means)\b|\bwhat (is|does) health\b",
     "Send HEALTH for my own status: my noise floor and how much of the time I transmit."),
    ("path", "ping", r"\bpath (command|does|do|mean|means)\b|\bwhat (is|does) path\b",
     "Send PATH and I show the route your message took to reach me."),
    # Link reports and history.
    ("advice", "link", r"\blink (advice|tips)\b",
     "Send LINK ADVICE and I say what your signal reading means and what to try, such as moving the antenna."),
    ("history", "link", r"\b(link|signal) (hist(ory)?|log|trend)\b|\blink (on|off)\b",
     "Send LINK ON and I keep a history of your signal readings, after asking you first. LINK HIST shows it "
     "and LINK OFF deletes it."),
    # Chat.
    ("chat", "chat",
     r"\bchat (on|off|mode|command)\b|\b(turn|switch|stop|end|start|exit|quit)\b.*\b(chat|ai)\b|\bai (on|off)\b"
     r"|\bhow (do|does) (the |this )?(chat|ai)\b.*\bwork",
     "Send CHAT ON to talk with the small AI on this station, and CHAT OFF to end it. Its answers can be wrong."),
    # Each service as a whole.
    ("mesh", "mesh", r"\bmesh (report|command|stats?|status|traffic|activity)\b|\bwhat (is|does) mesh\b"
                     r"|\b(traffic|congest\w*|activity) (on|in|around|at) (the |this |your )?(mesh|network|air\w*|station)\b"
                     r"|\bairtime\b|\bhow busy (is|are) (the |this |your )?(mesh|network|air\w*|station)\b",
     "Send MESH and I report the last 10 minutes here: packets heard per minute and how much of the time I was "
     "transmitting."),
    ("wywo", "wywo",
     r"\b(wywo|while you were out|held repl(y|ies)|missed (mes+ages?|mentions?|repl(y|ies))|answering machine"
     r"|voicemail|when i('m| am) (away|offline|not here))\b",
     ("WYWO (While You Were Out) holds channel replies that @mention you{marked}, up to {kept}. "
      "REG signs you up, ? reads them.",
      "WYWO (While You Were Out) holds channel replies that @mention you{marked}. REG signs you up, ? reads them.")),
    ("ping", "ping",
     r"\b(ping|pong|link ?tests?|radio check|range test)\b|\b(test|check)\b.*\b(signal|link|radio|range)\b"
     r"|\b(signal|link|radio|range) (test|check)\b",
     "Send PING and I tell you how well I hear your radio right now, and whether you reach me directly or "
     "through repeaters."),
    ("link", "link", r"\blink (command|report)\b|\blink ?iq\b|\bwhat (is|does) link\b(?! budget)",
     "Send LINK and I report how I hear you right now. LINK PATH shows the route and LINK ADVICE gives tips."),
    ("help", "help", r"\bis there (a|any) (tour|walk ?through)\b|\b(what is|whats|what does) (the |a )?tour\b"
                     r"|\btour (command|do|does)\b|\b(give|show) me (a|the) (tour|walk ?through)\b"
                     r"|\b(list|all) (of )?(the |your )?commands\b",
     "Send HELP for the list of commands{tour}."),
))
_BY_NAME = {fact.name: fact for fact in FACTS}
# The fact that tells how a service is started or stopped, for "how do I turn it on?" asked
# after an answer about that service.
_START = {"wywo": "reg", "ping": "ping", "link": "history", "mesh": "mesh", "chat": "chat"}
_STOP = {"wywo": "pause", "link": "history", "chat": "chat"}
_TURN_ON = re.compile(r"\b(turn|switch) (it |that |this )?on\b|\b(start|enable|activate|use|try) (it|that|this)\b"
                      r"|\bhow do i (start|begin|use it|get it)\b", re.I)
_TURN_OFF = re.compile(r"\b(turn|switch) (it |that |this )?off\b|\b(stop|disable|end|quit) (it|that|this)\b", re.I)
_FOLLOW_UP = re.compile(r"\b(tell me more|more about (it|that|this)|how does (it|that|this) work"
                        r"|what (is|was) (it|that|this)|explain (it|that|this))\b", re.I)
# A question about what the station offers as a whole.
OVERVIEW = re.compile(
    r"\bwhat (else )?(can|do|does|could) (you|u|this|it|the (bot|station)) (do|offer|support)\b"
    r"|\bwhat (else )?(can|do|does|could) (you|u|this|it|the (bot|station))( (know|have))?[\s?.!]*$"
    r"|\b(features?|capabilit\w+|abilit\w+|services?|functions?)\b"
    r"|\bwhat (are|r) (you|u) (for|good for|able to do)\b|\bhow (do|can) (i|we) use (you|u|this)\b"
    r"|\bwhat is this\b|\bwhat does this (do|station do|bot do)\b|\bwhat commands\b", re.I)
# The same asked with a word that the link-test bot's own table reads as a question about
# the station's health ("what features does this station have").
_OFFER = re.compile(r"\b(features?|capabilit\w+|abilit\w+|services?|functions?)\b", re.I)
# A question about how something is done, as against "anything for me?".
_HOW_TO = re.compile(r"\bhow (do|can|would|should|to|long)\b|\bcan (i|we|you|u)\b|\bwhat (does|is|are)\b"
                     r"|\bis there (a|any) way\b", re.I)
# The facts that tell how one particular thing about held replies is done.
_PARTICULAR = frozenset(("reg", "pause", "leave", "clear", "channels", "kept", "marker", "trial"))


def overview(config, limit=PAYLOAD_BYTES):
    """One line on everything that is on, for "what can you do?"."""
    on = services(config)
    parts = [text for text, enabled in (
        ("test your signal (PING)", on["ping"]),
        ("log it (LINK)" if on["ping"] else "report your signal (LINK)", on["link"]),
        ("show mesh traffic (MESH)", on["mesh"]),
        ("hold replies that @mention you (WYWO)", on["wywo"]),
        ("chat (CHAT ON)", on["chat"]),
    ) if enabled]
    if not parts:
        return "Nothing is switched on at this station right now."
    listed = ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1]
    if not tour_pages(config):
        return _fits(f"I can {listed}. Send HELP for the commands.", f"I can {listed}. Send HELP.",
                     f"I can {listed}.", limit=limit) or "Send HELP for the list of commands."
    return _fits(f"I can {listed}. Send TOUR for a walk-through.", f"I can {listed}. Send TOUR.",
                 f"I can {listed}.", limit=limit) or "Send HELP for the list of commands, or TOUR."


def describe(question, config, previous=(), limit=150, topic=None):
    """The station's own answer to a question about what it offers: (services, text).

    Both are empty for any other question. The first fact whose keywords the question has is
    chosen. A question about the station as a whole gets the overview. A follow-up that names
    nothing ("how do I turn it on?") is read against the service the last answer was about.
    limit is the room one reply has.

    topic says that the link-test bot's own table (meshdiag_prompt.py) has an answer for this
    question, and which. That answer stands unless a line here answers the question better:

    - "help": the table's help line covers the link tests only. The fact that matches is
      sent, and otherwise the overview of everything ("what can you do?").
    - "station": the table reports the station's health. A question about its features gets
      the overview. Any other is left to the table.
    - "about": a question about the held-replies service, which the table answers with one
      general line. A fact about held replies or about a person's data is sent when one
      matches ("how do I sign up?", "how do I clear them?").
    - "messages": "anything for me?" is told by the table how many replies are held. Only a
      question about how one particular thing is done gets its fact ("can I try it out?").
    - "verb": what a link-test command does. The table gives its help line for all four
      commands. The fact for the command asked about is sent.
    """
    on = services(config)
    on.update(help=True, privacy=True)

    def first(allowed=lambda fact: True):
        return next((fact for fact in FACTS if on[fact.service] and allowed(fact) and fact.asks.search(question)),
                    None)

    if topic == "station":
        return (("overview",), overview(config, limit)) if _OFFER.search(question) else ((), "")
    if topic == "about":
        chosen = first(lambda fact: fact.service in ("wywo", "privacy"))
    elif topic == "messages":
        chosen = first(lambda fact: fact.name in _PARTICULAR) if _HOW_TO.search(question) else None
    elif topic == "verb":
        chosen = first(lambda fact: fact.service == "ping")
    elif topic in (None, "help"):
        chosen = first()
        if chosen is None and (topic == "help" or OVERVIEW.search(question)):
            return ("overview",), overview(config, limit)
    else:
        return (), ""
    if chosen is None and topic is None:
        last = next((name for name in previous if on.get(name)), None)
        table = _START if _TURN_ON.search(question) else _STOP if _TURN_OFF.search(question) else None
        if last is not None and table is not None and last in table:
            chosen = _BY_NAME[table[last]]
        elif last is not None and _FOLLOW_UP.search(question):
            chosen = _BY_NAME.get(last)
    if chosen is None:
        return (), ""
    text = _worded(chosen, config, limit)
    return ((chosen.service,), text) if text else ((), "")


def _worded(fact, config, limit):
    """The fact in the station's terms: its first wording that fits, or "" when none does."""
    explicit = config.hold_policy == "EXPLICIT_HOLD"
    marker = ("A channel reply is held only when its writer adds !hold to it." if explicit else
              "A channel reply that @mentions you is held unless its writer adds !nohold to it.")
    tour = ", or TOUR for a walk-through in a few messages" if tour_pages(config) else ""
    wordings = (fact.text,) if isinstance(fact.text, str) else fact.text
    return _fits(*(wording.format(kept=kept_for(config.retention_hours), marker=marker, tour=tour,
                                  marked=" with !hold" if explicit else "") for wording in wordings),
                 limit=limit) or ""


def fact(name, config, limit=150):
    """One fact by name, or "" while its service is switched off or it does not fit."""
    on = services(config)
    on.update(help=True, privacy=True)
    found = _BY_NAME[name]
    return _worded(found, config, limit) if on[found.service] else ""


# ---------------------------------------------------------------- people not approved here
#
# What a person the station has not approved ("a visitor") is told (mesh_edge/visitors.py).
# Community WYWO and guest chat are independent. Link history stays private.
# Each line is fixed text and fits one reply of 120 bytes. A visitor is never welcomed with
# the approved handset's tour, which names commands a visitor cannot use.

# A visitor's welcome and TOUR: two messages after the first reply. The station grants a
# visitor two follow-ups (VISITOR_FOLLOW_UPS in deploy/live/pilot_requests.py).
VISITOR_PAGES = 2
# The facts above that are true of a visitor as they stand.
_VISITOR_FACTS = frozenset(("ping", "path", "mesh", "chat"))
VISITOR_HELP_PING = "PING = how well I hear you. PATH = the route your message took. Or ask: can you hear me?"
# Says what was done. For ten minutes the worker still remembers, in memory, that this
# person left (mesh_edge/visitors.py), so the line does not claim that nothing is known.
VISITOR_LEFT = "Done. I deleted what I kept about you."
VISITOR_LEAVE = "Send LEAVE and I delete what I keep about you: that I welcomed you, and when I replied to you."
# The start of every line that answers a message which could not be placed. The link-test
# bot's own pointer starts the same way (UNSURE_LEAD in meshdiag_prompt.py), so the two
# share one ration. A test keeps them equal.
VISITOR_UNSURE_LEAD = "Not sure what you asked."


def _visitor_services(config):
    on = services(config)
    on["chat"] = on["chat"] and config.visitors in ("named", "open")
    return on


def visitor_commands(config):
    """The commands a visitor can use here, as the lines name them."""
    on = _visitor_services(config)
    return [name for name, enabled in (("PING", on["ping"]), ("PATH", on["ping"]), ("MESH", on["mesh"]),
                                       ("REG", config.visitor_wywo and on["wywo"]), ("CHAT ON", on["chat"]),
                                       ("HELP", True)) if enabled]


def _named(names, last="and"):
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" {last} " + names[-1]


def visitor_limit_phrase(config):
    """A visitor's own reply limit for HELP and the welcome."""
    count = config.visitor_limit("per_10m")
    return "1 reply per 10 min" if count == 1 else f"{count} replies per 10 min"


def visitor_wait_seconds(remaining):
    """Round up to the precision of the wait displayed on the handset."""
    return math.ceil(remaining) if remaining < 60 else 60 * math.ceil(remaining / 60)


def visitor_limit_notice(reason, seconds, room=150):
    """Fit the wait in the space left in the last directed DM."""
    if seconds < 60:
        wait = f"{seconds}s"
    else:
        hours, minutes = divmod(seconds // 60, 60)
        wait = (f"{hours}h" if hours else "") + (f"{minutes}m" if minutes else "")
    return _fits(f"{reason} limit reached. Wait {wait}.", f"{reason} limit. Wait {wait}.",
                 f"{reason} cap. Wait {wait}.", f"Limit. Wait {wait}.", limit=room)


def visitor_help(config, tour=True):
    """The reply to HELP from a visitor: the topics a visitor has, and TOUR while one can be given."""
    on = _visitor_services(config)
    topics = [(name, purpose) for name, purpose, enabled in (
        ("PING", "link test", on["ping"]), ("MESH", "traffic", on["mesh"]),
        ("WYWO", "mentions", config.visitor_wywo and on["wywo"])) if enabled]
    if not topics:
        return "Nothing is switched on for visitors at this station right now."
    more = " Or send TOUR." if tour and visitor_pages(config) else ""
    if on["chat"]:
        commands = _named([f"HELP {name}" for name, _ in topics], "or")
        return f"Send {commands}. CHAT ON starts AI chat. CHAT OFF ends it.{more} {visitor_limit_phrase(config)}."
    lead = "Send HELP and a topic: " if len(topics) > 1 else "Send HELP "
    labelled = lead + ", ".join(f"{name} ({purpose})" for name, purpose in topics) + "."
    return _fits(f"{labelled}{more} Limit: {visitor_limit_phrase(config)}.", f"{labelled}{more}", labelled)


def visitor_pages(config, welcome=False):
    """A visitor's welcome, which is also their tour: two numbered messages, each one reply.

    welcome: these follow an ordinary answer to a first message, so the first one greets.
    Empty when a line does not fit, and then no welcome is given.
    """
    on = _visitor_services(config)
    name = config.pilot_companion_name or "this station's bot"
    tests = ("PING tells you how well I hear you. PATH shows the route your message took."
             if on["ping"] else "HELP lists what I answer here.")
    mesh = "MESH shows how busy the mesh is here. " if on["mesh"] else ""
    brief = "MESH shows mesh traffic. " if on["mesh"] else ""
    limit = visitor_limit_phrase(config)
    pages = (
        (f"I'm {name}, a bot on this repeater. {tests}",
         f"I'm {name}, a bot on this repeater. PING tells you how well I hear you. PATH shows your route.",
         "I'm a bot on this repeater. PING tells you how well I hear you. PATH shows your route."),
        # Include the visitor's own limit when it fits.
        (f"{mesh}HELP lists commands. Limit: {limit}. LEAVE deletes what I keep about you.",
         f"{brief}HELP lists commands. Limit: {limit}. LEAVE deletes what I keep about you.",
         f"{mesh}HELP lists commands. LEAVE deletes what I keep about you.",
         "HELP lists commands. LEAVE deletes what I keep about you."),
    )
    if on["chat"]:
        tests = "PING checks signal. PATH shows your route. CHAT ON starts AI chat."
        pages = ((f"I'm {name}. {tests}", tests), pages[1])
    if config.visitor_wywo and on["wywo"]:
        # What a person can always do: find the commands, and have what is kept deleted. LEAVE
        # cannot delete copies outside the worker (PRIVACY.md), so the line does not say "your data".
        # "? reads mentions" gives way first: the reply to YES and HELP WYWO both teach it.
        pages = (pages[0], (
            f"{brief}REG starts WYWO signup. ? reads mentions. HELP lists more. LEAVE deletes what I keep. {limit}.",
            f"{brief}REG starts WYWO signup. HELP lists more. LEAVE deletes what I keep. {limit}.",
            f"{brief}REG starts WYWO signup. HELP lists more. LEAVE deletes what I keep."))
    texts = []
    for number, wordings in enumerate(pages, 1):
        lead = f"{number}/{len(pages)}: "
        greeted = tuple("Welcome! " + lead + wording for wording in wordings) if welcome and number == 1 else ()
        text = _fits(*greeted, *(lead + wording for wording in wordings))
        if text is None:
            return []
        texts.append(text)
    return texts


def visitor_intro(config):
    """The first reply to a visitor's TOUR, and to a first message that would get no other answer."""
    count = len(visitor_pages(config))
    if not count:
        return None
    name = config.pilot_companion_name or "this station's bot"
    # The tips wait for receipts and for transmit time to spare, and a missing receipt ends
    # them (mesh_edge/visitors.py). So the line says that they take a while, and what to do
    # when none comes.
    following = f"{count} tips follow over a few minutes. If not, send HELP. Any message stops them."
    return _fits(
        f"Hi, I'm {name}, a bot on this repeater. {following}",
        f"Hi, I'm {name}, a bot. {following}",
        f"Hi, I'm {name}. {following}",
        following,
    )


def visitor_overview(config):
    """One line on what a visitor can use, for "what can you do?" and for TOUR when none can be given."""
    on = _visitor_services(config)
    wywo = bool(config.visitor_wywo and on["wywo"])
    offered = [(text, short) for text, short, enabled in (
        ("test your signal (PING)", "PING (signal)", on["ping"]),
        ("show your route (PATH)", "PATH (route)", on["ping"]),
        ("show mesh traffic (MESH)", "MESH (traffic)", on["mesh"]),
        ("save mentions (REG)", "REG (saved mentions)", wywo),
        ("chat (CHAT ON)", "CHAT ON (AI chat)", on["chat"])) if enabled]
    if not offered:
        return "Nothing is switched on for visitors at this station right now."
    parts = [text for text, _ in offered]
    # The pointer to HELP stays when the sentence is too long for it: the same things, named shortly.
    return _fits(f"I can {_named(parts)}. Send HELP for more.",
                 f"Try {', '.join(short for _, short in offered)}. Send HELP for more.",
                 f"I can {_named(parts)}.")


def visitor_approval(config):
    """The reply to a command that needs the operator's approval."""
    usable = _named(visitor_commands(config))
    return _fits(f"That needs the operator's approval at this station. Without it you can use {usable}.",
                 f"That needs the operator's approval here. You can use {usable}.",
                 "That needs the operator's approval at this station.")


def visitor_alive(config):
    return f"Online. Try {_named(visitor_commands(config), 'or')}."


def visitor_greeting(*, welcome):
    if welcome:
        return f"Hi! {VISITOR_PAGES} tips follow. Any message stops them."
    return "Hi! I got your message. Send HELP for commands."


def visitor_pointer(config):
    """The line for a message that could not be placed. At most once in ten minutes per visitor."""
    asks = " Try: can you hear me? what is my route?" if services(config)["ping"] else ""
    send = f" Or send {_named(visitor_commands(config), 'or')}."
    return _fits(VISITOR_UNSURE_LEAD + asks + send, VISITOR_UNSURE_LEAD + send)


def visitor_describe(question, config, topic=None):
    """The station's own answer to a visitor's question about what it offers: (kind, text).

    kind is "fact" for a line about something a visitor can use, "overview" for the station
    as a whole, "approval" for a service that needs the operator's approval, and None with
    empty text for any other question. topic is the keyword table's reading of the question
    (meshdiag_prompt.py), when it has one.
    """
    on = _visitor_services(config)
    on.update(help=True, privacy=True)
    chosen = next((fact for fact in FACTS if on[fact.service] and fact.asks.search(question)), None)
    if chosen is not None and config.visitor_wywo and chosen.name == "leave":
        return "fact", "Send LEAVE to delete your WYWO registration, saved mentions and visitor history."
    if chosen is not None and (chosen.name in _VISITOR_FACTS or (
            config.visitor_wywo and chosen.service == "wywo" and chosen.name != "trial")):
        text = _worded(chosen, config, PAYLOAD_BYTES)
        return ("fact", text) if text else (None, "")
    if chosen is not None and chosen.name == "leave":
        return "fact", VISITOR_LEAVE
    if chosen is not None and chosen.name != "help":
        return "approval", visitor_approval(config)
    if chosen is not None or topic == "help" or OVERVIEW.search(question):
        return "overview", visitor_overview(config)
    return None, ""
