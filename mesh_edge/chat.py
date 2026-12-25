"""Free-form chat with the on-board model, enabled separately by each radio over DM.

Everywhere else in this project the model writes nothing a person reads. Here it does, so
each of these is held in code:

- Only verified DMs from an eligible radio can reach it, and only after that radio sent
  CHAT ON. CHAT OFF ends it, and so does LEAVE.
- Every answer starts with "AI: " and goes back to that person alone, as one reply of at
  most 150 bytes. The normal reply limits for that radio still apply.
- A measured answer still comes first for a message that names what it asks the station
  about (meshdiag_prompt.pointed). The model is never asked about itself, for the time, or
  for the weather, the news, a score or a price: those get a fixed line. An answer that
  claims a reading of the person's own signal is replaced by one.
- This module saves only the approved handset's opt-in. Conversations stay in memory, so
  that each message is read in the light of the ones before it: up to eight exchanges, as
  many as fit the request. Ten quiet minutes also end a guest's opt-in.
- The conversation is what the person was sent, not only what the model wrote. A plain
  message that code answered with a line that is the same for everyone (what the station
  offers, what a word means, the clock, "I have no internet") is kept with its answer, so
  the model can read "what does that stand for?" against it. A measured reading, a count
  of held replies and anything held for the person are never shown to the model.
- The model runs only while the board has room: enough free memory, a cool CPU and a low
  load, read when the message arrives. Otherwise the person is told so in a fixed line.
- The model is in memory only while someone chats. CHAT ON has the station's server load
  it, and fifteen minutes after the model last answered this module has the server unload
  it (ChatModel). Every other request tells the server to load nothing. A plain message
  that finds the model unloaded is told to send CHAT ON, so nothing but that word costs
  the board the memory.
"""

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import math
import os
import re
import threading
import time

from . import telemetry
from .inference import NO_LOAD, absent

LABEL = "AI: "
REPLY_BYTES = 150       # one link-test reply (Governor.send_linktest)
MAX_TOKENS = 44         # the station's server stops an answer at 48 tokens. 44 fills one reply
PATIENCE = 12.0         # seconds the session waits for an answer (PilotSession._finish_linktest)
TURNS = 8               # earlier exchanges shown to the model, at most
# Room for those exchanges in one request, in tokens as _cost estimates them. The station's
# server keeps its last request in memory, so a conversation that only grows costs each time
# what is new. One that has outgrown this room is cut to half of it in one step, and the
# request after a cut is read again from the cut onwards. Measured on the Station G3 on
# 2026-12-10 with a conversation that fills the room: 2.4 s for one more message, 3.7 s for
# the request after the cut. Read with nothing in the server's memory, the full conversation
# (297 tokens) took 11.4 s, which is longer than the session waits. Half of one is about 210
# tokens, 7 to 8 s at that pace. So when no answer came in time, half is kept.
HISTORY_TOKENS = 240
# A line that code sent has not been through the model, so the next request reads it in full.
# The Station G3 read about 40 tokens a second on 2026-12-10 when cool, and 26 in the measurement
# above. The lines told since the model was last asked are therefore kept only up to this many
# tokens, as _cost estimates them, the newest first: two lines of full length, 3 to 4 s of
# reading. Without it, four lines in a row would be 7 s and more before the answer starts.
UNREAD_TOKENS = 130
IDLE_SECONDS = 600      # a conversation is forgotten after this long without a message
MAX_GUESTS = 64         # same bound as the station's visitor table
# Free memory the board must have for an answer. The station's server keeps the model's
# weights in the file cache (DEPLOYMENT.md, "Local AI on demand"), and the kernel counts that
# cache as free memory, because it can drop it and read it again: about 470 MiB of what the
# board reports free while the model is loaded. Below this level the weights no longer fit,
# and an answer would wait for the card. Measured on the Station G3 on 2026-12-24: 900 to
# 960 MiB free with the model loaded and the board idle. An answer takes 1 to 3 s on the two
# cores reserved for the model and leaves free memory unchanged.
MIN_FREE_MIB = 576
# The kernel starts limiting the CPU at 60 C on this board. An answer lifts the reading from
# about 50 C to about 62 C for a second or two. A reading already at 60 C before the answer
# means the board is warm for another reason. Loading the model warms it as an answer does:
# measured on 2026-12-24, from 45 C to about 60 C for as long as the load took, and under
# 50 C again two seconds later. A question that arrives in that moment is told so.
MAX_TEMP_C = 60
# The station's server holds no model until a request names one, and this worker asks only
# for a chat. Measured on the Station G3 on 2026-12-24 with the settings in DEPLOYMENT.md: the
# request that has the model loaded and the instruction below read takes 6 s while the model
# file is still in the file cache, and 12 s when it comes from the card. The model then takes
# about 180 MiB of free memory (170 to 190 measured), and an unload gives all of it back.
# The conversations its server keeps to save reading them again (cache-ram in its settings)
# can add up to 128 MiB while several people chat by turns.
REST_SECONDS = 900      # the model is unloaded this long after it last answered, or was asked for with CHAT ON
WAKE_SECONDS = 90       # the longest the request that has it loaded may take
# The tick that has the model unloaded comes up to 20 s after REST_SECONDS have passed, and
# later when a request is running. Until it has come, the server still holds the model: there
# is nothing to load, and the board's free memory, read with the model in it, can be below
# what a load needs. So for this long after REST_SECONDS a CHAT ON still finds the model
# counted as loaded, and is not refused for want of memory.
LATE_SECONDS = 60
LOAD_MIB = 320          # free memory a load needs on top of MIN_FREE_MIB: the model and the conversations kept
NOT_LOADED = ("waking", "asleep", "failed")   # what ChatModel.state() says while no question can be put to it

