# What a local model can honestly add on this station

The bot cannot answer either question as the operator defined it. Question 1, distinct senders of an accepted DM to G3-Console, is not stored. The approved handset can be told a different pair of figures: how many other radios were queued for a reply in 24 hours, and how many visitor DM messages were counted today and over seven UTC dates. Question 2 is available only as a 24-hour count of companion radios whose own flood adverts this repeater decoded with no relay. It is not a count of every radio heard at zero hops, and it is not available for 7 days or since boot. Both lines are fixed text from code. The model is not shown the numbers and is not asked to invent them.

A person can ask both in one DM. On the approved handset the matcher returns both parts, and the reply is two sentences with no SNR in either. On any other radio the same words never reach that matcher. "Directly" is sorted as this sender's route, and the reply can attach last-hop SNR. That is the mix to keep out.

## Question 1, G3-Console DM users

### Definition

Count distinct senders of a DM that this companion decrypted and accepted, addressed to G3-Console. Include a `PING` or `Hi` from a radio that never signed up for WYWO. Exclude public channel posts, forwarded ciphertext between two other radios, adverts, and packets the repeater only repeated.

"Accessed" should mean any such accepted DM, not a DM that got a reply, not a completed signup, and not a chat session. A reply depends on budgets, the kill switch, and whether the text was small talk. A signup is a later `YES`. A chat session starts only after `CHAT ON`. All three drop people who still reached the bot. The other definitions would publish a smaller set and would answer a different question.

The unit is a keyed hash of the full public key, the same HMAC-SHA256 `VisitorDesk._ref` already uses, or the full 64-hex public key on the approved path. A display name is the wrong unit. Channel names are unverified, `WYWO._address` refuses an alias that matches more than one key, signup refuses a case-insensitive clash, and the same key can change its alias. A one-byte sender prefix is not an identity either.

"Companion" here is G3-Console, the contact that decrypts the DM. It is not G3-Rover, and it is not the node-type byte used in question 2.

### Existing stores

The worker cannot answer the definition above from data it already stores.

What the approved handset is told today comes from `usage.dm_counts` and `usage.reply`:

- `visitor_known(ref, seen)` is the only per-person row. `ref` is the keyed hash. `seen` is the last time a reply was queued, kept 24 hours. `usage` counts rows with `seen` inside 24 hours, and only while the visitor stage is `named` or `open`. The sentence is "N radio(s) answered in 24h". In `count`, `shadow`, or `off` that people-count is omitted or the whole DM line says visitor counting is off.
- `visitor_counts(day, name, n)` with `name='seen'` is a daily sum of messages, not of people. The plugin increments `seen` once per new packet digest and, in the `count` stage, returns without a key or any text. `usage` sums that column for today (UTC) and for the last seven UTC dates (today plus the six before it). Daily rows are kept 14 days. `LEAVE` does not remove them, because they never named anyone.

`Ledger.see` runs only after the visitor budgets, the duplicate check, and the new-person caps have allowed a reply. A refused, stale, paused, or unanswered DM never gets a row. Shadow writes `see` on an in-memory ledger (`sqlite3.connect(":memory:")`), not on the database `usage` reads. The approved handset and this companion's own key are excluded before a visitor event is built (`sender` equal to the station key or the approved peer). The paired second radio is still a visitor, so it can appear in `visitor_known`. The approved handset's own DMs never do.

Lookalikes, and what each one actually counts:

| Store | What it counts | Why it is not question 1 |
| --- | --- | --- |
| `visitor_known` | Keyed hashes queued for a reply in 24 hours, stages `named` and `open` | Misses unanswered `PING` and `Hi`, refusals, the `count` stage, shadow, `LEAVE`, and the approved handset |
| `visitor_replies` | Transmissions handed to the radio, 24 hours, hash detached on `LEAVE` | Rows are replies, and one person has many |
| `visitor_welcomes` | Hashes given the welcome, 30 days | Only people who were handed the welcome |
| `visitor_marks` | Anonymous "new" and "welcome" times, 24 hours | No hash |
| `visitor_counts` | Daily tallies for 14 days, including `seen` | Messages, not people |
| `visitor_owner_rows` | Reply tokens for the paired radio | No key |
| `registrations` / `community_wywo` | Full public key after WYWO `YES` | A `PING` that never signs up is absent. No inactivity expiry |
| `wywo_pairs` | The one approved key and the one paired second radio | Not a DM census |
| `held_messages` | Channel posts saved for one recipient | `sender` is an unverified display name on a public post |
| `pending_consent` | An open 10-minute question for the approved key | Not access |
| `chat_optin` | Approved keys that sent `CHAT ON` | Not guests, not a `PING` |
| `GuestChat` turns | In-memory sessions, at most 64, dropped after 10 idle minutes | Not history |
| `live_help_seen`, `delivery_transactions` | Approved requests and replies, about 24 hours | Not visitors. `LEAVE` blanks the key |
| `reply_budget_credits` and the other governor token tables | Debits, ACK tags, consent links | Not senders |
| `Commands.seen` | Recent approved request ids, memory, cap 1024 | Dedup |
| GUI message archive | Readable DMs and channel text, 30 days on this station | A transcript archive, not a distinct-sender set MeshMate is allowed to query for a public count |
| openHop contact table | Cached contacts, names, routes, up to about 1,000 contacts | Not "sent this companion a DM" |
| Repeater packet archive | Raw packets for about 31 days | Encrypted DMs stay ciphertext. A packet the repeater forwarded is not a decrypted DM |
| Advert catalog | Advertised keys and `last_seen` | An advert is not a DM |
| LinkIQ `link_consent` / `link_metric_buckets` / `link_seen` | One consenting key's own hourly bins | Not every DM sender |
| MeshDiag topology | Relay hashes inside other packets, 24 hours | Not senders |
| WYWO watches and held posts | What one registrant saved | Not access |

