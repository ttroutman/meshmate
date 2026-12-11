# How we checked privacy on the Austin G3

[Start with the privacy guide](../PRIVACY.md) for what happens when you send a message. This page records the checks behind the guide so another operator can repeat them.

## Scope and limitations

On December 11, 2026 we compared the running station's feature settings, storage permissions and installed code with the [MeshMate revision under review](https://github.com/ttroutman/meshmate/tree/0f21ea001a69f352be14d35e75492b349b2f5446). We checked openHop Repeater 1.1.5, Core 1.1.4 and MeshCore GUI 1.26.4 separately. A filtered settings check returned policy values without exposing channel secrets, credentials or the contact list. We used invented identities for the message tests.

We did **not** read anyone's messages, inspect real inboxes, search production logs for text, transmit test traffic or change any station setting. We didn't measure the age of the oldest surviving copy, inspect backup media, test internet reachability or verify deletion by third parties. The review establishes what the software can record and when it should clean up. It cannot prove that a particular packet arrived or was erased.

## Effective settings matter

The running worker had DM replies enabled, visitor access set to `open` and community WYWO enabled. The negotiated link test scope was DM. A public `#bot` test on another installation exposes both questions and replies to that channel. Community registration allows up to 64 people. G3 accepted a leading mention without `!hold`. No all-post watches were active at the check. The approved handset can change its own watches independently.

The worker reported **72 hours** for WYWO even though the baseline file specified **24**. The stored setting took precedence. LinkIQ was set to **24 hours**. Check the live settings, the terms sent during signup and the negotiated capabilities after reconnecting. A feature being installed doesn't establish that it is in use.

| Visitor stage | What gets through to MeshMate |
| --- | --- |
| `off` | The station plugin drops visitor DMs before the worker. |
| `count` | Only counts reach the worker. |
| `shadow` | The worker evaluates possible replies in memory and keeps aggregate counts. It sends none. |
| `named` | Listed contacts can receive replies. Others stay in shadow. |
| `open` | Any authenticated contact can request visitor services, subject to route and airtime limits. |

Community WYWO needs separate authorization in `named` or `open`. Pausing visitor service preserves registrations. Removing access through the installed policy purges affected inboxes at worker startup. Moving to a stage without replies also clears identifiable visitor accounting. None of these switches disables reception, the host GUI or the repeater's observer reports. See [station filtering](../deploy/openhop/visitor_events.py), [visitor accounting](../mesh_edge/visitors.py) and [community consent](../mesh_edge/community_wywo.py).

## A deletion test with invented contacts

We used the [visitor inbox fixture](../tests/test_visitor_inboxes.py) with a simulated clock and raised the test reply quota so the whole exchange could run in one window. We counted rows in the temporary MeshMate database. Each line includes the result of the preceding steps.

| After this step | Registrations | Watches | Held texts | Duplicate fingerprints | Reply records linked to the key | Unlinked reply records |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Answer one signal check | 0 | 0 | 0 | 0 | 1 | 0 |
| Acknowledge the signup offer and confirm | 1 | 1 | 0 | 0 | 3 | 0 |
| Receive one qualifying public mention | 1 | 1 | 1 | 1 | 3 | 0 |
| Send the last page, awaiting acknowledgement | 1 | 1 | 1 | 1 | 4 | 0 |
| Receive the acknowledgement | 1 | 1 | 0 | 1 | 4 | 0 |
| Process `CLEAR` | 1 | 1 | 0 | 0 | 5 | 0 |
| Process `LEAVE` | 0 | 0 | 0 | 0 | 0 | 6 |
| Advance just over a day and run cleanup | 0 | 0 | 0 | 0 | 0 | 0 |

The fingerprint prevents the same packet from filling the inbox again. The timing of an unlinked record can still be compared with an archive. Removing identifiers is no guarantee of anonymity. These counts cover only the tables shown.

## Where to look in MeshMate

| Question | Code and findings |
| --- | --- |
| What ties consent to a person? | [Community registration](../mesh_edge/community_wywo.py) holds a pending offer in memory. [Approved handset commands](../mesh_edge/commands.py) can persist the key, feature, hash of the terms and offer times. Consent offers expire after ten minutes. Access depends on the original key and matching offer. |
| What identifies a post? | [Station checks](../deploy/openhop/pilot_events.py) validate eligible public channels. [WYWO storage](../mesh_edge/wywo.py) ties each saved item and duplicate fingerprint to a recipient. [Cleanup](../mesh_edge/commands.py) enforces the shorter of the accepted and current limits. |
| Can the operator recover a visitor's identity? | [Visitor records](../mesh_edge/visitors.py) use HMAC over the key. An administrator with the database can test a candidate public key. [Approved reply accounting](../mesh_edge/governor.py) can store the key directly. Unsettled replies must be resolved before normal expiry. |
| Can a dashboard user browse inboxes? | The [MeshMate panel](../gui/edge_admin.py) requests [worker summaries](../mesh_edge/service.py) and offers per-key controls. Counts and ages can still be revealing on a small station. The host GUI has separate access to messages. |
| How much radio history is saved? | [LinkIQ](../mesh_edge/linkiq.py) keeps hourly summaries. The [detailed ping store](../mesh_edge/linktest_store.py) has separate consent and cleanup. It can retain infrastructure adverts separately from handset histories. Ambiguous route prefixes can outlast individual adverts. |
| What reaches the model? | [Chat](../mesh_edge/chat.py) and [question handling](../mesh_edge/linktest_live.py) use a local model. Chat transcripts stay out of the worker's SQLite tables. [Topic comparison](../mesh_edge/topic_shadow.py) keeps aggregate results. A distinct optional [link test preview](../mesh_edge/linktest_shadow.py) can hold up to 32 previews in memory for five minutes. |
| What survives a metrics purge? | [MeshDiag](../mesh_edge/diagnostics.py) ages findings from the last observation. Operator markers survive the metrics purge and expire separately after 1–3,650 days depending on configuration. G3 uses 365. Avoid personal details in annotations. |