ON = ("AI chat is on. A small on-board model answers your plain messages, one at a time. "
      "It can be wrong. CHAT OFF ends it.")
GUEST_ON = ("AI chat is on. Send a plain DM. The local AI can be wrong. CHAT OFF ends it, "
            "or it ends after 10 idle minutes.")
GUEST_FULL = "All AI chats are busy. Try CHAT ON again in a few minutes."
# What CHAT ON gets in place of ON and GUEST_ON when it also has the model loaded.
ON_STARTING = ("AI chat is on. Give the AI about 15 seconds to start, then send plain messages. "
               "It can be wrong. CHAT OFF ends it.")
GUEST_ON_STARTING = ("AI chat is on. Wait about 15 seconds, then send a plain DM. The AI can be wrong. "
                     "CHAT OFF or 10 idle minutes end it.")
# CHAT ON at a moment when the board has no room to load the model. Chat stays as it was.
NO_ROOM = "AI chat can't start right now: the station is {why}. Try CHAT ON again in a few minutes."
OFF = "AI chat is off. CHAT ON turns it back on."
STATUS_ON = "AI chat is on. Plain messages get an answer marked AI:. It can be wrong. CHAT OFF ends it."
# CHAT from a person whose chat is on while the model is out of memory.
STATUS_ASLEEP = ("AI chat is on, but the AI is asleep to save memory. CHAT ON wakes it. It can be wrong. "
                 "CHAT OFF ends it.")
ABOUT = ("AI chat is off. CHAT ON: a small on-board model answers your plain messages, marked AI:. "
         "It can be wrong. CHAT OFF ends it.")
UNAVAILABLE = "AI chat is switched off at this station."
RESTING = LABEL + "resting, the station is {why}. Try again in a minute."
# The model is on another request: an earlier chat answer that ran long, or another model job.
WORKING = LABEL + "busy with another request. Try again in a few seconds."
NO_ANSWER = LABEL + "no answer came in time. Try again, or ask it in fewer words."
# A plain message that arrives while the model is being loaded, one that finds it unloaded,
# and one that arrives after a load that did not work.
STARTING = LABEL + "still starting up. Send that again in about 15 seconds."
ASLEEP = LABEL + "asleep to save memory. Send CHAT ON to wake it, then ask again."
NO_START = LABEL + "the model did not start. Send CHAT ON to try again in a few minutes."
# The model gets its own nature wrong ("Yes, I am a real person"), so it is not asked.
SELF = (LABEL + "I am a small language model on this station's own computer, with no internet. "
        "I only chat. For readings and held replies, send HELP.")
# It has no measurements, and this station's figures are all measured.
NO_READINGS = LABEL + "I can't see your signal or route. Send ping or path for those, or HELP for the list."
# What a question the table cannot place gets while chat is off, in place of the plain pointer.
# It opens with the same words, so it shares that pointer's ration.
POINTER = ("Not sure what you asked. CHAT ON lets a small on-board AI answer plain messages. "
           "Or send ping, path, health or HELP.")
CONTROLS = {"chat on": "on", "ai on": "on", "chat off": "off", "ai off": "off",
            "chat": "status", "chat help": "status", "chat status": "status",
            "help chat": "status", "help ai": "status"}

# It has no way to know these, and with the instruction below it answers as if it had.
NO_LIVE = LABEL + "I have no internet, so I can't know the weather, news, scores or prices. Ask me something else."

# Chosen on whole conversations run on a workstation copy of the station's model (LINKTEST.md,
# "Chat with the on-board model", has the figures). Against the instruction of the first
# release it far less often hands back the person's message or its own last reply, and more
# often uses what was said earlier. It also makes up weather and news, which the first one
# mostly declined to do, and no wording tried kept both. So those questions get NO_LIVE from
# code, and what the model cannot know about itself or the person's signal is kept from it in
# code as before.
SYSTEM = ("You are a friendly AI chatting by text message over a slow radio link. Follow the conversation: "
          "the earlier messages are above, so answer the newest message in their light and never repeat an "
          "earlier reply. Play along with jokes, games and stories. Every reply is short: one or two plain "
          "sentences, 25 words at most. No lists, no markdown, no emoji. You have no internet and cannot look "
          "anything up. If you do not know, say so.")


