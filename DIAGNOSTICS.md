# MeshDiag operator guide

MeshDiag describes activity observed at one station. Start in `PASSIVE` mode and open MeshDiag in the [operator panels](GUI.md). Check each value's **source, sample count and last observation time** before interpreting it. A gap represents missing evidence. A measured zero represents an observation.

The default sampling interval is 20 seconds. Collection reads local inputs without requesting a ping, advert, trace or remote status. The companion's `MESH` command uses those observations when live replies are enabled.

## What the sources measure

| Source | Available evidence | Interpretation |
|---|---|---|
| `host` | One-minute load, available memory, swap use, free disk space and, where available, memory pressure, CPU temperatures and cooling states | A cooling request alone cannot establish that the CPU reduced its clock speed. |
| `openhop_stats` | Packet counters, local transmit and observed receive airtime, duplicate and forwarding counts, CRC errors and recent signal samples | Transmits include local and forwarded traffic. A rise in CRC errors has several possible causes. |
| `openhop_archive` | Recent reception metadata, completed-minute packet counts, path summaries, noise samples and advertised infrastructure | Several physical receptions can share one packet hash. Archive and statistics counts can overlap. |
| `systemd` | Service status and restart counters | Check the unit journal to learn why a process restarted. |
| `synthetic` or `replay` | Explicitly labeled fixture events | Useful for testing the detectors, including faults and sensor readings that some boards don't expose. |

The Linux collector supports G3 hardware with openHop Repeater 1.1.5 and Core 1.1.4. Available sources depend on the driver, kernel and service permissions. For example, a missing power sensor leaves the supply rail unknown. Replay can exercise a voltage detector, but a USB power interface reporting zero is insufficient evidence of a rail failure.

### Connect the statistics and archive readers

The [collector](mesh_edge/telemetry.py) prefers the scoped `MESH_EDGE_STATS_TOKEN_FILE` for the companion statistics endpoint. With that setting absent, `MESH_EDGE_OPENHOP_TOKEN_FILE` enables the broader statistics endpoint. Supply a restricted local credential file. The collector makes a loopback GET with a two-second timeout and excludes unrelated response fields. If authentication fails, other available sources can still contribute.

The archive reader opens SQLite read-only. When the worker lacks access to the database, the optional [archive exporter](mesh_edge/archive_export.py) runs under the archive owner's account and passes selected metadata over local IPC. See [Deployment](DEPLOYMENT.md) for the installation steps. The reader begins at the current packet cursor and also queries the most recent completed minute. It excludes full frames, message bodies, coordinates, sender names and raw keys from the diagnostic snapshot.

## Read a traffic report