The [storage layer](../mesh_edge/storage.py) uses an owner-only directory and database file, in-memory temporary storage, a rollback journal and [SQLite secure deletion](https://www.sqlite.org/pragma.html#pragma_secure_delete). We checked the owner-only permissions on G3. MeshMate does **not** encrypt the database itself. SQLite overwriting deleted content cannot wipe flash remnants, copied files, exports, snapshots or restored backups.

## The GUI and its API

The GUI receives [decoded incoming DMs](https://github.com/pe1hvh/meshcore-gui/blob/1d5a15877cc8831ee6503167bd262178114e3a9d/meshcore_gui/ble/events.py#L753-L817) separately from MeshMate. Its [shared message handler](https://github.com/pe1hvh/meshcore-gui/blob/1d5a15877cc8831ee6503167bd262178114e3a9d/meshcore_gui/core/shared_data.py#L386-L390) passes them to the [message archive](https://github.com/pe1hvh/meshcore-gui/blob/1d5a15877cc8831ee6503167bd262178114e3a9d/meshcore_gui/services/message_archive.py#L120-L148). A bot permission check or an empty inbox says nothing about that path.

The [retention settings](https://github.com/pe1hvh/meshcore-gui/blob/1d5a15877cc8831ee6503167bd262178114e3a9d/meshcore_gui/config.py#L434-L465) set age cutoffs. The [cleanup loop](https://github.com/pe1hvh/meshcore-gui/blob/1d5a15877cc8831ee6503167bd262178114e3a9d/meshcore_gui/ble/worker.py#L350-L355) depends on uptime. Frequent restarts can postpone cleanup. A GUI contact cache expiring doesn't remove a contact on the companion.

The [read-only API](https://github.com/pe1hvh/meshcore-gui/blob/1d5a15877cc8831ee6503167bd262178114e3a9d/meshcore_gui/services/public_api_service.py#L54-L84) classifies channels by slot or name. This is independent of MeshMate's key checks. The API was enabled with permissive cross-origin settings. Access still depends on network reachability. Restrict the whole GUI to trusted users, review allowed browser origins, check channel labels and disable unused APIs. Keep the archive directory private.

## The repeater and outside observers

openHop had a **31-day** packet cleanup setting. Its [scheduler](https://github.com/openhop-dev/openhop_repeater/blob/1.1.5/repeater/engine.py#L2689-L2702) and [database cleanup](https://github.com/openhop-dev/openhop_repeater/blob/1.1.5/repeater/data_acquisition/sqlite_handler.py#L4133-L4191) are independent of the GUI. Optional decoded companion history was disabled. Its separate 31-day setting would apply if enabled. Check the offline queue and contact store separately.

Both observer destinations were enabled. We found no type exclusions for ordinary DM packets, public channel traffic, adverts, path packets or acknowledgements. Scheduled neighbour lists were off. The [packet fields](https://github.com/openhop-dev/openhop_repeater/blob/1.1.5/repeater/data_acquisition/storage_utils.py#L80-L101) and [MQTT publisher](https://github.com/openhop-dev/openhop_repeater/blob/1.1.5/repeater/data_acquisition/mqtt_handler.py#L1132-L1167) explain why an outside service may see a transmission the bot ignores. [Outside retention and contact options](../PRIVACY.md#what-leaves-the-station) depend on each service.

## Checks for the next review

1. Compare effective worker settings with signup text. Repeat the offline [consent](../tests/test_consent_delivery.py), [visitor](../tests/test_visitors.py) and inbox tests with invented contacts.
2. Review GUI and companion archives independently. Confirm cleanup actually ran after restarts using non-content status or aggregate age checks. Avoid printing messages or contact lists.
3. Review library and application debug settings, system log rotation, model prompt caches and backup expiry separately. Debug output can include text. Check what happens when an old backup is restored.
4. Review observer destinations and packet exclusions before changing them. Update the [public guide](../PRIVACY.md) if access, reporting or retention changes. Keep credentials, logs, private keys and personal data out of the repository.