def control_action(question):
    """Recognize the same exact controls for approved and guest DMs."""
    if isinstance(question, str):
        return CONTROLS.get(" ".join(question.casefold().split()).strip(" .!?"))


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def room(values=None, *, loading=False):
    """Why the model should not run right now, or None. Read when a message arrives.

    A reading that is missing counts against: the model never runs on a guess. With LOADING
    the question is whether the model may be loaded. The board must then have the memory a
    load takes on top of what an answer needs, or the model would be loaded and not asked.
    """
    values = telemetry.host_values() if values is None else values
    free, temp, load = (values.get(name) for name in ("mem_available_mib", "cpu_temp_c", "cpu_load"))
    if not _number(free) or free < MIN_FREE_MIB + (LOAD_MIB if loading else 0):
        return "low on memory"
    if not _number(temp) or temp >= MAX_TEMP_C:
        return "warm"
    if not _number(load) or not 0 <= load < (os.cpu_count() or 1) / 2:
        return "busy"
    return None


def load_room(values=None):
    """Why the model should not be loaded right now, or None. Read when CHAT ON arrives."""
    return room(values, loading=True)


_THINK = re.compile(r"<think>.*?(?:</think>|$)", re.S | re.I)
# What the model writes in place of plain ASCII. Each is put back as text a handset can show.
_PLAIN = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-",
                        "\u2014": "-", "\u2026": "...", "\u00a0": " ", "\u00d7": "x", "\u00f7": "/",
                        "\u00b0": " deg ", "\u2248": "about ", "\u2192": "->"})
_OWN_LABEL = re.compile(r"^(?:AI|Assistant|Answer|Reply)\s*:\s*", re.I)
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")
# About the bot or the station it runs on. The model invents these, so it is not asked.
_ABOUT_ITSELF = re.compile(
    r"\b(?:are|r) (?:you|u) (?:an? |the )?(?:real |actual |live )?(?:person|human|ai|robot|machine|computer|program|alive)\b"
    r"|\b(?:who|what|where) (?:are|r) (?:you|u)\b|\bwhat can (?:you|u) do\b|\bhow old (?:are|r) (?:you|u)\b"
    r"|\bwhat (?:frequency|band|channel) (?:are|r|do) (?:you|u)\b"
    r"|\b(?:your|ur) (?:name|call ?sign|frequency|freq|location|position|coordinates|address|antenna|power|battery"
    r"|uptime|firmware|version|settings|owner|operator|maker|creator|age)\b", re.I)
_CLOCK = re.compile(
    r"\bwhat(?:'s|s| is)? (?:the )?(?:time|date|day)(?: is it| it is| now| today| here)?[\s?.!]*$"
    r"|\bwhat (?:time|day|date) is it\b|\bwhat(?:'s|s| is)? today'?s date\b", re.I)
# The weather, the news, a score or a price, asked for. Talk that only mentions one of them
# ("the weather was nice so i went for a hike") stays with the model.
_LIVE = re.compile(
    r"\b(?:what|how)(?:'s|s| is| was| will| are| does| do| about)? (?:the |that |this |our |your |today'?s |tomorrow'?s )?"
    r"(?:local |current )?(?:weather|forecast)\b"
    r"|\b(?:tell|give|show|get) me (?:the |a |today'?s |tomorrow'?s )?(?:local |current )?(?:weather|forecast)\b"
    r"|\b(?:any|check the|know the|got the|have the) (?:weather|forecast)\b"
    r"|^\W*(?:the )?(?:weather|forecast)\b(?: (?:today|tomorrow|tonight|now|outside|report|update|like|this \w+"
    r"|for [\w ]+|in [\w ]+))*\W*$"
    r"|\b(?:is|will|was|did) it (?:going to |gonna )?(?:rain|snow|storm|hail|freez)\w*"
    r"|\b(?:is|will) it (?:be |going to be |gonna be )?(?:hot|cold|warm|windy|sunny|cloudy|humid|freezing)\b"
    r"[^.!?]*\b(?:today|tomorrow|tonight|outside|out|now|week|weekend)\b"
    r"|\bhow (?:hot|cold|warm|windy|humid) is it\b"
    r"|\bwhat(?:'s|s| is)? the temp(?:erature)?(?: (?:outside|today|tonight|now|right now|there|here|in \w+))*[\s?.!]*$"
    r"|\bwhat(?:'s|s| is| was)? (?:in |on )?the (?:latest |local |world )?(?:news|headlines)\b"
    r"|\b(?:any|latest|today'?s|local|world) (?:news|headlines)\b"
    r"|\b(?:tell|give|show|get|read) me (?:the |some |today'?s )?(?:latest |local |world )?(?:news|headlines)\b"
    r"|\b(?:what|anything|something)\b[^.!?]*\bin the news\b"
    r"|\bwho (?:won|is winning|is playing)\b.*\b(?:game|match|race|election|series|fight|super ?bowl|tonight"
    r"|last night|today|yesterday)\b"
    r"|\bdid the \w+ (?:win|lose|play)\b"
    r"|\bwhat(?:'s|s| is| was)? the (?:final )?score\b"
    r"|\b(?:stock|share|gas|bitcoin|crypto|gold|oil) prices?\b|\bprice of (?:gas|bitcoin|gold|oil)\b", re.I)
