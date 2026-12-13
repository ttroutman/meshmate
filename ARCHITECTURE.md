# MeshMate architecture

MeshMate runs beside an openHop repeater. openHop owns the radio, packet forwarding and the companion identity. A separate Python worker handles commands, storage, diagnostics and optional local inference. The operator interface uses a private Unix socket that checks the connecting process’s user ID. Ordinary forwarding can continue when the worker is offline.

```text
MeshCore radio
    |
openHop router and companion
    |  authenticated local event stream
    v
MeshMate worker --------------------------------> SQLite
    |  commands, consent, measurements, queues       |
    |<----------------------------------------------+
    |  authorized reply and airtime reservation
    v
openHop dispatcher --> radio

Linux metrics and archive metadata --> MeshDiag --> operator reports
Operator CLI and optional GUI -------> private worker socket
```

## Modes and permissions

| Mode | Behavior |
| --- | --- |
| `OFF` | Stops sampling and radio commands. Local deletion and expiry remain available. |
| `PASSIVE` | Reads station telemetry. This is the default. |
| `SHADOW` | Keeps station operation passive. Offline replay uses fixtures and a simulated transport. |
| `PILOT` | Allows a commissioned companion and one approved full-service handset. Visitor access requires separate settings. |
| `ENABLED` | Requires explicit deployment approval and agreement between the station policy and worker configuration. |

Live operation requires a scoped credential, a matching connection and authorization to transmit. A saved boot approval is bound to the commissioned policy and selected link-test scope. Changing those permissions invalidates the old approval. The operator can stop application transmissions with `python3 -m mesh_edge pilot kill`. This leaves the repeater's own forwarding and protocol acknowledgements under openHop control.

## From a direct message to a reply

1. **Authenticate.** The companion decrypts a message addressed to it. The station plugin ties the sender's full key, packet and current connection to a short-lived reply opportunity. It also correlates available receive measurements with the exact packet.
2. **Validate.** `mesh_edge/live_openhop.py` checks the event against the negotiated identity, capabilities and frame limits. The listener passes accepted events into bounded queues. The session thread in `mesh_edge/pilot.py` owns command decisions and database writes.
3. **Choose a response.** `commands.py` handles explicit commands. Link tests use measurements from the station. `visitors.py` applies a narrower command set and separate limits. A confirmed `YES` must follow the acknowledgement of the matching consent prompt and arrive within the consent window.
4. **Reserve airtime.** The worker checks the operator switch, request age, reply size, load, rate limits and airtime. The station quotes the exact packet, including its route, airtime and expected acknowledgement. The worker records the reservation before handing off the reply.
5. **Settle.** Before the radio can transmit, the station reserves a receipt slot. It timestamps the matching acknowledgment on arrival. The worker prioritizes receipts and allows the full route-dependent interval after a successful handoff. A delayed receipt can confirm a prompt only for a `YES` that followed it. An uncertain handoff keeps its airtime debit. A restart leaves unconfirmed inbox pages available for explicit retrieval. Startup never replays an outbound backlog.

Two identical replies sent in the same second can have the same acknowledgment tag, even for different radios. G3 holds each tag for three minutes after admitting a transmission. If the next reply would reuse one, G3 waits for a fresh timestamp within the original request window. This keeps a duplicate receipt from confirming the other radio’s reply.

Ordinary replies use the contact’s saved route. If it says zero hops and the authenticated DM arrived as a relayed flood, the station can reverse the relay IDs for the reply and its authorized follow-ups. Before quoting the packet it can compare copies of that DM received within three seconds. It favors paths without repeated IDs, then fewer hops, then a clearer final signal. The original signal report stays tied to the first reception. A relay list never proves identity.

A directed DM carries no history of the relays it traversed. If the saved route says zero hops, G3 can reuse that radio’s last relayed DM path for 60 seconds. Each eligible visitor’s path comes from a reply opportunity tied to their full public key. Only the operator’s approved handset can extend the window to ten minutes with a relayed `REPATH`. The temporary path stays in memory and leaves the contact unchanged. A directly heard flood clears it.

For any eligible radio already in the contact table, a DM can arrive before openHop learns a return route. A valid, nonempty relay list from that radio’s own reply opportunity permits a directed reply. Without one, ordinary commands can wait for a route. G3 rechecks the route and its original expiry before transmission, including on queued replies and tour pages.

After two unacknowledged handoffs on the same saved multi-hop path within ten minutes, G3 may use a different reverse path on one subsequent directed reply. Both acknowledgment windows must have elapsed before the new DM arrives. Only a fresh relayed DM with distinct relay IDs qualifies. A borrowed path, a tour page or a single missed receipt cannot trigger this choice. The station keeps the saved contact unchanged.