`people_24h` in `VisitorDesk.status` is the same `visitor_known` count. It is an operator status field, not a wider census.

### Gaps

24 hours. There is no row for "this key's DM was accepted." `visitor_known.seen` moves forward on every later queued reply, so it is not a first-seen time. `LEAVE` deletes the hash. The approved handset is absent. A `PING` with no usable SX1262 observation is not queued and is not stored. A sender refused for a limit is not stored.

7 days. No identity-bearing DM row lasts 7 days except `visitor_welcomes`, which is only people who were handed the welcome. Summing `visitor_counts.seen` counts messages. Yesterday's hashes are already gone, so the days cannot be unioned.

Since boot. Nothing records a boot generation. Memory (`jobs`, `left`, `Commands.seen`, the shadow ledger, pending prompts) dies on restart. Disk rows that survive are rolling windows from the previous process. After restart, in-flight visitor replies are marked `UNKNOWN_DELIVERY`.

### Proposed record

The smallest record is one row of the same shape as `visitor_known`: the existing keyed hash from `VisitorDesk._ref`, plus a first-seen time that does not move on later DMs. Write it when a verified DM is admitted for this companion (decrypted, plain text type, recipient is this companion, sender is not a channel poster), for visitors and for the approved handset, and write it before the reply budget can refuse the message. Do not store the display name, the DM text, or the route.

Keep it 7 days if the week must be answerable. A since-boot figure needs a boot generation on the row, or it will mix the previous process into this one. `LEAVE` should delete the hash, as `Ledger.forget` already deletes `visitor_known`. The count is then "distinct senders who have not since sent `LEAVE`," and the reply has to say that. Keeping the hash after `LEAVE` would contradict `VISITOR_LEFT`. `CLEAR` only deletes held posts and must not delete the access row.

A quiet mesh makes one row one radio. `PRIVACY.md` already says a quiet period with one active radio makes an aggregate personal. Do not speak an integer below 3. Say "fewer than 3" for 0, 1, and 2. One radio is one person. Two radios can be one person plus the single paired second radio. Three is the smallest count that is neither. The same floor applies to the 24-hour "radios answered" line if that line stays on the air: the code today will say "1 radio answered in 24h", and the GUI can keep that DM for 30 days.

### Who may ask

Only the verified approved handset. `LiveLinkTest.answer` returns before `usage` unless the DM key is in `config.users`. A signed-up inbox stays on the visitor path and must not get the count. A stranger who only sent `PING` must not get it either.

A visitor who asks "how many users…" does not get a refusal today. The topic table's `mesh` row matches "how many users", and that topic is in the visitor set, so the reply is the traffic line (packets per minute and station transmit share). That line is not a user count. A later change should answer the visitor with a fixed refusal, still with no model.

### Sample DM and fixed reply

No model. No FACTS block. The number is either computed in code or the station says it does not have it.

What the approved handset gets today, for `how many users have accessed g3-console by dm`, when the stage is `open` and two hashes were queued in 24 hours:

`G3-Console DMs from others: 2 radios answered in 24h; 4 DMs today UTC, 14 in 7 days.`

That sentence is about replies and about message totals. It is the wrong sentence for distinct accepted DMs. Until the record above exists, the honest fixed reply to the operator's question is:

`Distinct DM senders: not counted.`

That is 33 bytes, inside the 150-byte usage cap and inside the 120-byte command cap. If the narrower answered-count is still offered, it has to keep the word "answered" and it must not be relabeled as users who accessed the bot. With the floor:

`Answered in 24h: fewer than 3.`

A pure count must not be passed to the model. `chat.py` already keeps measured counts out of the chat prompt. `usage` returns ahead of the topic table and ahead of chat, and the test records that the model is not called.

## Question 2, companions heard directly by the repeater