# A sentence that reports the person's own signal, route or link, or says it hears them.
_READING = re.compile(
    r"\b(?:your|my|the) (?:signal|snr|rssi|link|route|path)\b[^.?!]*\b(?:is|was|are|were|at|of|looks?|seems?)\b"
    r"|\bsignal\b[^.?!]*\d|\bi (?:can |could |do |did )?hear(?:d)? you\b|\b(?:hear|hearing|read|reading) you\b", re.I)


def station_clock(now=None):
    """The station's own clock, for a question about the time or the date."""
    return LABEL + "The station clock says " + time.strftime("%a %d %b %Y, %H:%M %Z.", time.localtime(now))


def shape(raw, limit):
    """One printable ASCII line of at most LIMIT bytes from what the model wrote, or ""."""
    if not isinstance(raw, str) or type(limit) is not int or limit < 16:
        return ""
    text = _THINK.sub(" ", raw).translate(_PLAIN)
    # Markdown marks: a bullet, number or heading at the start of a line, then bold and code marks.
    text = re.sub(r"(?m)^\s*(?:[-+*]|#+|\d{1,2}[.)])\s+", "", text)
    text = re.sub(r"\*\*|__|`+", "", text)
    # *word* is emphasis. A star between two numbers or two spaces is arithmetic and stays.
    text = re.sub(r"(?<![\w*])\*(?=\S)([^*]*?)(?<=\S)\*(?![\w*])", r"\1", text)
    text = " ".join("".join(c if 32 <= ord(c) < 127 else " " for c in text).split())
    text = _OWN_LABEL.sub("", text)
    if len(text) <= limit:
        return text
    # Too long for one reply. Keep whole sentences when that keeps a fair share of it.
    ends = [m.end() for m in _SENTENCE_END.finditer(text) if m.end() <= limit]
    if ends and ends[-1] >= limit * 0.4:
        return text[:ends[-1]]
    cut = text[:limit - 3]
    return cut[:cut.rfind(" ")].rstrip(" ,;:-") + "..." if " " in cut else cut + "..."


def _cost(text):
    """A generous estimate of the tokens one message adds to a request."""
    return len(text) // 3 + 6


def _fit(turns, count, room):
    """The newest exchanges that fit ROOM, COUNT of them at most. The newest one always stays."""
    kept, used = [], 0
    for asked, said in reversed(turns):
        used += _cost(asked) + _cost(said)
        if kept and (len(kept) >= count or used > room):
            break
        kept.append((asked, said))
    return tuple(reversed(kept))


class NotLoaded(Exception):
    """The server holds no model, and the request told it to load none."""


def _query(messages, model_id, timeout):
    """Ask the local server for one short answer. The text, or None.

    The server is told to load nothing for it (NO_LOAD). NotLoaded when it answers that it
    does not hold the model.
    """
    # Local HTTPConnection never follows redirections or honors environment proxies.
    # presence_penalty makes words already in the conversation a little less likely. Without
    # it the model often hands back the person's own message or its last reply.
    body = {"model": model_id, "messages": messages, "max_tokens": MAX_TOKENS, "temperature": 0.7,
            "top_p": 0.8, "top_k": 20, "presence_penalty": 1.0, "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": False}}
    conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=timeout)
    try:
        conn.request("POST", "/v1/chat/completions" + NO_LOAD, json.dumps(body),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read(16385)
    finally:
        conn.close()
    if absent(response.status, raw):
        raise NotLoaded
    if response.status != 200 or len(raw) > 16384:
        return None
    return json.loads(raw)["choices"][0]["message"]["content"]


def _wake(model_id, system, timeout, load=True):
    """Have the server load the model and read the instruction every chat request opens with.

    A server that holds no model loads the one a request names before it answers, and it
    keeps what it has read. One answer token is therefore enough, and the first question
    then costs only its own words. True when the server answered.

    Without LOAD the same request tells the server to load nothing. It is for a CHAT ON that
    finds the model counted as loaded: the server's own idle time starts again with it, and
    the answer shows whether the server still holds the model. False when it says that it
    does not, None for any other answer that is not the model's.
    """
    body = {"model": model_id, "messages": [{"role": "system", "content": system}, {"role": "user", "content": "hi"}],
            "max_tokens": 1, "cache_prompt": True, "chat_template_kwargs": {"enable_thinking": False}}
    conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=timeout)
    try:
        conn.request("POST", "/v1/chat/completions" + ("" if load else NO_LOAD), json.dumps(body),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read(16385)
    finally:
        conn.close()
    if response.status == 200:
        return True
    return False if not load and absent(response.status, raw) else None


def _rest(model_id, timeout=3):
    """Ask the server to end the process that holds the model. True when it says it did.

    It refuses when it does not hold the model, and a server that keeps its one model for
    good has no such request at all. Both are harmless: this worker then only stops asking.
    """
    conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=timeout)
    try:
        conn.request("POST", "/models/unload", json.dumps({"model": model_id}), {"Content-Type": "application/json"})
        response = conn.getresponse()
        response.read(1025)
    finally:
        conn.close()
    return response.status == 200


