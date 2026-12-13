# Link tests and local chat

## Interpret a link test

Open a DM with [G3-Console](README.md#add-g3-console) and try either test below. Both work without a WYWO inbox. Each test describes the message you just sent. The reply can take a different route home.

### Check your signal

Send `PING` or ask `Can you hear me?` A reply might start like this.

> Pong, direct. I hear you at SNR -3.5 dB.

**Direct** means G3-Console heard your radio itself. The signal-to-noise ratio (SNR) compares your signal with the noise at the receiver. Here the signal was 3.5 dB below the noise, yet the LoRa radio still decoded it.

If a repeater passed your message along, the reading belongs to the last repeater in the chain. Before [comparing signal readings](RF_MEASUREMENT_SEMANTICS.md#read-a-signal-margin) from different spots, check that both say **direct**.

At six or more hops, a `PING` by DM gets a short reply to save airtime. For example, you might see “Pong, 10 repeaters. Last hop SNR +3.25 dB.” Send `PATH` for the relay list.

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

Look for an **incoming** “Pong.” The “Delivered” label on your outgoing message only confirms the trip to G3. A busy station may still be waiting for an acknowledgment of an earlier reply. Let one request finish before starting another.

G3 tries the saved route or a usable list of repeaters from your DM first. It waits at least 20 seconds for an acknowledgment, longer on long routes. If the receipt doesn’t come back in time, G3 can send one short encrypted **“Pong.”** by flood. If G3 knows your radio but has no usable route, it can go straight to that one flood. Your radio can return a `PATH` packet that teaches G3 a route for your next DM.

A flood asks multiple repeaters to carry the packet. G3 shares **one automatic fallback every ten minutes** across visitors and the operator. The usual reply limits, airtime checks and 75-second window still apply. You may see two replies if your radio received the first one but its receipt got lost.

**Operator’s approved handset only** — You can also DM `REPATH`. Wait for the encrypted “Route check. Send PING.” and then send one `PING`. This explicit check has its own ten-minute limit. A lost acknowledgment still counts.

If G3 has your contact but the route is unknown or says zero hops, it can use the repeaters that carried your last relayed DM in reverse order. For 60 seconds those repeaters can carry both the delivery receipt on your next DM and the reply itself. The two packets can arrive independently. On the operator’s approved handset, a relayed `REPATH` gives G3 up to ten minutes.

Sending another directed DM won’t extend the temporary route. A new flood from your radio replaces it. Rebooting G3 clears it and reloads the saved route.

**Moved since the route was saved?** If G3 misses two acknowledgments on the same saved multi-hop route within ten minutes, it can try the repeaters from your next freshly relayed DM in reverse order. The route must differ from the saved one. This changes the route of one reply, costs no extra transmission and leaves the saved contact alone. A receipt that reaches G3 before that attempt can cancel the change.

After an incoming “Pong.”, send `HELP` once and look for a list of commands. This tests a normal directed reply. Only the short recovery Pong and the operator’s explicit route check can go by flood.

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

On the approved handset, even with chat off, a local model can help identify the topic of an unfamiliar question. MeshMate still writes the reply from its own rules. A separate TF-IDF classifier compares topic choices in memory for diagnostics. Its results never change the reply.

## Chat with the on-board model

Guests can play a short game with the model running on the Radxa. **No operator approval or WYWO signup is needed.** DM `CHAT ON` to G3-Console and wait for confirmation. Then send the first line below. Once the model offers two choices, send the second line.

```text
Let's play a text adventure. I'm in an abandoned moon base. Give me 2 choices.
I pick the second option. What happens next?
```

Model replies start with `AI:`. Each reply fits a single radio message and counts toward the [usual limits](LIVE_HELP.md#other-visitor-services). Send `CHAT` to check your session. Send `CHAT OFF` to stop chatting without changing your inbox.

Each radio has a separate conversation, even if two radios have the same name. The worker uses up to eight exchanges, fewer when messages are long. A guest session ends after ten idle minutes, when the worker disconnects or restarts, or when the operator pauses visitor service. Send `CHAT ON` again to start fresh. The approved handset keeps its chat preference across restarts.

The station operator can read your questions. G3’s dashboard can archive incoming chat DMs for 30 days, and the model server can cache prompts separately. [See what turning chat off does](PRIVACY.md#link-measurements-and-chat).

The reference integration calls a local model server on `127.0.0.1:8080` with model identifier `qwen3-0.6b`. Weights and a server are optional and installed separately. The model has no web search, forwarding permission or access to held messages. It can make mistakes. Use `PING` and `PATH` for measured answers even during chat.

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