If the route changes between quote and send, the station checks the other packet bytes against the original quote. Only proof that nothing reached the radio lets the worker reverse a debit, release the matching recovery reservation and request a fresh quote before the original deadline. A lost response to a submitted send remains uncertain.

The delivery receipt for a directed DM and the application reply are separate packets. The station can use the same temporary path for both. The receipt hook runs on this companion only, after openHop authenticates the full sender key and applies its acknowledgment policy. It preserves the receipt count, timing and tags. Detaching the subscription removes the hook.

An authenticated DM `PING` can authorize one encrypted **“Pong.”** by flood. The station opens a separate, single-use reply opportunity only after a missing-route refusal or a successful directed handoff whose acknowledgment window has elapsed. The worker and station each check the deadline and cancel on a matching receipt. Neither an uncertain handoff nor a missing contact qualifies. The worker accounts for both transmissions separately and persists a ten-minute cooldown shared across all radios. The station independently checks the fixed text and the cooldown. Inbox contents, chat, public channel requests and welcome pages are ineligible.

Only a literal `REPATH` DM from the approved handset can authorize the separate fixed encrypted route check. It has its own ten-minute cooldown.

Replies to the approved handset and to visitors can wait up to 75 seconds for transient conditions to clear. This window includes the wait for a `PING` fallback. Retrying an ordinary handoff requires evidence that transmission has not started. A newer request from the same sender can replace a waiting reply. Tours and welcomes have separately authorized, paced follow-ups that stop when the user writes again.

The optional public `#bot` service uses a distinct channel grant. It can answer addressed link tests on that channel. Inbox retrieval and chat use DMs only.

Visitor replies yield to the approved handset. They have separate per-person and aggregate budgets and use the remaining daily airtime allowance. The dispatcher adds the proposed reply to all local transmit time in the last 60 seconds. For the first reply to each visitor DM, the total must fit within 75% of the repeater’s one-minute limit. Automatic welcome and tour pages must fit within 50%. This leaves airtime for forwarding other traffic.

## Personal inboxes

The station plugin and worker must both enable community WYWO. `named` limits replies to a short list of keys. `open` permits authenticated contacts. The approved handset keeps its own permissions in either case. Guests opt into chat independently of WYWO. Link history and all-post collection remain restricted to the approved handset.

The worker synchronizes active watches with the station for each connection. The plugin verifies public channel slots and keys, checks the current contact name and filters out ambiguous mentions. It sends a separate event for each eligible visitor mention, even when the approved handset also watches all posts on that channel. The worker rechecks the recipient, consent, watch, timestamp, hold policy and duplicate digest before saving.

`community_wywo.py` manages membership and consent. `wywo.py` supplies shared, recipient-scoped storage and pagination. A page advances only after the matching acknowledgement. The final page removes the held item. See [Privacy and consent](PRIVACY.md) for retention and deletion.

For [two explicitly paired keys](LIVE_HELP.md#pair-a-second-radio), the worker recognizes pairing commands in verified plain DMs before chat. The approved radio issues a one-use invitation. The other key must redeem it, acknowledge the terms and confirm. The database links two registrations. Each still owns its own watches and inbox.

The repeater already sends mentions of the approved name. The worker requests the union of both radios’ mention channels, keeping all-post collection limited to the approved handset’s choices. The second copy has to pass the single-mention, sender opt-out, watch, start time, pause and retention checks independently. Removing either registration removes the pairing.

## Diagnostics and local AI

MeshDiag combines Linux metrics, station counters and optional archive metadata. Its time buckets preserve measurement source and distinguish missing readings from zero. A separate archive helper can project selected data under the archive owner's account. LinkIQ keeps consenting users' signal statistics apart from station diagnostics.

Explicit commands and measurements take priority over free-form chat. When local AI is enabled, a visitor eligible for replies can send `CHAT ON` by DM. The worker holds [guest sessions](PRIVACY.md#link-measurements-and-chat) in memory, separate for each radio. Model replies use the same directed delivery and airtime limits as other visitor replies.

Only the approved handset can use the local model to classify an unresolved question with chat off. The TF-IDF classifier can compare topic choices in memory without selecting the reply. The model has no direct radio, administrative or database interface.

## Development boundaries

The worker uses a single SQLite writer, an owner-private directory, a rollback journal and a 30 MiB primary database cap. The radio adapter and the worker share a versioned policy. Keep the two sides in sync when changing command parsing, identity checks, delivery grants or watch formats.

The offline replay CLI accepts synthetic authentication and observation fields. Use it for tests only. Exercise changes to the native bridge against the supported openHop packages with simulated radios before deploying them to a station.

[Getting started](README.md) · [Deployment](DEPLOYMENT.md) · [Link tests](LINKTEST.md) · [Diagnostics](DIAGNOSTICS.md) · [Operator interface](GUI.md)