### Definition

Count distinct companion radios whose own transmission this SX1262 decoded: zero hops, the signal is that radio's signal. A packet that arrived through another repeater accessed the mesh, not this repeater. A node that appears only as a relay id inside someone else's path is not a direct companion.

In this repo a companion radio is node type 1, the low nibble of the advert flags byte: a chat radio. Repeaters, rooms, and sensors are excluded. That is not the word "companion" in the plugin, which means this station's own bot (G3-Console, `pilot_companion_key`). Map the operator's word as follows:

| Operator word | What the code means | In this count? |
| --- | --- | --- |
| Companion contact | G3-Console, the bot that decrypts DMs | No. This is the station, not a radio it heard |
| Repeater | G3-Rover, or another repeater in a path | No. Node type 1 excludes them |
| Visitor handset | A key that is not the approved peer, on the visitor path | Only if that radio's own zero-hop flood advert was decoded |
| Approved handset | The one key in `config.users` | Same rule. Being approved is not being heard |
| Paired second radio | The one key linked by `WYWO PAIR` | Same rule. Pairing is not a reception |

The unit is the 32-byte advert public key, stored as 64 hex characters. A display name is wrong for the same reason as in question 1. A 1-, 2-, or 3-byte path hash is wrong because hashes collide and a hash in a path is a relay prefix, not proof this radio was decoded.

### The last-hop trap

A reading is the inbound transmission at this receiver. It is not the whole route.

- A verified flood with zero traversed hops: this station heard the originating radio. RSSI and SNR describe that transmission.
- A verified flood with one or more hops: this station measured the last relay. The originator's signal is unknown. The reply already says so: "SNR … is b6's signal, not yours."
- A directed packet, including a DM that used a saved path: the hop list is gone. An empty path at the destination is compatible with direct or relayed delivery. The SNR on that packet must not be called the sender's own signal.

`recv_direct_count` is not this count. Diagnostics maps it to `directed_rx_per_min`, a station-wide rate of directed-route receptions. It is not zero-hop radios and not distinct companions.

`observed_hop_count == 0` is not enough. The stats and archive paths set it from the length of a flood path. `direct_verified` is narrower: a plain flood advert (`route=1`, `type=4`, not forwarded, no recorded path) whose header is `0x11` and whose path byte has zero hashes. `direct_companion_key` is narrower again: that same zero-hop advert, RSSI below 0, and node type 1, returning the key. The direct-SNR histogram does not check node type, so it is not a companion census either.

Do not put SNR, RSSI, a path hash, or `recv_direct_count` in the reply to question 2. Do not answer "how many radios can you hear directly?" with the sender's `PING` line.

### Existing stores

Today, after the archive scan has caught up, `DirectCompanions.seen` holds those 64-hex keys in the helper process, each for 24 hours after its last qualifying advert (`WINDOW = 86400`). Only `len(keys)` leaves the process, as `direct_companions`, source `openhop_archive`. The scan reads `packets` where `type=4`, `route=1`, and `rssi<0`, in slices of 5,000 row ids. It returns `None` until it has covered the window, if it is reset, or if the set would pass `MAX_KEYS` (4096), in which case it clears the set rather than publish a partial count. If the `adverts` table exists, the key must also be present with `is_repeater=0`.

`Service.usage_reply` copies that integer into the DM only when MeshDiag is on, the latest sample is at most 900 seconds old, and the value is a non-negative int. Otherwise the line is "Companions heard direct: not measured yet." The approved-handset sentence when the value is present is "Companions heard direct by the repeater: N in 24h." `diag_buckets` stores that integer (60-second buckets for 1 day, 15-minute buckets for 7 days, hourly buckets for 30 days). Those longer buckets are snapshots of a trailing 24-hour gauge. They are not a distinct union, because the keys were never written down.

Lookalikes:

| Store | What it counts | Why it is not question 2 |
| --- | --- | --- |
| `recv_direct_count` / `directed_rx_per_min` | Directed-route packets per minute | Packets, not radios, and not zero-hop |
| `direct_snr_db` / `direct_rssi_dbm` | Station-wide samples of `direct_verified` adverts | Readings, not identities, and node type is not checked |
| `observed_hop_count` histogram | Flood-path lengths in a sample | Hop 0 is a sample. The sender key is not on that packet dict |
| `observed_repeaters` | Distinct repeater pubkeys in `adverts` with `last_seen` in 24 hours | Relayed adverts count. Repeaters are excluded from `direct_companion_key` on purpose |
| `adverts` | Contact records, including non-repeaters and stale keys | `last_seen` is not zero-hop proof |
| `diag_topology` / `diag_paths` | Relay hashes inside other flood packets, 24 hours | The station decoded the last hop. Earlier hashes are route bytes |
| `linktest_repeaters` | Infrastructure catalog, 24 hours, optional lat/lon | Not companions. Coordinates must not be copied into a DM |
| `linktest_pings` / `link_metric_buckets` | Opted-in `PING` history for at most 10 keys, or hourly bins for one consenting key | Their own route class, including relayed |
| `packets` | The repeater archive | Every reception. The worker does not keep a distinct-radio index of it |
| GUI reception logs | 14 days of reception metadata | Not a zero-hop companion set |
| `config.users` | Who may use the approved command set | Not who was heard |