def _spawn(run, name):
    """A load or an unload waits for the server, so each gets a thread of its own, one that never holds up exit."""
    threading.Thread(target=run, name=name, daemon=True).start()


class ChatModel:
    """One answer at a time, on its own thread. The lock is shared with the other model jobs.

    It also keeps the model in memory only while it is used. wake() has the server load it,
    for CHAT ON. idle(), called from the service's tick, has the server unload it REST_SECONDS
    after it was last asked. In between, state() says whether a question can be put to it.
    Only the running service does this (LIVE says whether it runs). In any other worker, and
    in every test of one, the model counts as loaded and no connection is opened for it.

    The server is not asked what it holds: this object keeps count. Three rules keep the
    count from having the model loaded by anything but CHAT ON:

    - Every question tells the server to load nothing (NO_LOAD). One the server refuses for
      want of a model ends the count (_gone), and the person is told to send CHAT ON.
    - The server has an idle time of its own, counted from the last request that reached the
      model's process, and it loads a model it has put to sleep for any request. That time
      is set longer than REST_SECONDS, LATE_SECONDS and WAKE_SECONDS together (DEPLOYMENT.md,
      "Local AI on demand"), and this object's time starts again only when the model's
      process has answered: a load, a question, or the request of a CHAT ON that finds the
      model counted as loaded, which loads nothing (_renewing). A request that got no answer
      starts nothing again. So the server's time cannot end while this object still counts.
    - wake() asks whether the board has the memory a load takes before every load it
      starts, and so does that request of a CHAT ON if it finds that the server has lost
      the model.

    wake(), idle() and submit() are called from the session thread. The requests they start
    run on threads of their own. GUARD is held wherever the fields under it are read or
    changed together, the clock is read under it wherever a time is compared, and it is
    never held across a request.
    """

    def __init__(self, model_id="qwen3-0.6b", *, model_lock=None, query=_query, live=None, wake=_wake, rest=_rest,
                 clock=time.monotonic, spawn=_spawn):
        self.model_id, self.query = model_id, query
        self.lock = model_lock if model_lock is not None else threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chat")
        self.calls = self.failed = 0
        self.last_seconds = None
        self.live, self.wake_request, self.rest_request, self.clock, self.spawn = live, wake, rest, clock, spawn
        self.switch = threading.Lock()  # one load, renewal or unload request at a time
        self.guard = threading.Lock()
        self.used = None        # when the model was last asked or asked for, while it counts as loaded
        self.waking = False     # a load is under way
        self.renewing = False   # a request for a CHAT ON that found the model loaded is under way
        self.stalled = None     # when the last load failed, until another is tried
        # Whether the server holds the model is not known: the service has just started, or
        # a load failed and the server may still finish it. The next tick asks for an unload.
        self.unsettled = True
        self.loads = self.load_failed = self.unloads = self.lost = 0
        self.load_seconds = None

    def _managing(self):
        return self.live is not None and bool(self.live())

    def _state(self, now):
        """state() in the worker that loads and unloads the model. GUARD is held."""
        if self.waking:
            return "waking"
        if self.used is not None and 0 <= now - self.used < REST_SECONDS:
            return "awake"
        if self.stalled is not None and 0 <= now - self.stalled < REST_SECONDS:
            return "failed"
        return "asleep"

    def state(self):
        """"awake", "waking", "asleep" or "failed": whether a question can be put to the model.

        "failed" is "asleep" after a load that did not work, for as long as that is news.
        """
        if not self._managing():
            return "awake"
        with self.guard:
            return self._state(self.clock())

    def wake(self, system, room=None):
        """Called for CHAT ON: have the model loaded, or keep a loaded one for another REST_SECONDS.

        False when the model counts as loaded, True when it is being loaded, or the reason (a
        str) why the board has no room to load it now. ROOM is load_room. It is asked here,
        before a load is started and for the same reading of the count the load starts from.
        For a model that counts as loaded it is asked only if the server turns out to have
        lost it (_renewing).
        """
        if not self._managing():
            return False
        clear = room is None        # whether the board is known to have the memory for a load
        while True:
            with self.guard:
                now = self.clock()
                if self.waking:
                    return True
                if self.used is not None and 0 <= now - self.used < REST_SECONDS + LATE_SECONDS:
                    # Loaded, as far as this worker knows. The count runs from now on, and
                    # the request started below settles whether that was right.
                    before, self.used = self.used, now
                    if self.renewing:
                        return False
                    self.renewing, load = True, False
                    break
                if clear:
                    self.waking, self.stalled, load = True, None, True
                    self.loads += 1
                    break
            # Not loaded. The board's readings are taken with GUARD free, and the count is
            # read again after them.
            why = room()
            if why:
                return why
            clear = True
        try:
            if load:
                self.spawn(lambda: self._waking(system, now), "chat-wake")
            else:
                self.spawn(lambda: self._renewing(system, room), "chat-renew")
        except RuntimeError:
            # No thread can be started: the worker is closing down.
            if load:
                self._woke(False, now)
            else:
                with self.guard:
                    self.renewing = False
                    if self.used == now:
                        self.used = before      # nothing was sent, so the count runs on from where it was
        return load

    def _waking(self, system, start):
        """The request that has the model loaded. Runs on a thread of its own."""
        loaded = False
        try:
            with self.switch:
                loaded = self.wake_request(self.model_id, system, WAKE_SECONDS) is True
        except (OSError, http.client.HTTPException, ValueError, TypeError):
            pass
        finally:
            self._woke(loaded, start)

    def _woke(self, loaded, start):
        now = self.clock()
        with self.guard:
            self.load_seconds = now - start
            if loaded:
                self.used, self.unsettled = now, False
            else:
                self.load_failed += 1
                self.used, self.stalled, self.unsettled = None, now, True
            self.waking = False

    def _renewing(self, system, room):
        """The request for a CHAT ON that found the model counted as loaded. Runs on a thread of its own.

        It loads nothing. If the server says that it no longer holds the model (the kernel
        ended its process, or the server was started again), the model is loaded after all,
        provided the board has the memory for a load. If the server gives no clear answer,
        the count ends as after a load that failed.
        """
        held = start = None
        try:
            with self.switch:
                held = self.wake_request(self.model_id, system, WAKE_SECONDS, False)
        except ConnectionRefusedError:
            held = False    # no server, so no model
        except (OSError, http.client.HTTPException, ValueError, TypeError):
            pass
        again = False
        try:
            again = held is False and (room is None or not room())
        finally:
            # Whatever happened above, this request is over: the next CHAT ON sends its own.
            start = self._renewed(held, again)
        if start is not None:
            self._waking(system, start)

    def _renewed(self, held, again):
        """Take in what the request of _renewing found. The time a load starts from, or None for no load."""
        now = self.clock()
        with self.guard:
            self.renewing = False
            if self.waking:
                return None     # a load has been started since then, and it decides
            if held is True:
                if self.used is not None:
                    self.used = now
                return None
            if self.used is not None:
                if held is False:
                    self.lost += 1      # this request is the one that found out. A question may have been first (_gone)
                if not again:
                    self.used, self.unsettled = None, held is not False
                    self.stalled = None if held is False else now
            if not again:
                return None
            self.waking, self.stalled = True, None
            self.loads += 1
        return now

    def _gone(self, failed):
        """A question found that the server does not hold the model. Runs on the question's thread.

        FAILED when nothing listens where the server should be. The count ends either way: no
        further question is sent until CHAT ON has had the model loaded again.
        """
        now = self.clock()
        with self.guard:
            if self.waking or self.used is None:
                return
            self.lost += 1
            self.used, self.unsettled = None, False
            self.stalled = now if failed else None

    def idle(self):
        """Called from the service's tick: have the server unload a model nobody has asked for REST_SECONDS.

        It also asks once after the service starts and once after a load that failed, when
        this worker cannot know what the server holds.
        """
        if not self._managing() or self.lock.locked():
            return
        with self.guard:
            now = self.clock()
            if self.waking:
                return
            if self.used is not None and 0 <= now - self.used < REST_SECONDS:
                return
            if self.used is None and not self.unsettled:
                return
            self.used, self.unsettled = None, False
            self.unloads += 1
        try:
            self.spawn(self._resting, "chat-rest")
        except RuntimeError:
            pass

    def _resting(self):
        """The request that has the model unloaded. Runs on a thread of its own."""
        try:
            with self.switch:
                with self.guard:
                    # CHAT ON may have come since this was asked for. The model is wanted again then.
                    wanted = self.waking or self.used is not None
                if not wanted:
                    self.rest_request(self.model_id)
        except (OSError, http.client.HTTPException, ValueError, TypeError):
            pass

    def _touch(self):
        now = self.clock()
        with self.guard:
            if self.used is not None:
                self.used = now

    def loading(self):
        """Counts for the status. "model" is None in a worker that does not load or unload it.

        "lost" counts the times the server said that it did not hold a model that counted as
        loaded, or was not there at all. A CHAT ON whose request got no clear answer is not
        among them: it shows as "failed".
        """
        return {"model": self.state() if self._managing() else None, "loads": self.loads,
                "load_failed": self.load_failed, "unloads": self.unloads, "lost": self.lost,
                "load_seconds": self.load_seconds}

    def submit(self, messages):
        if not self.lock.acquire(blocking=False):
            return None
        try:
            result = self.pool.submit(self._run, messages)
        except RuntimeError:
            self.lock.release()
            return None
        self.calls += 1
        result.add_done_callback(lambda future: self.lock.release())
        return result

    def _run(self, messages):
        start = time.monotonic()
        try:
            # One second less than the session waits, so a slow call ends before its slot does.
            answer = self.query(messages, self.model_id, PATIENCE - 1)
            if answer is not None:
                # The model's process answered, so the server's idle time has started again
                # too. The fifteen minutes run from here, and from nothing less.
                self._touch()
            return answer
        except NotLoaded:
            self._gone(False)
            return None
        except ConnectionRefusedError:
            self.failed += 1
            self._gone(True)
            return None
        except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, IndexError):
            self.failed += 1
            return None
        finally:
            self.last_seconds = time.monotonic() - start

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)


