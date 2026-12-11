# How MeshMate interprets a radio reading

A `LINK` request answers one question. **What did the station receive when this message arrived?** A reading applies to the inbound transmission at that receiver. The return path may differ. Asking about a single packet does not turn on personal history.

## Identify the hop first

| Evidence for the incoming message | What the station can report |
|---|---|
| Verified flood packet with zero traversed hops | The station heard the originating radio directly. The available received signal strength (RSSI) and signal-to-noise ratio (SNR) describe that transmission. |
| Verified flood packet with one or more traversed hops | The station measured the last relay. The originating radio's direct signal remains unknown. |
| Directed packet with no reliable traversed-hop count | The station can describe the last RF hop. An empty path at the destination is compatible with either direct or relayed delivery. |
| Valid route evidence but missing RSSI or SNR | The known route and any available measurement. Missing values remain unavailable. |
| Missing or ambiguous physical association | The station cannot attribute a radio reading to this request. |
| Correlated acknowledgement of a service reply | A radio acknowledged that transmission. Whether someone read the message remains unknown. |

On the supported G3 integration, the SX1262 callback attaches readings to the physical packet selected by the companion. [LinkIQ](mesh_edge/linkiq.py) matches its full sender key, request ID, logical packet ID and unique local reception ID with the verified DM. Multiple copies can have the same packet hash. A nearby timestamp or matching display name cannot pick the right copy.

Flood packets can record the path already traveled. Directed packets consume routing instructions as they move. If a message arrived over a saved route, the handset's **Reset Path** option may let a later message carry fresh route evidence. MeshMate sends no extra probe. An unknown route can also result from incomplete evidence.

`LINK PATH` can show the sender the ordered one-, two- or three-byte hashes in a validated flood path. It preserves repeated hops and abbreviates long paths with an omitted-hop count. Hash prefixes can collide. A particular hash alone cannot identify a relay.

## Read a signal margin

A negative SNR alone says little about the available margin. MeshMate grades a direct reception only when the measured SNR and the operator's receiver reference share an exact profile. Margin in dB equals measured SNR minus the decode reference. For example, a reading of 0 dB against a reference of −7.5 dB leaves 7.5 dB of estimated margin.

The profile label combines the receiver family, spreading factor, bandwidth in Hz and coding rate denominator. Look for `rx_profile` in pilot status after a request. The label reflects the driver's reported settings. Confirm those settings against the actual receiver after a retune, especially if the retune failed.

Preview a reference and the resulting reply bands offline from the repository root.

```sh
python3 -m tools.snr_reference sx1262:sf7:bw62500:cr5
```

The [reference helper](tools/snr_reference.py) prints a configuration fragment and example replies. It writes no files. The built-in estimate uses the chip's typical demodulation limit for the spreading factor. A measurement on the target receiver can replace that estimate using `--reference-db` and `--source`.

To commission a reference, add the reviewed `snr_reference` object to the worker configuration and restart the worker using the [deployment procedure](DEPLOYMENT.md). The worker has no default reference.

| Field | Meaning |
|---|---|
| `profile` | Exact label reported for the incoming packet |
| `source` | Origin of the reference, such as a bench measurement or data sheet revision |
| `reference_db` | Estimated SNR at the decode limit |
| `uncertainty_db` | Nonnegative allowance around the estimated margin |
| `moderate_db` | Minimum margin for a fair reading |
| `comfortable_db` | Minimum margin for a strong reading, greater than the fair threshold |

A direct reading wholly below the fair threshold is weak. If the uncertainty interval crosses either threshold, the reply can show the margin without a grade. A different profile, a relayed packet or an unresolved arrival suppresses the grade and margin.

## Compare observations over time

For authorized participants, `LINK ON` followed by consent starts coarse history. It stores hourly route counts, hop bins, service reply outcomes and direct signal histograms in 1 dB increments. Relayed readings stay out of the direct signal distribution. A renewed consent for a longer retention period starts a fresh history.

- `LINK HIST` needs at least three direct readings for a median. It can use RSSI when SNR is sparse. An early-versus-late SNR comparison uses equal groups of completed hours, each with at least five measurements across two or more hours.
- `LINK ADVICE` can use the approximate 10th–90th percentile range after five direct SNR samples. A comfortable calibrated inbound margin and at least three attempts with no acknowledgements can prompt a return-path check.
- `LINK OFF` revokes link history and clears the participant's saved link records. The separately authorized link-test store can retain more detailed path evidence. See [Privacy](PRIVACY.md).

These distributions describe successfully received packets. They cannot count transmissions the station missed. [MeshDiag](DIAGNOSTICS.md) keeps passive archive and statistics sources separate. An ambiguous zero SNR in those sources is omitted because it can mean the reading was missing. A directly associated SX1262 sample can establish an actual 0 dB reading.