### Gaps

24 hours. The gauge answers "distinct node-type-1 public keys whose plain flood adverts were heard at zero hops in the last 24 hours," once the scan has finished and the sample is fresh. It does not answer "every radio this SX1262 decoded at hop 0." A companion that only sends DMs, or whose adverts only arrive through another repeater, is left out. A directed DM with an empty path is not hop 0.

7 days. No distinct-key set is kept that long. Averaging or summing `direct_companions` buckets recounts the same trailing day.

Since boot. `seen` is cleared when the helper restarts. `uptime_seconds` is read and is not the window. There is no boot timestamp on the key set.

The code will say the integer 1. There is no small-number floor.

### Proposed record

Do not add a new one for the 24-hour figure. `DirectCompanions.seen` is already the right pair: full public key and last qualifying timestamp, memory only. `PRIVACY.md` says those keys are never written to disk and only the number reaches MeshMate.

A 7-day distinct count would require holding the same keys for 7 days. Writing them to SQLite would break that rule and, on a quiet mesh, would store the one active radio's key beside a count of 1. Keep the set in the helper process, or keep answering "not counted" for 7 days. A since-boot count can live in that same dict only until the helper exits. It is not the board's boot if the helper restarted. Say which clock the reply used.

Apply the same floor: do not speak an integer below 3. "Companions heard direct, 24h: fewer than 3." The in-memory keys stay in the helper. They do not go in the DM, the diagnostic snapshot, or a log.

`LEAVE` and `CLEAR` do not touch this set today, and they should not. The set is not "data about the person who DMed." It is a radio heard on the air. Deleting it on `LEAVE` would make the count depend on who asked to be forgotten, which is a different event from a reception. A public sentence still uses the floor, because one heard radio is still one person.

### Who may ask

Only the verified approved handset. That is already the rule in `PRIVACY.md` and in `LiveLinkTest`. Visitors and signed-up inboxes must not be told the number. LinkIQ, MeshDiag series, repeater names, and coordinates stay off the visitor DM path.

A visitor who asks "how many companions reached the repeater directly?" is sorted as `route` because the word "directly" matches the route rule before any census rule. The visitor topics include `route`, so the reply is a reading of that visitor's own message and can contain last-hop SNR. The approved path does not do this: `usage.asks` runs first and returns the count with no signal fields.

### Sample DM and fixed reply

No model. No FACTS block. A count the code does not have must be the fixed "not measured" or "not counted" line, not a guess.

Approved handset, `how many companions have accessed the repeater directly?`, fresh sample, value 5:

`Companions heard direct by the repeater: 5 in 24h.`

That is the true 24-hour advert count, not "every radio at zero hops," and not a 7-day or since-boot count. When the sample is older than 15 minutes, MeshDiag is off, or the scan has not finished:

`Companions heard direct: not measured yet.`

With the floor, a fresh value of 0, 1, or 2 becomes:

`Companions heard direct, 24h: fewer than 3.`

### Both questions in one DM

`usage.asks` returns both `dm` and `direct` for "how many people DMed you and how many companions hit the repeater directly?" The joined reply is the DM sentence, a space, then the companion sentence. Neither sentence contains SNR or a path. The unit test pins this form:

`G3-Console DMs from others: 2 radios answered in 24h; 4 DMs today UTC, 14 in 7 days. Companions heard direct by the repeater: 5 in 24h.`

`usage.reply` keeps only the first sentence when the join exceeds 150 bytes. A long companion name or a huge integer can drop the direct count and leave a DM-only reply that looks complete. A later line should be one short sentence that always names both populations, or it should refuse, rather than omit one.

The visitor wording "how many people DM'd you, and how many radios can you hear directly?" contains "directly", so the visitor sorter treats it as this sender's route. The approved matcher treats "directly" as the zero-hop companion count and does not attach a signal. Those two paths must stay apart. A reply that answers the count must not include `observation.snr_db`, `rssi_dbm`, or the words "not yours."

## Ranked other mesh features

### 1. Did you hear my radio, or the last repeater?

Plain question: "can you hear me?" or "what route did this message take?"

Trigger: `PING`, `PATH`, or those sentences. Visitor-safe. `features` fact `ping` tells them to send `PING`. The measured line is built from this packet only.

Code: `linktest_facts` for "Pong, direct" versus "SNR is the last repeater's signal, not yours"; `linkiq.assess` for the same split on `LINK`; `RF_MEASUREMENT_SEMANTICS.md` for why an empty directed path is not hop 0.

