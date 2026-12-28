# Using MeshMate by DM

**Before you message the bot**, check your radio’s location settings. An advert can share your coordinates. The operator can read DMs to the bot, and G3’s separate dashboard can archive them for 30 days even without signup. [Read the privacy guide](PRIVACY.md).

In the MeshCore app, open the companion contact named by the operator. The repeater and the companion can have different names and keys on the same board. Send `HELP` in a direct message to the companion to see what you can use. Commands ignore case. Send one line at a time and wait for a reply.

## Sign up for community WYWO

While You Were Out (WYWO) stores new public mentions the station hears while you are away. The operator must enable this service for your contact.

1. Give your handset a unique display name. Advertise your contact so the station can recognize your key and learn a route back.
2. DM `REG`. Your first inbox starts on the built-in `Public` channel only. Check the collection rule and expiry. The station needs an acknowledgement from your handset for this prompt.
3. If you agree, send `YES` within ten minutes. Wait for confirmation before expecting new mentions. If there is no active offer, send `REG` again.
4. DM `?` to read the first saved item. Send `M` for the next page of a long post or the next item. An unacknowledged page can appear again.

A public message must start with a single explicit mention. For a handset called Avery, a qualifying post on a watched public channel might read `@[Avery] Meet at the north gate.` If your terms require a marker, the sender should use `@[Avery] !hold Meet at the north gate.` A sender can add `!nohold` to exclude a post.

Ordinary conversation and posts from before registration are excluded. A duplicate name alone can’t claim an inbox. If you rename the handset, advertise again and repeat registration with the same key. The station may miss packets, and anyone who can post to a public channel can type a display name. Treat sender labels as unverified.

## Pair a second radio

If you own the station’s **approved handset** and a second radio, both can collect new mentions of the approved handset’s name. You can keep the same name on both radios. The first radio must already have a WYWO inbox. Regular community inboxes can’t issue invitations.

1. On the **second radio**, add G3-Console and send a Flood Routed Advert so G3 can reply. Check your location settings before advertising.
2. On the **approved handset**, DM `WYWO PAIR` to G3-Console. It replies with a one-use code. Keep it private. Anyone eligible who gets the code could claim the invitation.
3. On the **second radio**, DM the full `WYWO PAIR` command with the code to G3-Console within **10 minutes**. Skip `REG` on this radio. Wait for the terms, check the name and reply `YES` within **10 minutes** if you agree.
4. Wait for **“Paired for future mentions.”** A new inbox watches only `Public`. Add channels on each radio separately. Ask a friend to post a new mention on a channel both watch, then DM `?` from each.

The radios get separate copies. Reading, clearing or pausing one inbox leaves the other alone. Pairing never copies old posts, all-post watches, chat sessions or operator privileges.

While paired, the second radio has the approved handset’s reply limits instead of a visitor’s, and they’re counted on their own. A drive test with it can’t use up the visitors’ limits, and the visitors can’t stop it. What it was sent while paired stays out of the visitors’ count after the pairing ends.

