# Privacy and consent

MeshMate runs on the station computer. The passive profile collects station diagnostics. An operator can separately enable direct messages, public channel watches, link history and local AI. Send `HELP` by direct message to see which services your handset can use.

**A private inbox means the station limits retrieval to your handset key.** The original mention is public. The station operator can read the local database. When the operator enables the public `#bot` link test, everyone on that channel can also read the requests and replies. Use direct messages for personal commands.

## While You Were Out

Send `REG` by direct message and read the offer before sending `YES`. The station must receive a delivery acknowledgement for the matching offer before your confirmation arrives. The offer expires after ten minutes. A different reply or a change in the terms cannot authorize collection.

On registration MeshMate stores the handset's full public key, display name, consent settings, start time and watched channels. Community registrations also record the station key. These records persist across restarts. Message expiry does not cancel registration.

- Only new posts the station hears on eligible public channels can qualify. In mentions mode a post must begin with one `@[Name]` address. Some stations also require `!hold`. Channel sender names are unverified.
- A sender can include the standalone marker `!nohold` to exclude a post from WYWO. This applies even to an approved handset that has separately confirmed `WYWO ALL`. Community inboxes always use mentions only.
- Each inbox holds up to 20 posts. When full, it skips new posts. A saved item includes the original text, channel, displayed sender, recipient key, receipt and expiry times, and reading position. A per-recipient digest prevents duplicate collection.
- The default retention is 24 hours and the maximum is 72 hours. A shorter station limit also shortens existing entries. A later increase cannot extend them.
- The station answers `?` and `M` by direct message to the requesting key. An acknowledged page advances the reading position. The final acknowledgement deletes the post. A duplicate digest can remain until expiry. If delivery is uncertain, ask again before expiry.

| Send by DM | Effect |
| --- | --- |
| `WYWO CHANNELS` | See your watches. Before community signup, the only starting channel is the built-in `Public`. |
| `WYWO ADD #name` or `WYWO DEL #name` | Change future collection. Removing a watch leaves earlier posts readable. |
| `WYWO MENTIONS` | Keep future collection to mentions. Existing saved posts remain. |
| `PAUSE` or `RESUME` | Stop or restart future collection while keeping your settings. |
| `CLEAR` | Erase held posts and duplicate records. Your subscription stays active. |
| `LEAVE` | Remove your registrations, held posts, pending consent, watches, chat preference and personal histories. |

A deletion command has to reach the worker. It can take effect even if the radio cannot send confirmation. If you hear nothing, retry after the ten-minute rate window or ask the operator to delete your data by full public key. A changed handset key cannot retrieve an old inbox.

## People the station has not approved

MeshMate calls other contacts visitors. The companion needs a contact key to authenticate their messages. The operator chooses the visitor stage independently of community WYWO.

| Stage | Handling of visitor messages |
| --- | --- |
| `off` | The station plugin drops visitor DMs before they reach the worker. |
| `count` | Only counts reach the worker. |
| `shadow` | The worker evaluates replies in memory and keeps aggregate counts. It transmits nothing to visitors. |
| `named` | Listed keys can receive replies. Other contacts stay in shadow. |
| `open` | Any contact the companion can authenticate may request visitor services, subject to route and airtime limits. |

Community WYWO requires a separate setting in `named` or `open`. It allows up to 64 registrations. The station looks up the current contact name using the authenticated key. Duplicate or ambiguous names block new collection. After a name change, advertise a unique name and repeat registration with your original key. A display name alone never grants access to an inbox.

Visitor reply records use a keyed hash of the public key. The station retains reply timing, airtime, delivery status and recent-contact records for 24 hours, welcome records for 30 days and aggregate daily counts for 14 days. A station administrator with the database and a candidate key can correlate the hash. Registered inboxes separately retain the full key as described above.

`LEAVE` removes the visitor's welcome and recent-contact records and unlinks reply records from that person. The station keeps timing and airtime for global rate accounting. In-memory duplicate and rate checks can last ten minutes. An operator pause preserves existing registrations and stops new visitor collection. Removing access through the installed community policy purges affected inboxes on worker startup. Switching to `off`, `count` or `shadow` also clears identifiable visitor ledger records.

## Link measurements and chat

- **Current signal** — `LINK` can report a current reception without history. After `LINK ON` and confirmed consent, LinkIQ stores hourly counts, direct signal statistics, hop counts, acknowledgement outcomes and duplicate digests under the approved key. The default is 24 hours and the maximum is seven days. Whole-hour expiry can remove a sample up to an hour early.
- **Detailed ping history** — A separate operator action with participant consent can retain up to 1,024 recent pings per approved key for 30 days. Records can include time, signal, hops, path prefixes and packet, radio profile and route digests. `LINK OFF` revokes both histories and deletes their records.
- **Chat** — `CHAT ON` saves the approved key and activation time. The worker keeps up to eight recent exchanges in memory and stops using them after ten idle minutes. `CHAT OFF` and `LEAVE` clear the preference and conversation. A worker restart clears the conversation. Chat text stays out of the MeshMate database.
- **Model inputs** — The local model receives the question and, for chat, recent conversational context. With chat off, an unresolved plain question may still be sent to the local model for topic selection. The worker excludes account metadata, measured readings and inbox contents from chat prompts. Anything you type can itself contain personal information. The model server may cache its last prompt independently. The optional TF-IDF comparison retains aggregate counts and timing in memory. Visitor questions bypass the model.

## Station records and external copies

The approved handset's reply ledger keeps request digests, identifiers, timestamps, airtime and outcomes for a rolling day. `LEAVE` unlinks personal debits while preserving global limits. It also removes the welcome marker. The operator's access policy remains in effect.

MeshDiag keeps minute aggregates for one day, quarter-hour aggregates for seven days and hourly aggregates and findings for 30 days. Topology summaries expire after a day. The optional repeater catalogue can retain advertised infrastructure keys, names and coordinates for a day after the last sighting. Operator markers default to 365 days. Keep personal details out of marker descriptions.

The worker uses an owner-private SQLite database with secure deletion enabled. Expiry routines run while the worker is running. Treat the database, configuration, operator credentials and backups as sensitive. Application deletion cannot erase flash remnants, snapshots, independently retained openHop or GUI archives, companion contact lists, other radios' copies or public posts already transmitted. Operators should review those systems separately.

[Command guide](LIVE_HELP.md) · [Architecture](ARCHITECTURE.md) · [Security](SECURITY.md)