Privacy and airtime: one DM, about this radio only. A relayed or saved-path `PING` is shortened to 75 or 43 bytes after a weak reply history. No other person's route.

Retention: none for the one-packet reply. Link history is a separate opt-in and stays approved-only.

Fixed line: yes. This already exists. It is not question 2.

### 2. Is this repeater busy, and how much is it transmitting?

Plain question: "how busy is the mesh?"

Trigger: `MESH`, or the `mesh` fact. Visitor-safe, no signup.

Code: `mesh_report`. Packets heard per minute (`rx_packets_per_min`, else archive RX) and this station's transmit share, over the last 10 minutes when at least three minutes were measured, otherwise the last minute. The status word comes from this station's own baseline. Forwarded traffic is included in the transmit share. A gap is missing data.

Privacy and airtime: one reply, held to 120 bytes. No identities, no SNR, no coordinates. A quiet mesh can still make "1 packet" suggestive. The line does not name anyone. Keep it that way.

Retention: none beyond the diagnostic buckets that already exist.

Fixed line: yes. This already exists. Do not add a neighbor list to it.

### 3. How long until this radio may get another reply?

Plain question: "why did you go quiet?" or "when can I send again?"

Trigger: the last directed reply that still fits, via `visitor_limit_notice`. Example already in the help: `Reply limit reached. Wait 7m.` (29 bytes). Shorter forms exist down to `Limit. Wait 7m.`

Code: visitor caps in `LIVE_HELP.md` (G3-Console: 12 replies per radio and 20 shared in 10 minutes; 40 and 120 in 24 hours) and `visitor_wait_seconds`. The longer of the per-radio and shared waits is shown. `WAIT_SECONDS` is 75. Past a limit, or with no route or no airtime, the station stays silent. It does not send a second packet to explain the silence.

Privacy and airtime: the warning rides on a reply this radio was already going to get. Silence is the over-limit behavior. Another explanation packet would spend the airtime the limit exists to save.

Retention: the reply ledger already kept for the budget. Nothing new.

Fixed line: yes. This already exists. Do not add a follow-up DM for a dropped reply.

### 4. How many mentions are held for me?

Plain question: "anything held for me?"

Trigger: the approved handset's message question calls `Commands.held_summary`. A visitor is told to send `?` or `REG`. `M` reads the next page.

Code: `held_summary` uses that key only. "Messages: N held for you." Empty is "none held for you right now." (38 bytes). No other inbox, watch, name, or key.

Privacy and airtime: one short DM to the asking radio. Community visitors do not get `WYWO ALL`.

Retention: the inbox already expires (72 hours on this station, 20 posts). Nothing new.

Fixed line: yes. This already exists.

### 5. Which kind of radio am I to this station?

Plain question: "am I signed up?" or "what can I use?"

Trigger: a fixed line chosen from facts the code already branches on. Not a new command grammar beyond the help that already differs by role.

Code: approved key in `config.users`; paired second radio on the visitor path with the operator's caps; community visitor after `YES`; everyone else is a visitor or, in the `count` stage, only a message tally. `visitor_help`, `visitor_approval`, and `LIVE_HELP.md` already describe different command sets. `HELP` is the current way to see them.

Privacy and airtime: one reply about the asking radio only. Do not confirm whether anyone else is paired or approved.

Retention: none.

Fixed line: yes. The pieces exist. A single sentence that names only the asker's role would be a wording change, not a schema change, not a new event, and not a longer reply. It stays a proposal until that sentence is written in code.

### 6. How many repeaters has this station seen advertised?

Plain question: "what repeaters are up?" The current matcher does not answer this. `usage.asks` returns nothing for "how many repeaters are up", and a bare "repeater" is sorted as this sender's route.

Code that already has a number: `observed_repeaters`, distinct repeater public keys in the openHop `adverts` table with `last_seen` in 24 hours. The diagnostic text says advertisements can arrive through other repeaters. This is not "repeaters heard at zero hops." There is no such distinct count. Path labels require a unique prefix, an approved roster entry, and a repeater seen in 24 hours. Ambiguous prefixes are not named. Coordinates exist on `linktest_repeaters` and must not be put in a DM.

Privacy and airtime: if it is ever sent, one fixed line to the approved handset only, with the same floor of 3, and no names and no positions. A visitor `PATH` already shows short hashes of the path on that packet, with the collision warning, and that is enough for a handset user.

Retention: the gauge already exists. Naming hops for a visitor would be a new disclosure. Do not add it.

Fixed line: enough, if the sentence says "advertised in 24h" and not "heard directly." That sentence is a proposal. It is not a DM the station sends now.

### 7. Did my replies get acknowledgements?

Plain question: "are you getting my acks?" or "why is the pong so short?"

