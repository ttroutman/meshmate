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
# Free memory the board must have. It is the level the link-test model's guard accepts once
# it is running (mesh_edge/inference.py). Measured on the Station G3 on 2026-12-10: an answer
# takes 1 to 3 s on the two cores reserved for the model and leaves free memory unchanged.
MIN_FREE_MIB = 384
# The kernel starts limiting the CPU at 60 C on this board. An answer lifts the reading from
# about 50 C to about 62 C for a second or two. A reading already at 60 C before the answer
# means the board is warm for another reason.
MAX_TEMP_C = 60

ON = ("AI chat is on. A small on-board model answers your plain messages, one at a time. "
      "It can be wrong. CHAT OFF ends it.")
GUEST_ON = ("AI chat is on. Send a plain DM. The local AI can be wrong. CHAT OFF ends it, "
            "or it ends after 10 idle minutes.")
GUEST_FULL = "All AI chats are busy. Try CHAT ON again in a few minutes."
OFF = "AI chat is off. CHAT ON turns it back on."
STATUS_ON = "AI chat is on. Plain messages get an answer marked AI:. It can be wrong. CHAT OFF ends it."
ABOUT = ("AI chat is off. CHAT ON: a small on-board model answers your plain messages, marked AI:. "
         "It can be wrong. CHAT OFF ends it.")
UNAVAILABLE = "AI chat is switched off at this station."
RESTING = LABEL + "resting, the station is {why}. Try again in a minute."
# The model is on another request: an earlier chat answer that ran long, or another model job.
WORKING = LABEL + "busy with another request. Try again in a few seconds."
NO_ANSWER = LABEL + "no answer came in time. Try again, or ask it in fewer words."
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


def room(values=None):
    """Why the model should not run right now, or None. Read when a message arrives.

    A reading that is missing counts against: the model never runs on a guess.
    """
    values = telemetry.host_values() if values is None else values
    free, temp, load = (values.get(name) for name in ("mem_available_mib", "cpu_temp_c", "cpu_load"))
    if not _number(free) or free < MIN_FREE_MIB:
        return "low on memory"
    if not _number(temp) or temp >= MAX_TEMP_C:
        return "warm"
    if not _number(load) or not 0 <= load < (os.cpu_count() or 1) / 2:
        return "busy"
    return None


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


def _query(messages, model_id, timeout):
    """Ask the local server for one short answer. The text, or None."""
    # Local HTTPConnection never follows redirections or honors environment proxies.
    # presence_penalty makes words already in the conversation a little less likely. Without
    # it the model often hands back the person's own message or its last reply.
    body = {"model": model_id, "messages": messages, "max_tokens": MAX_TOKENS, "temperature": 0.7,
            "top_p": 0.8, "top_k": 20, "presence_penalty": 1.0, "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": False}}
    conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=timeout)
    try:
        conn.request("POST", "/v1/chat/completions", json.dumps(body), {"Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read(16385)
    finally:
        conn.close()
    if response.status != 200 or len(raw) > 16384:
        return None
    return json.loads(raw)["choices"][0]["message"]["content"]


class ChatModel:
    """One answer at a time, on its own thread. The lock is shared with the other model jobs."""

    def __init__(self, model_id="qwen3-0.6b", *, model_lock=None, query=_query):
        self.model_id, self.query = model_id, query
        self.lock = model_lock if model_lock is not None else threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chat")
        self.calls = self.failed = 0
        self.last_seconds = None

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
            return self.query(messages, self.model_id, PATIENCE - 1)
        except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, IndexError):
            self.failed += 1
            return None
        finally:
            self.last_seconds = time.monotonic() - start

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)


class _Conversation:
    """The session thread owns chat history. Only the model call runs elsewhere."""

    def __init__(self, model, available, clock, stamp, room):
        self.model, self.available, self.clock, self.stamp, self.room = model, available, clock, stamp, room
        self.system = SYSTEM
        self.turns = {}     # radio -> (when last used, the exchanges kept)
        self.unread = {}    # radio -> how many of the newest exchanges the model has not been shown
        self.refused = self.answered = self.replaced = 0

    def forget(self, key):
        self.turns.pop(key, None)
        self.unread.pop(key, None)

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

    def __init__(self, db, model, *, available=lambda: True, clock=time.monotonic, stamp=time.time, room=room):
        super().__init__(model, available, clock, stamp, room)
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
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO chat_optin VALUES(?,?)", (key, self.stamp()))
            return ON
        return STATUS_ON if self.on(key) else ABOUT

    def status(self):
        return {"available": bool(self.available()),
                "on": self.db.execute("SELECT count(*) FROM chat_optin").fetchone()[0],
                "calls": self.model.calls, "answered": self.answered, "failed": self.model.failed,
                "refused": self.refused, "replaced": self.replaced, "last_seconds": self.model.last_seconds}

    def close(self):
        self.model.close()


class GuestChat(_Conversation):
    """A guest opts in for this session only. Each key has its own in-memory history."""

    def __init__(self, chat):
        # Share the same nonblocking model and host checks. Never access chat_optin.
        super().__init__(chat.model, chat.available, chat.clock, chat.stamp, chat.room)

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
            self.turns[key] = (self.clock(), self.turns.get(key, (None, ()))[1])
            return GUEST_ON
        return STATUS_ON if key in self.turns else ABOUT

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
