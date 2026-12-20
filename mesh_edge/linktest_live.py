"""Compose a single solicited reply. Only the pilot governor can hand it to openHop."""

import re
import sqlite3

import meshdiag_prompt as prompt

from .community_wywo import pairing_text
from .linkiq import correlate, observation_fields
from .linktest import LinkTest
from .linktest_facts import delivery
from .wywo import printable


PAIR_HELP = "Send WYWO PAIR or WYWO UNPAIR here. Use the pairing code only on the second radio."
PAIR_UNAVAILABLE = "WYWO pairing is unavailable on this station."
REPATH_REPLY = "Route check. Send PING."


def _pairing(event):
    """The native companion delivers pairing commands as plain DM questions."""
    question = event.get("question")
    if event.get("text") != "LLM ASK" or not isinstance(question, str):
        return None
    # Someone might paste just the code on the wrong radio. Keep it out of chat, too.
    if re.fullmatch(r"[0-9a-fA-F]{12}", question.strip()):
        return "INVALID"
    return pairing_text(question)


class LiveLinkTest:
    def __init__(self, shadow, config, settings, model, headroom, answers=None, reference=None, chat=None,
                 welcome=None, describe=None, topic_shadow=None, pair_command=None, usage=None):
        self.pair_command = pair_command
        # usage(question) gives the station's counts of who used it (mesh_edge/usage.py), or
        # None when the question asks for none. Only a verified approved handset gets here.
        self.usage = usage
        self.topic_shadow = topic_shadow
        # describe(question, services the last such answer was about, topic) gives (services,
        # text): the station's own answer to a question about what it offers
        # (mesh_edge/features.py). topic says which answer the table has for the question,
        # when it has one.
        self.describe = describe
        # public key -> (when, services): what the last such answer was about, so that "how do
        # I turn it on?" can be read against it. In memory, for ten minutes, gone on LEAVE.
        self.described = {}
        # Free-form chat for a person who asked for it (mesh_edge/chat.py), or None.
        self.chat = chat
        # Gives the tour's introduction while the handset is owed its welcome, else None
        # (mesh_edge/tour.py).
        self.welcome = welcome
        self.shadow = shadow
        self.station = config.pilot_companion_key
        self.users = dict(config.users)
        # The commissioned SNR reference, read when a reply is built.
        self.reference = reference or (lambda: config.snr_reference)
        # On air the mention, byte overhead and self-loop check must use the
        # name of the transmitting companion, even with template placeholders.
        self.worker = LinkTest(**(settings | {"bot_name": config.pilot_companion_name}))
        self.model = model
        self.headroom = headroom
        # topic -> callable(public_key, observation) returning the text another
        # service gives for it. Only topics whose feature is enabled are present.
        self.answers = dict(answers or {})

    def forget(self, key):
        self.described.pop(key, None)

    def _delivery(self, key):
        """How replies to this handset fared lately (linktest_facts.delivery), or None.

        Read on the session thread, which owns the database (finalize). A database without
        the ledger, as some tests build, says nothing."""
        try:
            return delivery(self.shadow.db, "delivery_transactions", "public_key", key, self.shadow.clock())
        except sqlite3.Error:
            return None

    def _described(self, key, question, topic=None):
        """The station's own line for a question about what it offers, or None."""
        if self.describe is None:
            return None
        now = self.shadow.clock()
        when, previous = self.described.get(key, (now, ()))
        if not 0 <= now - when <= 600:
            previous = ()
        services, text = self.describe(question, previous, topic)
        if not services or not text:
            return None
        self.described[key] = (now, services)
        return text

    def answer(self, event):
        if event.get("type") != "linktest_live" or event.get("recipient_key") != self.station:
            return None
        ts = event.get("received_at")
        if type(ts) not in (float, int) or not 0 <= self.shadow.clock() - ts < 25:
            return None
        via = event.get("via")
        key = None
        if via == "dm":
            key = event.get("public_key")
            if event.get("verified") is not True or not isinstance(key, str) or key not in self.users:
                return None
            sender = self.users[key]
            obs = correlate(event)
        elif via == "channel" and event.get("channel") == "#bot" and event.get("public_channel") is True:
            raw = event.get("observation")
            if (not isinstance(raw, dict) or raw.get("verified") is not True or raw.get("source") != "sx1262_rx"
                    or any(not event.get(k) or event[k] != raw.get(k) for k in ("reception_id", "request_id", "packet_id"))):
                return None
            sender = event.get("sender")
            obs = observation_fields(raw)
        else:
            return None
        if obs is None:
            return None
        if event.get("text") == "LLM REPATH":
            if (via != "dm" or event.get("channel") is not None or event.get("public_channel")
                    or event.get("shadow") or event.get("follow_ups") or "question" in event):
                return None
            return REPATH_REPLY
        pairing = _pairing(event)
        if pairing is not None:
            # The pilot checks follow_ups again after handing off a reply. A consent
            # exchange never starts a tour or contributes text to chat or diagnostics.
            event.pop("follow_ups", None)
            if (via != "dm" or event.get("channel") is not None or event.get("public_channel")
                    or event.get("shadow") or event["observation"].get("source") != "sx1262_rx"
                    or event["request_id"] != event["packet_id"]
                    or not re.fullmatch(r"[0-9a-f]{64}", event["request_id"])
                    or not re.fullmatch(r"[0-9a-f]{32}", event["reception_id"])):
                return None
            if pairing not in ("WYWO PAIR", "WYWO UNPAIR"):
                return PAIR_HELP
            if self.pair_command is None:
                return PAIR_UNAVAILABLE
            reply = self.pair_command(event)
            return reply if printable(reply, 150) else None
        ctx = self.shadow.context(ts, key)
        if key:
            # A grade is given only to a verified sender, in a DM, for their own signal.
            ctx["snr_reference"] = self.reference()
        verb = event.get("text")
        if verb == "LLM MULTI":
            ctx["multi"] = {"complete": event.get("multi_complete") is True, "window_seconds": 6,
                            "routes": event.get("routes", [])}
        text = verb
        opts = dict(via=via, sender=sender, public_key=key, channel=event.get("channel"),
                    public_channel=event.get("public_channel") is True, observation=obs, context=ctx,
                    live=True, limit_bytes=150)
        question = event.get("question") if key and verb == "LLM ASK" else None
        placed = None
        if isinstance(question, str):
            if self.chat is not None:
                # CHAT, CHAT ON and CHAT OFF arrive as plain words. They are answered here
                # whether chat is on or off, and never reach the table or the model.
                switched = self.chat.control(key, question)
                if switched is not None:
                    return switched
            opts["dm_question"] = question
            placed = prompt.topic(question)
            if placed and self.chat is not None and self.chat.on(key) and not prompt.pointed(question):
                # This person is chatting with the model. A word the table knows ("busy",
                # "antenna", "yesterday") is no request for a reading unless the message names
                # what it asks about. The table is left out for this message.
                placed = None
                opts["table"] = False

        def finalize(label):
            """Runs on the session thread, which owns the database the answers read."""
            found = {}
            guess = None
            if isinstance(label, prompt.Unsure):
                # The model leaned towards a topic without being sure: it is named, not answered.
                guess, label = tuple(label), None
            chosen = placed or (label if isinstance(question, str) and isinstance(label, str)
                                and label in prompt.TOPICS else None)
            if guess and not chosen and isinstance(question, str):
                found["guess"] = guess
            if chosen:
                found["topic"] = chosen
                # "What is WYWO?" is told what it is. "Any messages?" is told how many.
                about = chosen == "messages" and prompt.about_messages(question)
                provider = (self.answers.get("about_messages") if about else None) or self.answers.get(chosen)
                if provider:
                    found["answers"] = {chosen: provider(key, obs)}
            if key:
                # How long a reading may be follows how replies to this handset fared.
                found["delivery"] = self._delivery(key)
            result = self.worker.preview(text, commit=False, **opts, **found)
            if result.action != "preview":
                return None
            if key and verb == "LLM PING":
                with self.shadow.db:
                    self.shadow.store.record_ping({**event, "type": "dm", "text": "PING"}, ts, now=self.shadow.clock())
                # The path of an earlier DM can guide delivery, but says
                # nothing about this PING. Keep the reply to one cipher block.
                if event.get("short_ping") is True and obs.route == "unknown":
                    return "Pong."
            if (result.text == prompt.UNSURE and isinstance(question, str) and self.chat is not None
                    and self.chat.available()):
                # Chat could answer this. Say so where the plain pointer would go.
                from .chat import POINTER
                return POINTER
            return result.text

        def station_line():
            """The station's own line, where it answers the question better than the table would.

            The table answers "what can you do?" with the link-test help, "how do I clear my
            held replies?" with what held replies are, and "what does multi do?" with all four
            link-test commands. mesh_edge/features.py has the line for each. A measured answer,
            a count of held replies and the glossary are the table's and stay first.
            """
            if not isinstance(question, str) or prompt.small_talk(question):
                return None
            explained = prompt.explain(question)
            if explained == prompt.DM_HELP:
                where = "verb"
            elif explained:
                return None
            elif placed == "messages":
                where = "about" if prompt.about_messages(question) else "messages"
            elif placed in ("help", "station"):
                where = placed
            else:
                return None
            return self._described(key, question, where)

        def chatting():
            return isinstance(question, str) and self.chat is not None and self.chat.on(key)

        def kept(line):
            """A line that is the same for everyone joins the conversation of a person who is chatting.

            The model is shown it with their next plain message, so "what does that stand for?"
            is read against what they were just told (Chat.told). That holds for what the
            station offers and for what a word means. A measured answer, a count of held
            replies and anything read from the person's own records are theirs alone and are
            never shown to the model: those are returned as they are.
            """
            if line and chatting():
                self.chat.told(key, question, line)
            return line

        def decide():
            if isinstance(question, str) and self.usage is not None:
                # How many others used the station. Counts from code, ahead of the table, which
                # reads "how many users" as a question about the mesh, and ahead of chat: the
                # model is never shown or asked for them, and they never join a conversation.
                counted = self.usage(question)
                if counted:
                    return counted
            own = station_line()
            if own:
                return kept(own)
            if chatting():
                # This person turned chat on. A sign-off still gets no transmission, and a measured
                # or fixed answer still comes first. The model is asked for what is left.
                if prompt.small_talk(question):
                    return None
                fixed = finalize(None)
                if fixed is not None and not prompt.is_pointer(fixed):
                    # What a word means is one line for everyone, and it is kept only when it is
                    # what was sent. Any other answer here is a reading.
                    explained = prompt.explain(question)
                    return kept(fixed) if explained and fixed.startswith(explained) else fixed
                # What the station offers is told from its own lines. The model is not asked.
                return (kept(self._described(key, question))
                        or self.chat.answer(key, question, about_bot=prompt.steering(question)))

            # The table answers at once. A question about what the station offers that the table
            # cannot place is answered from the station's own lines. Only what is left may wait
            # for the model, and never a sign-off or a message about the bot itself.
            if (isinstance(question, str) and placed is None and not prompt.explain(question)
                    and not prompt.small_talk(question)):
                described = self._described(key, question)
                if described:
                    return described
                if self.model and not prompt.steering(question):
                    future = self.model.submit(question, self.headroom())

                    def finish_topic(label):
                        # Only compare the decision the session actually used, never
                        # a late result from a cancelled or expired model job.
                        reply = finalize(label)
                        if self.topic_shadow is not None:
                            try:
                                self.topic_shadow.observe(question, label, submitted=future is not None)
                            except Exception:
                                # An optional measurement must not suppress a reply.
                                self.topic_shadow.errors += 1
                        return reply

                    return (future, finish_topic) if future is not None else finish_topic(None)
            return finalize(None)

        return self._greeted(event, decide())

    def _greeted(self, event, value):
        """The first message of a handset that is owed its welcome. See mesh_edge/tour.py.

        One that would get no reply, or only a pointer to the commands, gets the tour's
        introduction in its place. Any other answer stands, and the tour follows it.
        """
        if not event.get("follow_ups") or event.get("via") != "dm" or self.welcome is None:
            return value
        introduction = self.welcome()
        if not introduction:
            return value

        def greet(text):
            return introduction if text is None or prompt.is_pointer(text) else text

        if not isinstance(value, tuple):
            return greet(value)
        future, finish = value

        def finalize(note):
            return greet(finish(note))

        if hasattr(finish, "patience"):
            finalize.patience = finish.patience
        return future, finalize

    def admitted(self, event, reply):
        """Charge local reply rules only when the governor attempted the handoff."""
        if _pairing(event) is not None or event.get("text") == "LLM REPATH":
            return
        via, verb = event["via"], event["text"]
        if via == "dm":
            identity = "dm:" + event["public_key"]
            sender = self.users[event["public_key"]]
        else:
            sender = event["sender"]
            identity = "channel:" + sender.casefold()
        router = self.worker.router
        # The persistent governor counts live replies across services. The
        # formatter only needs its command-specific cooldowns and hints.
        router.route("llm help" if verb == "LLM ALIVE" else verb, via, sender,
                     identity=identity, count_reply=False)
        if verb == "LLM ASK" and prompt.is_pointer(reply):
            router.fallback(identity)
        router.with_hint(identity, router.help, 150)