Trigger: `PING` already changes length from the last ten minutes of replies to this radio. `LINK` / `LINK ADVICE` on the approved handset can say the return path is the weak direction. `linktest_facts._acks` can mark `NOACK` from the last four outcomes. Visitors do not get `LINK`.

Code: `delivery()` over this radio's reply rows; LinkIQ ack bins only after `LINK ON` for that key.

Privacy and airtime: own radio only. The short `Pong.` is the visitor-visible form and costs no extra packet. Another person's ack rate stays off the DM.

Retention: reply rows already expire in 24 hours. Link history expires with consent (`link_hours`, default 24). Nothing new.

Fixed line: yes. This already exists. The offline note writer in `meshdiag_prompt.py` is not required for it.

### 8. A visitor census question must not become traffic or a signal report

Plain question: the two questions in this report, asked by someone who is not the approved handset.

Trigger today: topic `mesh` for "how many users", topic `route` for "directly". Both are visitor topics. The first becomes `mesh_report`. The second becomes this packet's route and can include last-hop SNR.

Code: `meshdiag_prompt.topic` and `VisitorDesk._compose`. `usage.asks` is not on that path.

Privacy and airtime: the safe reply is one fixed refusal inside 120 bytes, for example `I don't publish a count of other people.` (41 bytes). No model, no new store, no extra lookup.

Retention: none.

Fixed line: yes. Sending that refusal is a proposal. The station does not do it now. Until it does, those visitor questions are answered with a different fact.

Questions already refused in code, which this list should not reopen: the bot's own nature (`SELF`), the clock (`station_clock`), weather, news, scores, and prices (`NO_LIVE`), and a chat line that claims a reading of the asker's signal (`NO_READINGS`, replaced before it is kept). Who owns the station is not placed. Small talk sends nothing. None of those should be handed to the census or to the route line.

## What not to build

Do not add tools, a database handle, or a radio handle to the model. The server is `qwen3-0.6b` at `127.0.0.1:8080`. A chat reply is at most 150 bytes, of which the model may fill 44 tokens, and only after `CHAT ON`, which is also what has the model loaded. Chat runs only with about 576 MiB free, CPU under 60 C, and load inside the two cores already reserved. `CHAT ON` loads the model only with about 896 MiB free, and every other request tells the server to load nothing. `ResourceGuard` wants 448 MiB on the first allow and 384 after that, plus calm traffic. Where chat is offered, the ranking also waits for what a chat answer needs: the model loaded and 576 MiB free. A bigger model, a longer context, a second always-on model, or tool calls into SQLite do not fit that budget. The 2 GB board is the reason the link-test notes already warn that a large prompt cache does not fit.

Do not keep chat transcripts on disk. Guest turns and the approved conversation stay in memory. Eight exchanges, ten idle minutes, `CHAT OFF`, `LEAVE`, disconnect, and restart drop them. `chat_optin` stores only the approved key and the time chat was turned on.

Do not show the model another person's traffic, inbox, key, route, or these counts. Two radios do not share a session. A measured reading and a held-reply count are already withheld from the chat prompt. If a FACTS block is ever built for a note, a missing number is the literal `none`, and the instruction is to copy numbers and otherwise reply `NA`. The count replies in this report should not go through that path at all.

Do not publish either count with no floor. The code will currently say 1. A quiet mesh makes that one person. Floor of 3, approved handset only.

Do not merge the two populations into one "user count." Do not use `recv_direct_count`, `visitor_counts.seen`, `visitor_known`, WYWO registrations, the GUI archive, the contact table, the packet archive, the advert catalog, LinkIQ, or MeshDiag topology as a stand-in. Do not put coordinates, repeater names from the catalog, or another radio's inbox into a DM.

Do not let the visitor topic table answer a census with `MESH` or with last-hop SNR. Do not let `usage.reply` drop one of the two sentences when the join exceeds 150 bytes.

Do not write the direct-companion keys to disk to stretch the count past 24 hours or across a restart. Do not run the model when `room` or `ResourceGuard` would refuse. Do not transmit a second packet only to explain a reply the budget already dropped.

## Evidence index

Every claim in the sections above is tied to a symbol below. Line numbers are the lines read for this report.

