# Link tests and local chat

## Interpret a link test

Open a DM with [G3-Console](README.md#add-g3-console) and try either test below. Both work without a WYWO inbox. Each test describes the message you just sent. The reply can take a different route home.

### Check your signal

Send `PING` or ask `Can you hear me?` A reply might start like this.

> Pong, direct. I hear you at SNR -3.5 dB.

**Direct** means G3-Console heard your radio itself. The signal-to-noise ratio (SNR) compares your signal with the noise at the receiver. Here the signal was 3.5 dB below the noise, yet the LoRa radio still decoded it.

If a repeater passed your message along, the reading belongs to the last repeater in the chain, and the reply says so.

> Pong via 2 repeaters (2a>b6). SNR -3.25 dB is b6's signal, not yours.

Before [comparing signal readings](RF_MEASUREMENT_SEMANTICS.md#read-a-signal-margin) from different spots, check that both say **direct**.

A DM sent over a route your radio saved arrives without its list of repeaters, so G3 can’t tell whose signal it measured.

> Pong. SNR +8.0 dB, yours or a repeater's: a saved path hides which.

`PATH` says how to see the route. Resetting the path makes your radio flood its next DM, so do it when you need the route or when replies have stopped, not before every `PING`.

**How long the reply is.** A long packet is lost on a weak hop more often than a short one. When your message came through a repeater or over a saved route, G3 looks at its replies to your radio in the last ten minutes.

| Replies to your radio in the last ten minutes | A `PING` gets |
| --- | --- |
| One was confirmed and none went unconfirmed | The full reply, with the repeaters’ names where G3 knows them and a note when one applies. |
| None yet | A reply of at most 75 bytes, like the two above. |
| One went unconfirmed | The shortest form, at most 43 bytes: “Pong via 2a>b6. Last hop SNR -3.25 dB.” or “Pong. SNR +8.0 dB, yours or a repeater's.” |

A reply counts as unconfirmed when its first transmission got no receipt in time, even if the flood after it got through, and when G3 restarted while it was on its way. A message G3 heard with no repeater between gets the full reply unless a reply went unconfirmed. Questions in plain words, such as “how do I sound”, follow the same rule.

`PATH` gives the repeaters it read in full, because they are what you asked for, and cuts them to 75 bytes only after an unconfirmed reply. When G3 couldn’t read the route, `PATH` stays within 75 bytes until a reply to your radio is confirmed, and within 43 after an unconfirmed one. Your last reply in ten minutes can run longer than the table says, because it carries the limit warning. After an unconfirmed reply the warning is left off unless the whole reply stays within 43 bytes, so that the reading still gets through. On the operator’s approved handset, a `PING` over a saved route gets “Pong.” alone when G3 holds a relay path to send it on.

At six or more hops, a `PING` by DM always gets the short reply. For example, you might see “Pong, 10 repeaters. Last hop SNR +3.25 dB.” Send `PATH` for the relay list.

### Follow your route

Send `PATH`. Here’s an example from a message that went through two repeaters.

> `you>2a>b6>me: 2 repeaters, each shown by the start of its ID`

Read it left to right. Your radio reached `2a`. That repeater passed the message to `b6`, which sent it on to G3-Console. Any signal reading for this packet describes the trip from `b6` to G3-Console. Two repeaters can share the same short ID.

**No route shown?** A saved route can leave the station without a list of [earlier hops](RF_MEASUREMENT_SEMANTICS.md#identify-the-hop-first). The DM still got through. You just can’t tell from that reply whether it went direct.

### More tests for the approved handset

If you’re wondering whether multiple repeaters can reach the station from your location, try `MULTI`. It waits six seconds for other copies of the same request. Seeing only one route means that’s all the station heard during that window.

| Send | What you learn |
| --- | --- |
| `HEALTH` | What the station can currently measure, such as noise or time spent transmitting. |
| `TRACE` | Whether a verified round-trip trace is available. A `PATH` reply alone only tells you about the trip in. |

### Repair a route

If replies stop after you move, open the G3-Console contact, choose **Reset Path**, and send one `PING` by DM. Anyone who can use the bot can try this. Leave the conversation open for up to 75 seconds. A newer DM can cancel a pending reply.

Look for an **incoming** reply that starts with “Pong”. The “Delivered” label on your outgoing message only confirms the trip to G3. A busy station may still be waiting for an acknowledgment of an earlier reply. Let one request finish before starting another.

A radio floods a DM only when it has no working route: on first contact, after **Reset Path**, or after its directed attempts went unanswered. G3 first waits for the copies of that DM and the route exchange that follows it to go quiet. That takes at least four seconds and at most ten. Then it picks the first of these that applies.

1. Your radio’s own `PATH` packet arrived and changed the route G3 holds: the reply follows that route, even one with no repeater, and so do the pages that follow it. If that route has six or more repeaters, the reply itself is flooded.
2. A directed reply to your radio went unconfirmed in the last minute, and no later one was confirmed: the reply is flooded.
3. The best copy of this DM that G3 heard came through six or more repeaters: the reply is flooded, because a directed packet is sent once and every repeater on its path has to pass it on.
4. G3 heard this DM through fewer repeaters: the reply goes back through the same repeaters in reverse order, and so do the tour or welcome pages that follow it. A route G3 saved before the DM arrived is not used, because your radio has just said that routes are in doubt.
5. G3 heard this DM with no repeater between at 8 dB SNR or better, and holds no route through repeaters: the reply goes straight to your radio.
6. Otherwise the reply is flooded.

When the flood limits below are used up, or the flood hasn’t gone out eight seconds after it became possible, G3 sends a directed reply after all if it has a route or a list of repeaters for one.

After a directed reply G3 waits at least 10 seconds for an acknowledgment, longer on long routes. If the receipt doesn’t come back in time, G3 sends the same encrypted reply once more by flood. A retry that your radio sends of the same message is the same request. It is answered once. A flooded retry restarts the wait, but only within 45 seconds of the first try, and it becomes the relay path G3 keeps for your next directed DM. If your radio is still retrying 30 seconds or more after its first try, G3 answers it again when the reply has gone out and no flood of it is still to come. A second flood, described below, counts as still to come only until three seconds after the wait for the first flood’s receipt has ended, or three seconds after G3 last tried to send it. The exception is a reply that G3 flooded first to a radio six or more repeaters away, described below. While G3 still waits for the receipt of that reply’s latest flood, and for three seconds after that wait has ended, it doesn’t answer a retry again, unless your radio has sent a different DM in the meantime. When G3 can’t confirm that a transmission went out, it doesn’t wait for the receipt. Once the receipt for that reply’s first flood has come back, even after a different DM, or G3 has confirmed that its second flood went out, G3 answers no later retry of that message, so your radio’s retries use up no more floods. If neither flood reached you, send a new message. G3 keeps track of a message for 90 seconds, and a retry later than that counts as a new message.

After a flooded reply G3 also waits at least 10 seconds for the acknowledgment, and longer the more repeaters it counts between your radio and itself: about 25 to 33 seconds for a long reply through six to eight repeaters, less for a short one, and 45 seconds at most. When G3 counts six or more repeaters, a reply that was flooded first, with no directed packet before it, is flooded once more with the same words if the receipt doesn’t come back in that time. With fewer repeaters such a reply goes out once. The operator can set a minimum spacing between G3’s replies to the approved handset. A second flood to that handset is sent only if the spacing has run out by then, and under the software’s default of 60 seconds it isn’t sent. A flood that followed a directed reply is not repeated, so a reply goes out twice at most. This doesn’t count the copies of a flood that no neighboring repeater was heard passing on: G3 then sends the same packet up to two more times, and repeaters that have it already ignore the copies. For a flood that is a reply’s second transmission, G3 cuts the wait for the acknowledgment off 70 seconds after your DM arrived, but never waits less than 10 seconds. A receipt that comes back after G3 stopped waiting still stops a flood that hasn’t gone out yet, and it lets a tour or welcome for the approved handset go on when that was still waiting for this reply, but the reply still counts as unconfirmed.

For a directed DM, G3 tries the saved route or a usable list of repeaters from your DM first, however many repeaters are on it, and the same single flood follows a missing receipt. If G3 knows your radio but has no usable route, it waits about six seconds for one to arrive and then goes straight to that one flood. This applies to every reply by DM, not only to `PING`. Your radio returns a `PATH` packet that teaches G3 a route for your next DM.

A flood asks multiple repeaters to carry the packet. G3 allows **six floods per radio and twelve in total every ten minutes**, shared by visitors and the operator. A reply that is flooded twice counts twice, so the six cover three replies to a radio six or more repeaters away when no receipt comes back. The later messages of a tour or welcome are never flooded. The usual reply limits, airtime checks and 75-second window still apply to every flood: one that can’t be started within 75 seconds of your DM isn’t sent. You may see two replies if your radio received the first one but its receipt got lost.

**Operator’s approved handset only** — You can also DM `REPATH`. Wait for the encrypted “Route check. Send PING.” and then send one `PING`. This explicit check has its own ten-minute limit. A lost acknowledgment still counts.

If G3 has your contact but the route is unknown or says zero hops, it can use the repeaters that carried your last relayed DM in reverse order. For 60 seconds those repeaters can carry both the delivery receipt on your next DM and the reply itself. The two packets can arrive independently. On the operator’s approved handset, a relayed `REPATH` gives G3 up to ten minutes.

Sending another directed DM won’t extend the temporary route. A new flood from your radio replaces it. Rebooting G3 clears it and reloads the saved route.

**Moved since the route was saved?** If G3 misses two acknowledgments on the same saved multi-hop route within ten minutes, it can try the repeaters from your next freshly relayed DM in reverse order. The route must differ from the saved one. This changes the route of one reply, costs no extra transmission and leaves the saved contact alone. A receipt that reaches G3 before that attempt can cancel the change.

After the reply arrives, send `HELP` once and look for a list of commands. This tests a normal directed reply over the route G3 has just learned.

## Compare signals with LinkIQ

Does your radio usually reach the station directly from home? On the approved handset, send `LINK` for a single reading or `LINK PATH` to see the route. To build a history as you use the radio, follow these steps.

1. Send `LINK ON`. Read what the station will keep and for how long. If you agree, reply `YES` within ten minutes and wait for confirmation.
2. Use your radio as usual. Later, send `LINK HIST`. Here’s a sample report.

   > 24h: 8 msgs from you (8 direct, 0 via repeaters). Typical direct SNR -6 dB (8 readings).

   All eight messages reached the station directly. LinkIQ needs at least three direct readings to report a typical value. Relayed messages still count toward the total.
3. Send `LINK ADVICE` for help interpreting a reading. With five direct SNR samples, the station can compare it with your usual range.

**To stop**, send `LINK OFF`. This deletes your LinkIQ history and any separately enabled detailed ping history. Your WYWO inbox stays in place. Read [what the station stores](PRIVACY.md#link-measurements-and-chat) or [how it compares readings](RF_MEASUREMENT_SEMANTICS.md#compare-observations-over-time).

## Plain questions

You don’t have to memorize the commands. Try one of these in a DM.

- `What is SNR?` asks for an explanation of the signal reading.
- `How busy is the mesh?` asks for a [local traffic report](DIAGNOSTICS.md#read-a-traffic-report).
- `What can you do?` asks which services are available to you.

With chat off, visitor questions use measured data and prepared explanations. For inbox contents, use `?` and `M` explicitly.

With chat off, no question reaches the local model, on the approved handset or any other radio. The model is in memory only while someone chats, and naming the topic of an unfamiliar question is no reason to load it. Such a question gets a pointer to what the station offers, at most once in ten minutes per radio. A further unfamiliar question in that time gets no reply. A separate TF-IDF classifier still makes its own topic choice in memory for diagnostics. Its results never change the reply.

## Chat with the on-board model

Guests can play a short game with the model running on the Radxa. **No operator approval or WYWO signup is needed.** DM `CHAT ON` to G3-Console and wait for confirmation. The model is loaded when someone asks for it, so the confirmation may ask you to give it about 15 seconds. Then send the first line below. Once the model offers two choices, send the second line.

```text
Let's play a text adventure. I'm in an abandoned moon base. Give me 2 choices.
I pick the second option. What happens next?
```

Model replies start with `AI:`. Each reply fits a single radio message and counts toward the [usual limits](LIVE_HELP.md#other-visitor-services). Send `CHAT` to check your session. Send `CHAT OFF` to stop chatting without changing your inbox.

Each radio has a separate conversation, even if two radios have the same name. The worker uses up to eight exchanges, fewer when messages are long. A guest session ends after ten idle minutes, when the worker disconnects or restarts, or when the operator pauses visitor service. Send `CHAT ON` again to start fresh. The approved handset keeps its chat preference across restarts.

The model stays in memory only while it's used. `CHAT ON` has it loaded, and 15 minutes after its last answer to anyone the station unloads it. A plain message never loads it. One that finds the model unloaded gets a line asking you to send `CHAT ON` again, and one that arrives while the model is still starting asks you to resend in about 15 seconds. If the AI is asleep and the board is short of memory, warm or busy, `CHAT ON` says so and changes nothing. While the AI is awake, `CHAT ON` keeps it for another 15 minutes. If the station finds only after such a `CHAT ON` that it has lost the model and has no room to load it again, your next plain message gets the line that asks for `CHAT ON`. `CHAT` tells you when the AI is asleep.

This applies to the approved handset too: its preference is kept, but only `CHAT ON` loads the model. Waking the AI therefore takes two replies before the first answer, the line that asks for `CHAT ON` and its confirmation, and both count toward that radio's reply limits. While that handset's chat is on and the model is unloaded, a question that doesn't name what it asks about gets the same line, where with chat off the station would answer it from its own table. Send `CHAT OFF` to have those answers back.

The station operator can read your questions. G3’s dashboard can archive incoming chat DMs for 30 days, and the model server keeps the prompts it has read in memory until the model is unloaded. [See what turning chat off does](PRIVACY.md#link-measurements-and-chat).

The reference integration calls a local model server on `127.0.0.1:8080` with model identifier `qwen3-0.6b`. Weights and a server are optional and installed separately. [Local AI on demand](DEPLOYMENT.md#local-ai-on-demand) describes the server that loads the model for `CHAT ON`. The model has no web search, forwarding permission or access to held messages. It can make mistakes. Use `PING` and `PATH` for measured answers even during chat.

## Offline checks

From the repository root, exercise the same routing and formatting rules with synthetic traffic.

```sh
python3 -m mesh_edge linktest-replay fixtures/linktest.jsonl --config deploy/linktest.json
python3 -m unittest tests.test_linktest_replay tests.test_chat tests.test_topic_shadow
```

The replay reports each decision, available facts, reply length and simulated transmission count. The [reference prompt](llm-linktest-brief.md) documents the optional report formatter.

## Operator scope

Use `python3 -m mesh_edge pilot status` from the active release to check the negotiated scope and arming state. The station must be commissioned for live link tests. A public `#bot` scope requires separate configuration. When enabled, users can address the bot there with `llm ping`, `llm path`, `llm multi`, `llm alive`, `llm about` or `llm help`. Both question and reply are public. Inbox contents and free-form chat stay in DMs.

See [installation](DEPLOYMENT.md) for station prerequisites and [privacy](PRIVACY.md) for the separate LinkIQ and detailed ping histories.