Only one second radio can be paired at a time. Sending `WYWO PAIR` again replaces an outstanding invitation. On the approved handset, `WYWO UNPAIR` cancels a pending invitation or stops future copies. Either radio can send `LEAVE` to delete its own inbox and end the pairing. The other inbox keeps any existing posts until read, cleared or expired. [What the station stores](PRIVACY.md#paired-radios).

## Manage an inbox

To get mentions from another channel, DM `WYWO ADD #austin` or substitute a channel the station carries. Wait for confirmation before adding another. Only new posts count. The built-in `Public` channel and `#public` are separate channels.

Registering again keeps your choices, even if you’ve removed every channel. If you send `LEAVE` and later sign up from scratch, you start with `Public` alone.

| Send | Effect |
| --- | --- |
| `HELP WYWO` | Get the short inbox guide. |
| `WYWO CHANNELS` | List your watches. Use a page number if the reply offers more. |
| `WYWO ADD #trail` | Add a public channel installed on the station. Include the hashtag. |
| `WYWO DEL #trail` | Stop watching that channel. Previously saved items remain readable. |
| `PAUSE` and `RESUME` | Stop and restart collection. Posts from the gap are skipped. |
| `CLEAR` | Remove held posts while keeping your registration and watches. |
| `LEAVE` | End chat and delete your registration, subscriptions and inbox. [Separate archives and public copies remain](PRIVACY.md#what-else-does-the-station-keep). |

Every inbox has room for 20 posts. When full, it skips additional posts until space opens. Expiry is set by the station, with a 72-hour maximum. Community access supports up to 64 subscribers. Your registration stays active after the messages expire.

## Other visitor services

- `Hi` gets a short greeting, even if you’ve already had the “Not sure what you asked” hint in the last ten minutes. The greeting uses one regular reply. Two tips may follow on your first visit.
- `TOUR` asks for an introduction. Its pages follow one at a time over a few minutes, each once your radio has confirmed the first sending of the message before it. A new message cancels remaining tour pages, and so does a page your radio doesn’t confirm. `HELP` works either way.
- `PING` or `can you hear me?` checks the signal of your incoming message.
- `PATH` asks which route information reached the station.
- `MESH` asks how much activity the station has heard locally.
- `CHAT ON` starts a [conversation with G3’s local AI](LINKTEST.md#chat-with-the-on-board-model). Guests can start one without operator approval or `REG`. Wait for confirmation before sending your first question. The AI is loaded when someone asks for it, so the confirmation may ask you to give it about 15 seconds.
- `CHAT` checks the setting for this radio. `CHAT OFF` ends the session and leaves your inbox alone. After ten idle minutes, send `CHAT ON` to start a new guest session. The AI leaves memory 15 minutes after its last answer to anyone. When a reply says it's asleep, send `CHAT ON` again.

G3-Console counts incoming requests and outgoing replies separately. All limits use rolling windows. A reply sent at noon counts toward the daily limit until noon the next day.

| G3-Console visitor limits | Per radio | All visitors combined |
| --- | ---: | ---: |
| Incoming requests in the last ten minutes | 24 | 72 |
| Replies in the last ten minutes | 12 | 20 |
| Replies in the last 24 hours | 40 | 120 |

`REG` and `YES` each use one reply. Chat controls and AI answers count toward the same limits. A `PING` can use two replies in ten minutes if its reply gets no receipt and G3 [sends the same encrypted reply once more by flood](LINKTEST.md#repair-a-route). G3 does that after a directed reply, and after a reply it flooded first to a radio six or more repeaters away. Each transmission counts in the ten-minute limits, even when a receipt gets lost. The second transmission doesn’t count toward your daily limit, and G3 sends one radio at most half as many second transmissions in a day as that limit allows. Extra welcome pages count only against the shared pool. If G3 hears no neighboring repeater pass a flood on, it sends the same packet up to two more times. Those copies count toward none of these limits.

The last allowed directed reply can include a warning such as `Reply limit reached. Wait 7m.` If a reply to your radio went unconfirmed in the last ten minutes, the warning is added only when the whole reply stays within 43 bytes, so that the reply itself still gets through. The signup question and a page of held mentions always carry it, because a `YES` or `M` sent at once would get no answer. G3 rounds the longest wait up to the next minute, or to the next second for waits under a minute. If your radio can get another reply in two minutes but the shared pool needs seven, wait seven minutes. Another visitor can use that shared slot first. G3 sends no separate warning once a limit is full. The fixed `Pong.` sent by flood never carries a warning.

If G3 asks you to retry `REG` after the wait, send it again and wait for the signup terms before sending `YES`. A limit warning by itself can’t confirm signup.

Other stations can [adjust their reply limits](DEPLOYMENT.md#visitor-reply-limits). The software defaults to three replies per radio and six shared in ten minutes, with ten per radio and 60 shared in 24 hours.

If the station is busy or still learning the route back to you, it can wait up to **75 seconds** to send a reply. A newer DM from your radio can replace the waiting reply. Give it that time before retrying, including if you missed confirmation of `LEAVE`. The station can stay silent if it runs out of airtime, can’t find a route or reaches a reply limit.

## Approved handset

The approved handset has a separate set of permissions and reply limits. Some functions require additional station configuration or personal consent.

| Send | Effect |
| --- | --- |
| `WYWO MENTIONS` | Switch to mentions immediately. Use `CLEAR` separately to erase previously saved posts. |
| `WYWO ALL`, then `YES` after the terms | Opt into saving ordinary public posts on your own watches. This mode is unavailable to community subscribers. |
| `WYWO TEST`, then `?` | Try a local practice mention when enabled and the inbox is empty. |
| `LINK`, `LINK PATH`, `LINK ADVICE` | Check how the request arrived and get advice based on available evidence. |
| `REPATH` | [Request one encrypted route check](LINKTEST.md#repair-a-route) from the approved handset. Limited to one per ten minutes. |
| `LINK ON`, then `YES` after the terms | Opt into LinkIQ history. `LINK HIST` reads it. `LINK OFF` stops and deletes it. |
| `MULTI`, `HEALTH` | Inspect repeated receptions or station health. |
| `usage`, or ask “how many users have DMed G3-Console?” or “how many companions reached the repeater directly?” | Get the station's counts, with chat on or off. DMs: other radios answered in the last 24 hours, and DMs from other radios today (UTC) and over 7 days. Direct: distinct companion radios whose own adverts the repeater heard with no relay in the last 24 hours. Code reads these from the station's records. The local model never sees or writes them, and visitors can't ask. |

For more detail, see [signal interpretation and chat](LINKTEST.md), [retention and deletion](PRIVACY.md) and [operator controls](DEPLOYMENT.md).