| Claim | Path | Symbol | Lines |
| --- | --- | --- | --- |
| Two counts, code only, model never sees them, one reply ≤ 150 bytes | `mesh_edge/usage.py` | module docstring | 1–12 |
| Matcher: "how many" plus a who-word, then DM vs direct; "direct message" is a DM | `mesh_edge/usage.py` | `asks`, `_DIRECT`, `_DM`, `_PLAIN` | 19–54 |
| People from `visitor_known` only in `named`/`open`; message sums from `visitor_counts` `seen`; seven UTC dates are today and six back | `mesh_edge/usage.py` | `dm_counts` | 57–77 |
| Reply sentences, including "1 radio", "not measured yet", and "visitor counting is off"; over 150 bytes keeps the first line only | `mesh_edge/usage.py` | `reply` | 80–100 |
| Direct integer used only if MeshDiag is on, sample age ≤ 900 s, and the value is a non-negative int | `mesh_edge/service.py` | `usage_reply` | 239–258 |
| Usage runs only for a verified DM whose key is in `config.users`, and before the topic table and chat | `mesh_edge/linktest_live.py` | `answer`, `decide` | 100–104, 247–254 |
| The two operator sentences map to `dm` and `direct`; the combined people/companions sentence maps to both; "how many repeaters are up" maps to nothing | `tests/test_usage.py` | `QuestionTests` | 106–126 |
| Exact joined reply, and the single-radio DM reply | `tests/test_usage.py` | `test_replies_fit_one_message` | 155–164 |
| Another radio and a channel `LLM ALIVE` do not get the count; the model is not called | `tests/test_usage.py` | `LiveTests` | 175–214 |
| Stale, non-integer, or MeshDiag-off samples become "not measured yet" | `tests/test_usage.py` | `PlatformTests` | 232–243 |
| Visitor stages; `count` keeps a daily number and no sender | `mesh_edge/visitors.py` | module docstring | 6–11 |
| `visitor_known` means "answered in 24 hours"; tables hold a keyed hash and no text; `LEAVE` deletes known and welcome and detaches the hash | `mesh_edge/visitors.py` | module docstring | 36–54 |
| Table shapes | `mesh_edge/visitors.py` | `SCHEMA` | 121–135 |
| `LEAVE` deletes `visitor_known` and nulls `visitor_replies.ref`; prune windows 24 h and 30 days | `mesh_edge/visitors.py` | `Ledger.forget`, `Ledger.prune` | 382–393 |
| Disk ledger vs shadow `:memory:` ledger | `mesh_edge/visitors.py` | `VisitorDesk.__init__` | 425–428 |
| Keyed hash: HMAC-SHA256 with `visitor_ref_key` | `mesh_edge/visitors.py` | `_ref` | 442–444 |
| `seen` tallies are daily message numbers | `mesh_edge/visitors.py` | `flush`, `count` | 543–561 |
| Shadow uses the memory ledger; `see` runs only after caps allow a reply | `mesh_edge/visitors.py` | `_offer` | 651, 697–737 |
| `LEAVE` deletes the person's rows even when the DM is not answered; ten-minute memory remains | `mesh_edge/visitors.py` | `_forget` | 641–644, 770–797 |
| `Hi` is a greeting when it is not small talk; `how many users` can be placed as `mesh` and answered with `mesh_summary` | `mesh_edge/visitors.py` | `_compose` | 909–931 |
| Count-stage event has no key; `seen` increments, then `count` returns | `deploy/openhop/visitor_events.py` | module docstring, `on_dm` | 7, 15–16, 222–242 |
| Worker accepts visitor counts as numbers only, and a visitor DM only when verified, addressed here, and not the approved peer | `mesh_edge/live_openhop.py` | `_visitor_count`, `_visitor_event` | 389–416 |
| A relayed DM measures the last transmitter; a `PING` needs no signup | `PRIVACY.md` | "What if I only send PING?" | 11–16 |
| Signup stores the full public key and display name and does not expire for inactivity | `PRIVACY.md` | "Signing up" | 34–35 |
| `CLEAR` keeps the registration; `LEAVE` deletes registration, inbox, chat, reply links | `PRIVACY.md` | inbox command table | 48–50 |
| `CLEAR` and `LEAVE` do not erase the GUI, the repeater store, or outside copies | `PRIVACY.md` | "What else does the station keep?" | 63–64 |
| GUI messages 30 days, reception logs 14 days; repeater packets about 31 days; companion contacts and routes | `PRIVACY.md` | retention table | 67–72 |
| Visitor rows are a keyed hash, omits DM text, matchable with the station secret; 24 h / 30 days / 14 dates | `PRIVACY.md` | "Reply records" | 92–96 |
| Chat is memory-only; the model is not given contacts, measurements, or inbox contents | `PRIVACY.md` | "Link measurements and chat" | 104–109 |
| One active radio makes an aggregate personal; direct-companion keys stay in memory 24 h; only the approved handset is told the number | `PRIVACY.md` | "Station diagnostics" | 112–114 |
| Zero-hop companion key: flood advert, empty path or unforwarded zero path-byte, node type 1, 32-byte key | `mesh_edge/telemetry.py` | `direct_companion_key` | 201–233 |
| In-memory set, 24 h, chunks of 5000, cap 4096, `None` until the scan finishes | `mesh_edge/telemetry.py` | `DirectCompanions` | 236–294 |
| `direct_verified` is a non-forwarded plain flood advert with a zero path byte, not a companion id | `mesh_edge/telemetry.py` | archive packet sample | 474–487 |
| `observed_repeaters` counts repeater pubkeys advertised in 24 h, no hop test | `mesh_edge/telemetry.py` | neighbor read | 571–578 |
| Export is the integer only, after the non-repeater advert check | `mesh_edge/telemetry.py` | `verified`, `direct_companions` | 581–595 |
| Gauge label "companion identities heard directly / 24 h"; `recv_direct_count` is `directed_rx_per_min` | `mesh_edge/diagnostics.py` | `METRICS`, `RATES` | 37, 54–55 |
| Bucket retention: 1 day, 7 days, 30 days | `mesh_edge/diagnostics.py` | `RETENTION` | 86 |
| MESH sentence: packets/min and station TX, no identities | `mesh_edge/diagnostics.py` | `mesh_report` | 1085–1134 |
| A reading is the inbound transmission; hop 0 vs last relay vs directed empty path; hash prefixes collide | `RF_MEASUREMENT_SEMANTICS.md` | "Identify the hop first" | 5–20 |
| "SNR is b6's signal, not yours"; a saved path hides whose signal it was | `LINKTEST.md` | "Check your signal" | 9–23 |
| Direct vs relayed SNR wording on a `PING` | `mesh_edge/linktest_facts.py` | `_shown` | 384–405 |
| `NOISY` at +6 dB over the 7-day median; `BUSY` when the 5-minute TX minimum is above 25% | `mesh_edge/linktest_facts.py` | `_here` | 196–216 |
| Relayed `LINK`: "that is its signal, not yours" | `mesh_edge/linkiq.py` | `assess` | 211–216 |
| Documented usage questions and the two populations; visitors cannot ask | `LIVE_HELP.md` | approved-handset table | 94 |
| Visitor reply windows on G3-Console; silence when over limit; 75-second wait | `LIVE_HELP.md` | visitor limits | 63–79 |
| Direct-companion gauge, advert rules, approved handset may ask; advertised repeaters are not zero-hop | `DIAGNOSTICS.md` | signal and infrastructure | 50–56 |
| MESH sample and "last minute" vs a gap | `DIAGNOSTICS.md` | "Read a traffic report" | 27–35 |
| Diagnostic store does not keep the full key roster | `DIAGNOSTICS.md` | infrastructure labels | 66 |
| Visitor lines are fixed and fit 120 bytes; link history stays private | `mesh_edge/features.py` | visitor section | 399–404 |
| `VISITOR_LEFT` does not claim that nothing remains | `mesh_edge/features.py` | `VISITOR_LEFT` | 412–414 |
| Wait phrases, shortest 15 bytes | `mesh_edge/features.py` | `visitor_limit_notice` | 451–459 |
| Visitor refusal for a command that needs approval | `mesh_edge/features.py` | `visitor_approval` | 546–551 |
| `PING` fact: directly or through repeaters. `MESH` fact: packets and transmit time. No live census | `mesh_edge/features.py` | `FACTS` | 252–267 |
| Held-mention line names only the asking key | `mesh_edge/commands.py` | `held_summary` | 589–603 |
| Chat: 150 bytes, 44 tokens, 8 turns, 576 MiB, 60 C, two cores; counts stay out of the prompt | `mesh_edge/chat.py` | module docstring, constants | 1–24, 37–66 |
| Refusals: self, no signal claim, no weather/news/scores/prices | `mesh_edge/chat.py` | `SELF`, `NO_READINGS`, `NO_LIVE`, `SYSTEM` | 82–109 |
| Local server, model id `qwen3-0.6b`, `max_tokens` 44 | `mesh_edge/chat.py` | `_query`, `ChatModel` | 227–250 |
| Operator-check guard: 448 MiB then 384, calm traffic; numbers stay in code | `mesh_edge/inference.py` | `ResourceGuard`, module docstring | 1, 20–41 |
| FACTS is the only information; do not calculate; unknown answers `NA` | `meshdiag_prompt.py` | `SYSTEM` | 96–104 |
| FACTS block writes `none` for an unknown | `meshdiag_prompt.py` | `facts_block` | 223–227 |
| "directly" sorts as `route`; "how many users" sorts as `mesh` | `meshdiag_prompt.py` | `_TOPIC_RULES` | 590–591, 612–618 |
| `Hi` is not small talk; thanks and 73 are | `meshdiag_prompt.py` | `small_talk` | 770–777 |
| Counts are answered before chat; the model has no radio or database handle | `ARCHITECTURE.md` | "Diagnostics and local AI" | 86 |
| Pairing links two keys and does not copy the other radio's DMs or privileges | `PRIVACY.md` | "Paired radios" | 52–60 |
| A published report must not carry keys, sender names, or message bodies | `SECURITY.md` | opening | 7–8 |