class _Conversation:
    """The session thread owns chat history. Only the model call runs elsewhere."""

    def __init__(self, model, available, clock, stamp, room, load_room):
        self.model, self.available, self.clock, self.stamp, self.room = model, available, clock, stamp, room
        self.load_room = load_room
        self.system = SYSTEM
        self.turns = {}     # radio -> (when last used, the exchanges kept)
        self.unread = {}    # radio -> how many of the newest exchanges the model has not been shown
        self.refused = self.answered = self.replaced = 0

    def forget(self, key):
        self.turns.pop(key, None)
        self.unread.pop(key, None)

    def model_state(self):
        """ChatModel.state(). A model object that cannot say counts as loaded ("awake")."""
        state = getattr(self.model, "state", None)
        state = state() if callable(state) else None
        return state if state in NOT_LOADED else "awake"

    def model_loaded(self):
        """Whether a question can be put to the model now."""
        return self.model_state() == "awake"

    def ready(self):
        """Whether a request would be put to the model now: it is in memory and the board has room for an answer."""
        return self.model_loaded() and not self.room()

    def _asleep(self, state):
        """The line for a plain message while no question can be put to the model."""
        return {"waking": STARTING, "failed": NO_START}.get(state, ASLEEP)

    def _starting(self):
        """Have the model loaded for a chat that is being turned on.

        False when it is in memory, True when it is being loaded, or the reason (a str) why
        the board has no room to load it now. The model object decides all three from one
        reading of where it stands (ChatModel.wake). One that has no such call, or answers
        it with anything else, counts as loaded.
        """
        wake = getattr(self.model, "wake", None)
        starting = wake(self.system, self.load_room) if callable(wake) else False
        if isinstance(starting, str):
            self.refused += 1
            return starting
        return starting is True

    def _status(self):
        """The reply to CHAT from a person whose chat is on."""
        return STATUS_ASLEEP if self.model_state() in ("asleep", "failed") else STATUS_ON

    def _conversation(self, key):
        """(when it was last added to, its exchanges). No exchanges once it has been quiet too long."""
        now = self.clock()
        last, turns = self.turns.get(key, (now, ()))
        if not 0 <= now - last <= IDLE_SECONDS:
            turns = ()
        return last, turns

    def _keep(self, key, turns, asked, said):
        """Add one exchange to TURNS. A conversation that has outgrown its room is cut to half of it."""
        kept = (*turns, (asked, said))
        if len(kept) > TURNS or sum(_cost(a) + _cost(b) for a, b in kept) > HISTORY_TOKENS:
            kept = _fit(kept, TURNS // 2, HISTORY_TOKENS // 2)
        self.turns[key] = (self.clock(), kept)

    def told(self, key, question, said):
        """Keep an exchange that code answered as part of the conversation. Returns SAID.

        The person reads one conversation on their handset: their messages and every reply to
        them. Until 2026-12-10 the model was shown only the replies it had written itself, so
        after "what is wywo" and the station's line about it, "what does that stand for?"
        reached the model with nothing before it. The caller passes only lines that are the
        same for everyone at this station (mesh_edge/linktest_live.py says which).

        Of the lines told since the model was last asked, the newest stay, up to UNREAD_TOKENS.
        """
        if isinstance(question, str) and isinstance(said, str) and said:
            turns = self._conversation(key)[1]
            self._keep(key, turns, question, said.removeprefix(LABEL))
            when, kept = self.turns[key]
            unread = min(self.unread.get(key, 0) + 1, len(kept))
            while unread > 1 and sum(_cost(a) + _cost(b) for a, b in kept[-unread:]) > UNREAD_TOKENS:
                kept = kept[:-unread] + kept[1 - unread:]
                unread -= 1
            self.turns[key], self.unread[key] = (when, kept), unread
        return said

    def answer(self, key, question, *, about_bot=False):
        """A fixed line to send now, or (future, finish) for the session to wait on."""
        if about_bot or _ABOUT_ITSELF.search(question):
            return self.told(key, question, SELF)
        if _CLOCK.search(question):
            return self.told(key, question, station_clock(self.stamp()))
        if _LIVE.search(question):
            return self.told(key, question, NO_LIVE)
        state = self.model_state()
        if state != "awake":
            # Only CHAT ON has the model loaded. A plain message is no reason to, however long
            # ago chat was turned on. The line is not kept as part of the conversation.
            return self._asleep(state)
        why = self.room()
        if why:
            self.refused += 1
            return RESTING.format(why=why)
        last, turns = self._conversation(key)
        messages = [{"role": "system", "content": self.system}]
        for asked, said in turns:
            messages += [{"role": "user", "content": asked}, {"role": "assistant", "content": said}]
        messages.append({"role": "user", "content": question})
        future = self.model.submit(messages)
        if future is None:
            return WORKING
        # The model is reading the whole conversation now.
        self.unread.pop(key, None)

        def finish(raw):
            """Runs on the session thread once the model has answered or time is up."""
            text = shape(raw, REPLY_BYTES - len(LABEL))
            if not text:
                state = self.model_state()
                if state != "awake":
                    # The server turned out not to hold the model (ChatModel._run): it read
                    # nothing, so the conversation stays as it is. The same line when the
                    # fifteen minutes ended while this question went unanswered.
                    return self._asleep(state)
                if turns:
                    # No answer in time. The server may have had to read the whole conversation
                    # again, so less of it is kept: the next request is one it can finish.
                    self.turns[key] = (last, _fit(turns, TURNS // 2, HISTORY_TOKENS // 2))
                return NO_ANSWER
            if _READING.search(text):
                self.replaced += 1
                return NO_READINGS
            self._keep(key, turns, question, text)
            self.answered += 1
            return LABEL + text

        finish.patience = PATIENCE
        return future, finish


class Chat(_Conversation):
    """The approved radio's preference survives a worker restart."""

    def __init__(self, db, model, *, available=lambda: True, clock=time.monotonic, stamp=time.time, room=room,
                 load_room=load_room):
        super().__init__(model, available, clock, stamp, room, load_room)
        self.db = db
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS chat_optin(public_key TEXT PRIMARY KEY, since REAL NOT NULL)")

    def on(self, key):
        return bool(self.available() and self.db.execute(
            "SELECT 1 FROM chat_optin WHERE public_key=?", (key,)).fetchone())

    def forget(self, key):
        """Chat off and the conversation gone. The caller owns the transaction."""
        self.db.execute("DELETE FROM chat_optin WHERE public_key=?", (key,))
        super().forget(key)

    def control(self, key, question):
        """The fixed reply to CHAT, CHAT ON or CHAT OFF, or None for any other message."""
        action = control_action(question)
        if action is None:
            return None
        if action == "off":
            with self.db:
                self.forget(key)
            return OFF
        if not self.available():
            return UNAVAILABLE
        if action == "on":
            starting = self._starting()
            if isinstance(starting, str):
                return NO_ROOM.format(why=starting)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO chat_optin VALUES(?,?)", (key, self.stamp()))
            return ON_STARTING if starting else ON
        return self._status() if self.on(key) else ABOUT

    def idle(self):
        """Called from the service's tick: a model nobody has asked for REST_SECONDS leaves memory."""
        idle = getattr(self.model, "idle", None)
        if callable(idle):
            idle()

    def status(self):
        loading = getattr(self.model, "loading", None)
        return {"available": bool(self.available()),
                "on": self.db.execute("SELECT count(*) FROM chat_optin").fetchone()[0],
                "calls": self.model.calls, "answered": self.answered, "failed": self.model.failed,
                "refused": self.refused, "replaced": self.replaced, "last_seconds": self.model.last_seconds,
                **(loading() if callable(loading) else {})}

    def close(self):
        self.model.close()


class GuestChat(_Conversation):
    """A guest opts in for this session only. Each key has its own in-memory history."""

    def __init__(self, chat):
        # Share the same nonblocking model and host checks. Never access chat_optin.
        super().__init__(chat.model, chat.available, chat.clock, chat.stamp, chat.room, chat.load_room)

    def clear(self):
        self.turns.clear()
        self.unread.clear()

    def prune(self):
        if not self.available():
            self.clear()
            return
        now = self.clock()
        for key, (when, _) in tuple(self.turns.items()):
            if not 0 <= now - when < IDLE_SECONDS:
                self.forget(key)

    def on(self, key):
        self.prune()
        return key in self.turns

    def control(self, key, question):
        action = control_action(question)
        if action is None:
            return None
        if action == "off":
            self.forget(key)
            return OFF
        self.prune()
        if not self.available():
            return UNAVAILABLE
        if action == "on":
            if key not in self.turns and len(self.turns) >= MAX_GUESTS:
                return GUEST_FULL
            starting = self._starting()
            if isinstance(starting, str):
                return NO_ROOM.format(why=starting)
            self.turns[key] = (self.clock(), self.turns.get(key, (None, ()))[1])
            return GUEST_ON_STARTING if starting else GUEST_ON
        return self._status() if key in self.turns else ABOUT

    def told(self, key, question, said):
        return super().told(key, question, said) if self.on(key) else said

    def answer(self, key, question, *, about_bot=False):
        if not self.on(key):
            return None
        # Identity distinguishes a new chat even if the same radio turns chat
        # off and back on while the previous model call is still running.
        session = self.turns[key] = (self.clock(), self.turns[key][1])
        result = super().answer(key, question, about_bot=about_bot)
        if not isinstance(result, tuple):
            return result
        future, finish = result

        def complete(raw):
            if self.on(key) and self.turns[key] is session:
                return finish(raw)
            return None

        complete.patience = finish.patience
        return future, complete

    def status(self):
        self.prune()
        return {"on": len(self.turns), "answered": self.answered, "refused": self.refused, "replaced": self.replaced}
