# Privacy on G3-Console

**Assume the station operator can read anything you DM to G3-Console.** MeshCore encrypts the message on its way to the contact you chose. G3-Console is that contact. The station decrypts it, and its separate MeshCore GUI can save the readable text for **30 days**. This can happen before you sign up, even if the bot never replies.

**The 72-hour limit covers a saved mention in your While You Were Out inbox.** The original public post, the DM you send to retrieve it and other people's copies can last longer.

We checked the Austin G3's settings and software on **December 11, 2026**. The times below are cleanup settings. A stopped service, a restart, a bad clock or a failed cleanup can leave older records. Other stations can choose different settings. See [how we checked](docs/privacy-audit.md) for the evidence and limits of this review.

[Who can see what](#who-can-see-what) · [Inbox controls](#while-you-were-out) · [Station archives](#what-else-does-the-station-keep) · [Internet reports](#what-leaves-the-station) · [Deletion requests](#how-to-ask-for-deletion)

## What if I only send PING?

1. **You advertise your radio.** Anyone who hears the advert can learn your radio name and public key. Check your location settings first. If you include coordinates, they can appear on public maps.
2. **You DM `PING`.** The station can match your key to a contact, read the word `PING` and see when it arrived. A direct reception measures your signal at G3. On a relayed message, G3 measures the last transmitter.
3. **The bot answers.** You have no WYWO registration. MeshMate can still record a reply against a code linked to your key for 24 hours. The GUI can archive the incoming DM. The repeater can keep and report the encrypted radio packet independently.

No signup, chat session or successful reply is needed for the station to receive traffic. Avoid sending passwords, private keys, exact locations or anything you would be uncomfortable sharing with the operator.

## Who can see what?

| Who | What they can learn |
| --- | --- |
| Someone else on the mesh | They can hear public posts and adverts. Another handset cannot open your inbox by copying your display name. Access follows the authenticated handset key. Anyone who obtains your private key could impersonate that radio. |
| A repeater or radio listener | They may see timing, packet type, length, short address identifiers, signal, acknowledgements and route information. Forwarding an encrypted DM between two other radios does **not** give G3 the text or their private keys. This assumes the endpoints and their keys are secure. |
| The G3 operator | The station can read DMs addressed to it, its own replies, posts on channels it can decode and saved inbox items. It can associate an authenticated contact's full public key with names, times, routes, watches and any location advertised. |
| Someone with access to the computer | The MeshMate panels show summaries such as inbox counts and ages. A person with sufficient host access can also read the underlying database, archives, configuration, logs and available backups, inspect live traffic or change future collection. |

A public key identifies a radio identity. By itself it doesn't establish a real name, phone number or home address. Reusing it across name changes can link activity. Repeated observations can suggest a routine or approximate location. Short route identifiers can collide, signal strength alone cannot pinpoint you, and a delivery acknowledgement doesn't prove anyone read the message. A DM doesn't grant access to your phone, contact list, other conversations or unsent location history.

Treat `Public` and hashtag channels as public. Anyone who knows a hashtag can derive its channel key. A private group is readable by every key holder, including a station given that key. See the MeshCore [packet format](https://docs.meshcore.io/packet_format/) and [message and advert fields](https://docs.meshcore.io/payloads/).

## While You Were Out

**Signing up.** DM `REG`, read the offer and send `YES` within ten minutes if you agree. The station must first receive your radio's acknowledgement of the offer. It saves your full public key, display name, consent terms, start time, watches and pause setting. Community registrations also identify the station. These records survive restarts and have no automatic inactivity expiry. The signup offer covers WYWO. The station's other archives and reporting operate independently.

**What qualifies.** New community inboxes start on the built-in `Public` channel alone. G3 saves new posts it hears on your watched channels that begin with a single mention such as `@[Avery]`. There is no backfill. Channel sender names are unverified. An ambiguous name can prevent collection. After a rename, advertise a unique name and register again with the same key.

Community inboxes only collect mentions. An approved handset can separately consent to collect **all posts** on a watched public channel. Some stations require senders to include `!hold` for mentions. G3 accepts the mention alone. A standalone **`!nohold`** in a post excludes it from both WYWO modes. Everyone listening can still receive, archive or share the original.

**What stays.** Each inbox holds up to **20 posts** and skips new ones while full. Each item includes the text, sender label, channel, recipient key, receipt and expiry times and reading position. On G3 it expires within **72 hours of receipt**. The software default is 24 hours. Reducing the limit shortens existing holds. Raising it doesn't extend them.

| DM | What changes in MeshMate |
| --- | --- |
| `?` then `M` | Read a page at a time. Acknowledging the last page removes the saved post. A duplicate-detection fingerprint can remain until expiry. An unacknowledged page can return. |
| `WYWO CHANNELS`, `WYWO ADD #austin`, `WYWO DEL #austin` | List or change your watches. Removing a channel stops future saves and leaves earlier posts readable. |
| `WYWO MENTIONS` | Switch future saves to mentions. Earlier posts remain. |
| `PAUSE` or `RESUME` | Stop or restart collection. Existing posts continue to age. |
| `CLEAR` | Delete your held posts and duplicate fingerprints. Keep your registration and watches. |
| `CHAT OFF` | End the conversation on this radio and clear its chat preference. The separate dashboard archive can still hold incoming DMs. |
| `LEAVE` | End chat, delete your registration, watches, pending consent and inbox, and remove personal reply links and welcome records. For the approved handset this also clears personal link histories. The operator's access list stays in place. |

### Paired radios

An approved handset can [invite one other radio](LIVE_HELP.md#pair-a-second-radio) to receive **future public mentions** of the same name. The first eligible key to redeem the code gets a consent prompt. That radio must acknowledge the prompt and confirm. A matching name alone grants no access. Keep the code private, even if both radios advertise the same name.

The worker keeps the invitation in memory for up to ten minutes. It becomes unusable on redemption, replacement, cancellation or disconnect. The separate GUI can archive a DM containing the code under its normal message policy. MeshMate keeps pairing commands out of AI chat.

After confirmation the database links both public keys, so the operator can associate the radios. Each inbox has independent watches, posts, expiry and reading progress. Pairing grants no access to the other radio's past messages, DMs, measurements or privileges.

The approved radio can send `WYWO UNPAIR` to remove the link and stop future copies. Each registration still holds the shared mention name, so the operator may still infer the association. `LEAVE` on either radio ends pairing and deletes only that radio's registration and inbox. Send it from both radios if you want to remove both registrations.

## What else does the station keep?

Each row has its own clock. **`CLEAR` and `LEAVE` cannot erase the GUI, radio or outside copies.** Even the deletion command can appear in the GUI archive.

| Where on G3 | What can be stored | Cleanup setting or limit |
| --- | --- | --- |
| MeshCore GUI | Readable incoming DMs and channel messages, sender name or key prefix, time, direction, channel, signal and available path details | **30 days** for messages, **14 days** for reception logs. Cleanup runs after each 24 hours of worker uptime. |
| GUI contacts and repeater records | Cached contacts, repeater statistics and configuration readings when collected | **90 days** of inactivity for contacts, **90 days** for statistics, **365 days** for configuration readings |
| openHop repeater | Raw radio packets, adverts, timestamps, paths and reception measurements. Encrypted DMs remain encrypted in the raw packet. | **31 days**, with a cleanup check about every six hours of uptime |
| G3-Console companion | Contact keys, names, routes and advertised positions. A separate queue can hold decoded messages awaiting delivery to an app. | Up to **1,000 contacts** and **512 queued events**. Capacity limits give no fixed deletion date. Optional openHop decoded message history was off. The GUI archive was on. |
| System logs, model caches, exports and backups | Depending on settings these may include identifiers, text or older copies of deleted data. | No verified maximum lifetime. |

The MeshMate login covers its own panels. G3's host GUI also has a read-only API that doesn't require a login. Anyone who can reach it may see public posts, routes, node names, key prefixes, advertised coordinates, statistics and even private channel **names**. Its message list selects channel slot zero and names beginning with `#`. It is designed to exclude DMs. Mislabeling a private channel can expose its posts. [How the GUI decides what's public](docs/privacy-audit.md#the-gui-and-its-api).

### Reply records

If the saved route says zero hops or G3 knows your contact but lacks a route, MeshMate can reuse the repeaters that carried your last relayed DM. They may carry both delivery receipts and encrypted replies and can see the timing and route of each packet. MeshMate keeps each eligible radio’s temporary route separate by full public key, even if two radios have the same name.

The route is available in memory for 60 seconds after an ordinary relayed DM. Only the operator’s approved handset can request up to ten minutes with a relayed [`REPATH` request](LINKTEST.md#repair-a-route). Directed messages do not extend that window. A newer flood replaces the route, including a flooded retry of the same message. A direct zero-hop flood, `LEAVE` or a disconnect clears it for future requests.

To recognize a radio’s retries of one message, the station holds in memory a hash of the sender’s key, the sender’s timestamp and the text, with the packet hash of the first attempt. A short command such as `PING` could be guessed from that hash. It is never written to disk and is used for 90 seconds at most. Older entries are dropped when that radio’s next message arrives, a visitor’s go with the rest of their in-memory record about ten minutes after their last message, and a disconnect clears them all.

To detect a stale multi-hop route, G3 also compares a fingerprint of the saved path and the timing and receipt status of up to two recent replies per radio. This check uses memory only and looks back ten minutes. After two missed receipts, a different set of repeaters from a fresh DM may carry one encrypted reply. That trial leaves the saved route unchanged.

A reply by DM can be sent by flood if a route is missing or a directed reply goes unacknowledged, as a companion radio does. G3 also floods a reply first, with no directed packet before it, when your DM arrived by flood and the way back to your radio has six or more repeaters. A reply that was flooded first to a radio that far away and goes unacknowledged can be flooded once more, so a reply is transmitted twice at most, not counting the copies of a flood that no neighboring repeater was heard passing on: G3 then sends the same encrypted packet up to two more times. The operator’s `REPATH` has its own fixed encrypted reply. A flooded reply is encrypted like a directed one, so only your radio can read it, but more repeaters carry it, and floods can expose the packet’s timing, short addresses and relay path to more listeners. A returning `PATH` packet can update the route in G3’s companion contact table, which has no fixed expiry.

Each attempt uses the normal reply records. To keep a duplicate receipt from confirming a different radio’s reply, the station also holds the short acknowledgment tag in memory for three minutes. This temporary set contains no names or keys.

G3 stores the times of its flooded replies from the last ten minutes to enforce twelve per ten minutes across all radios, even after a restart. A reply that is flooded twice has two entries. A confirmed cancellation before transmission releases its entry. An uncertain send still counts. Each entry is a time and a random reply token with no sender identifier, and newer entries replace it.

If you're using the community service, MeshMate treats you as a visitor even after you register. It stores a keyed hash of your public key alongside reply timing, type, a request fingerprint, airtime and delivery state. This record omits the DM text. The station can match a known key to the hash using a secret in the same database. That lets the operator link replies to your radio. Replies sent to the approved handset’s paired second radio are also marked, by their random reply token, as counted under the operator’s limits. The mark stays with the timing record after `LEAVE` or unpairing and expires with it.

- Recent contacts and reply records last **24 hours**. A welcome marker can last **30 days**. Daily totals cover today and the previous **14 UTC dates**.
- `LEAVE` removes recent and welcome records and detaches your identifier and request fingerprint from reply accounting. Timing and airtime remain for the rest of the daily window. Short-lived duplicate and rate checks can still apply for **ten minutes**.
- Approved handset reply records can include the full key, request fingerprint and page progress for **one day**. The welcome setting can persist until removal. Some station-wide counters have no scheduled reset.

### Link measurements and chat

**LinkIQ.** The approved handset can request a current reading without enabling history. After `LINK ON` and confirmation, hourly counts, signal, hops, acknowledgement results and duplicate fingerprints can be tied to the key across requests. G3 keeps **24 hours**. Other stations can choose up to seven days. Whole-hour cleanup can drop a sample up to an hour early.

Detailed ping history requires separate operator action and participant consent. It can hold the newest **1,024 pings per key for up to 30 days**, including time, signal, hops, path prefixes and packet, profile and route fingerprints. `LINK OFF` deletes both histories. Their consent settings otherwise persist until revoked.

**Guest chat.** Guest questions bypass the model until you DM `CHAT ON`. This works independently of WYWO registration. The worker keeps the guest opt-in and up to eight exchanges in memory for that radio. Two radios with the same display name still have separate sessions. `CHAT OFF` or `LEAVE` ends the session. It also ends after ten idle minutes, a worker disconnect or restart, or an operator pause of visitor service.

**Approved handset.** `CHAT ON` saves the approved key and activation time in the worker’s database. A restart loses the conversation but keeps the preference. The worker stops using earlier exchanges after ten idle minutes. With chat off, MeshMate sends no question to the local model. The separate TF-IDF classifier keeps aggregate timing and counts in memory.

**What the model sees.** The local model receives your question and relevant conversation. MeshMate leaves contacts, radio measurements and inbox contents out of chat prompts unless you type them yourself. The operator can read your DMs. Ending chat doesn’t erase [reply records](#reply-records) or the separate dashboard archive. The model server keeps what it has read in memory until the model is unloaded, which the station does 15 minutes after the model’s last answer to anyone. [Try local chat](LINKTEST.md#chat-with-the-on-board-model).

### Station diagnostics

MeshDiag keeps minute summaries for **one day**, 15-minute summaries for **seven days**, and hourly summaries and findings for **30 days**. Topology summaries and optional infrastructure records, including advertised keys, names and coordinates, generally age out after **one day**. Operator annotations default to **365 days**. A quiet period with only one active radio can make even an aggregate easy to associate with a person.

To count the companion radios the repeater hears directly, the archive helper holds in memory the public keys of companions whose adverts arrived with no relay, each for 24 hours after its last such advert. It never writes them to disk. Only the number reaches MeshMate, and only the approved handset can ask for it, together with the visitor counts above. A restart of the helper clears the set.

## What leaves the station?

G3's openHop repeater is configured to report packets and station status to **MeshTexas** and **Comchan** over the internet. Reports can include the raw packet, time, observer, path and signal. Encrypted DMs travel in these reports as ciphertext. Public posts and adverts may be decoded and displayed. This reporting runs independently of MeshMate registration and does not upload the WYWO database or the GUI's readable DM archive.

- [MeshTexas's privacy policy](https://meshtexas.org/privacy/) lists seven days for packets and three days for backups. An inactive node's name, key and last location can remain listed. The policy explains how to request hiding. Hiding a listing doesn't stop radio reception.
- [Comchan's retention policy](https://comchan.net/learn/security/) lists seven days for packets and up to three additional days in backups. A node moves to an inactive list after four days. [Other subscribers can receive the live feed](https://comchan.net/observers/).

Those are the services' published policies. We didn't audit their storage. Other observers, subscribers and radios can keep their own copies.

## How to ask for deletion

Send `LEAVE` from the original key. It must reach the worker and can succeed even if confirmation doesn't reach you. If the station stays silent, try again after the ten-minute rate window. If you lost the key or need help with another archive, contact the operator privately. Identify the station, your **public** key, approximate time and which copies concern you. Never send your private key. Ask outside services about their copies directly.

For a suspected disclosure, follow [private reporting instructions](SECURITY.md). Please keep names, keys, messages and screenshots out of public issues.

[DM guide](LIVE_HELP.md) · [Technical review and operator checks](docs/privacy-audit.md) · [Architecture](ARCHITECTURE.md)