DM [G3-Console](README.md#add-g3-console) `MESH` or ask `How busy is the mesh?` You can do this without registering for an inbox. Here’s a sample reply.

> Mesh here, last 10 min: 3.2 packets/min heard, this station transmitting 2.4% of the time. Normal for this site.

- **3.2 packets a minute** works out to about 32 packets in ten minutes. A packet could carry a message, an advert or a repeat of something the station already heard.
- **2.4% transmitting** means the station spent about 14 seconds sending during those ten minutes. That includes forwarding other people’s traffic.
- **Normal for this site** means the activity fits this station’s recent history. Another receiver across town might hear a very different mix.

If the reply says **last minute**, the station only has enough recent data to give you a shorter view. A missing reading leaves a gap. It doesn’t mean the mesh went quiet.

### How the operator can check the numbers

`MESH` prefers the statistics RX rate and falls back to archive RX counts. It can report local TX airtime separately. A figure must have a sample within two minutes. For a ten-minute summary, each reported metric needs at least three measured minutes and matching coverage counts. Nine or ten measured minutes display as the full window. With less coverage, the reply gives the count or uses the latest minute for all figures. A normal activity assessment requires a recent traffic baseline.

Interference, collisions and undecodable traffic can go unseen. These figures cannot establish total channel occupancy.

- **Hourly totals** cover the previous 60 completed minutes. Counter intervals count in the minute in which they ended. The first interval can straddle the hour boundary. Coverage is the measured interval duration divided by one hour, capped at 100%.
- **Archive totals** count completed minutes with evidence. Keep these separate from the statistics totals to avoid counting the same traffic twice. Missing identifiers or flags leave the corresponding detailed counts unavailable.
- **Transmissions per 100 receptions** use paired counter intervals. MeshDiag sums the packet counts before division and leaves a zero denominator unavailable.
- **Forwarding time**, when the optional timer is installed, measures successful local forwarding calls. The collector weights each interval by its number of forwards. A handler reset, an idle interval or a gap over 90 seconds interrupts the estimate. Minima and maxima describe interval means. Queue delay and end-to-end delivery time require additional measurements.

## Interpret signal and path observations

Signal charts summarize the received hop. MeshDiag reports p10, median and p90 from bounded histograms with 1 dB RSSI and 0.5 dB SNR bins. The archive is preferred for recent packet evidence. The fallback statistics list has a size limit and can miss packets between polls. The archive's direct signal series uses received, nonforwarded ordinary flood adverts with an explicit zero-hop wire path. Other packet samples can describe the final relay. See [RF measurement semantics](RF_MEASUREMENT_SEMANTICS.md).

The noise detector uses timestamped archive readings once per sensor timestamp. Cached readings form a separate series because the sensor time is unknown. Packet RSSI and SNR never substitute for a noise measurement.

The infrastructure count measures distinct repeater keys advertised in the previous 24 hours. Advertisements can arrive through other repeaters. Fewer observed adverts could reflect a change in observation timing or propagation.

The direct companion count (`direct_companions`) measures distinct companion keys whose own adverts the repeater received with no relay in the previous 24 hours. An advert counts when its own path byte says zero hops and openHop recorded no received path for it, whether or not the repeater then forwarded it. That covers a flood advert that arrived with an empty path and a zero-hop advert, which no repeater passes on. Older firmware shares another radio's contact as a zero-hop advert by replaying that radio's stored advert. A zero-hop advert therefore counts only when its timestamp is within ten minutes of the time it was heard, which also leaves out a companion whose clock is wrong. A contact share sent with transport codes never counts. The advert's flags must mark a companion, and the key must also appear among openHop's non-repeater adverts. The archive helper reads the archive in slices of 5,000 rows per sample and reports nothing until it has covered the full 24 hours. It keeps the keys in its own memory for 24 hours after each one's last direct advert and exports only the count. A companion that sends no advert, or adverts only through another repeater, is left out. The approved handset can ask for this count by DM.

### Optional infrastructure labels

For each completed archive minute, MeshDiag examines up to 64 frequent nonempty flood paths, excluding TRACE. Repeated RF copies contribute to the counts. Each one-, two- or three-byte hop prefix is classified as resolved, ambiguous, unresolved or withheld.

To enable labels, independently verify infrastructure keys and roles. Set `MESH_EDGE_INFRASTRUCTURE_FILE` on the archive reader to a local JSON object mapping up to 256 full 64-hex keys to distinct short labels. Keep the file private and deny group and other write access. The reader accepts at most 32,768 characters. Archive entries alone offer insufficient evidence of a key's origin.

A label requires a unique prefix match, a verified roster entry and a repeater record seen in the last 24 hours. Stale, abbreviated and non-repeater entries can still create collisions. More than 4,096 inventory entries suppress resolution. Unseen radios may share a prefix. Every hop must qualify before a path receives labels.

The worker retains counts and up to eight frequent labeled sequences per minute for 24 hours. The table displays the top ten retained sequences. The diagnostic store excludes the full key roster and raw hash sequences. The ordering describes the observed path and cannot prove physical adjacency or location.

## Investigate a finding

The [analyzer](mesh_edge/diagnostics.py) compares the median of occupied minute means in each closed five-minute window with the preceding hour, separately by source and metric.

1. Regular metrics need three recent occupied minutes and 36 baseline minutes. The five-minute infrastructure sampler needs one recent and nine baseline samples.
2. A change must reach the larger of a metric-specific minimum and four scaled median absolute deviations. Each metric has a direction of concern, such as rising noise or falling direct SNR.
3. Three consecutive qualifying windows normally establish persistence. An open finding keeps its original baseline. Gaps break the streak and two windows below half the threshold resolve the finding.
4. Review the effect size, coverage, sample counts and suggested checks. Extra reference windows cover 15 minutes, 24 hours and seven days. Their medians need at least 60% coverage. Only explicit fault evidence can establish a confirmed local fault.

To compare a change, place an experiment marker with an optional configuration fingerprint. The comparison uses equal scheduled windows from the same source and excludes buckets straddling the change. Compare the actual coverage on each side. A small set of weaker direct adverts could reflect a different mix of transmitters. A stable reference transmitter helps isolate the effect.

Within the live delivery ledger's 24-hour window, a comparison can include acknowledged service handoffs. Check both attempt and acknowledgement counts. The denominator excludes simulated sends, pending replies and uncertain handoffs without independent confirmation. For reproducible offline cases, see [Evaluation](EVALUATION.md).

## Storage and cleanup

| Record | Normal retention |
|---|---|
| Minute buckets and topology | 24 hours |
| 15-minute buckets | 7 days |
| Hourly buckets and findings | 30 days |
| Experiment markers | 365 days by default |

Counter rates are weighted by elapsed time. Counter resets, reboots, missing predecessors and gaps over 90 seconds exclude the affected intervals. Maintenance runs on five-minute boundaries and can discard older aggregates early when active SQLite pages exceed 22 MiB. The aggregate purge clears measurements, topology and findings while preserving experiment markers. [Privacy](PRIVACY.md) covers separate subscriber records and archive boundaries.
