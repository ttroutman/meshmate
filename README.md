# MeshMate

**Catch up on missed mentions, check a radio link and see how busy your MeshCore network is, all by direct message.**

MeshMate runs beside an openHop repeater. A companion contact handles messages while the repeater continues forwarding packets. You can try the core services on a laptop with Python 3.11 or newer, using the included synthetic recordings. No radio, model, API key or third-party Python package is needed for replay.

## A missed reply, from channel to inbox

Avery wants to catch replies while their handheld is off. On a station offering community inboxes, they DM the companion `REG`, read the terms and reply `YES`. Later, the station hears a public post on a channel Avery watches.

```text
#trail   Rae     @[Avery] We're meeting at the north gate.
DM       Avery   ?
DM       Bot     1 held. #trail Rae? “@[Avery] We're meeting at the north gate.”
```

The question mark after Rae's name flags an unverified display name. Only Avery's registered handset key can retrieve that inbox. Once the handset acknowledges the final page, MeshMate removes the saved post. Senders can add `!nohold` to exclude a post.

## Try it offline

Run these commands from a checkout. The first replays the inbox workflow. The second shows how a station answers signal and route questions.

```sh
python3 -m mesh_edge replay fixtures/station.jsonl --skill wywo
python3 -m mesh_edge linktest-replay fixtures/linktest.jsonl --config deploy/linktest.json
```

Each line of output is a JSON record. Look for `held`, `duplicate reception` and the reply quoting the original post. Both replays report zero radio transmissions. The inbox fixture uses a station that requires an explicit `!hold` marker. [Explore the test cases](EVALUATION.md).

## What you can ask

| Feature | DM the companion | What you get |
| --- | --- | --- |
| While You Were Out (WYWO) | `REG`, then `YES` after the prompt | A personal inbox for future public mentions |
| Inbox controls | `?`, `M`, `WYWO CHANNELS`, `LEAVE` | Read, continue, see watched channels or delete your registration |
| Link tests | `PING`, `PATH`, `can you hear me?` | Signal and route information from the incoming message |
| MeshDiag | `MESH` | A local activity report based on traffic the station heard |
| LinkIQ | `LINK`, `LINK ON`, `LINK HIST` | A current signal report and opt-in history |
| Local AI | `CHAT ON`, `CHAT OFF` | Short conversations with a model running on the station |

Send `HELP` to see what's enabled for you. The operator chooses who can use each service. Community WYWO is opt-in, with up to 64 registrations and 20 items per inbox for at most 72 hours. Visitors get mentions only. All-post collection, personal link history and AI chat remain restricted to the approved handset. [Read the DM guide](LIVE_HELP.md).

## Install the CLI

In a virtual environment, install from the checkout and try the command.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
meshmate --help
meshmate replay fixtures/station.jsonl --skill linkiq
```

The `mesh-edge` command and `mesh_edge` Python package remain available for station integrations.

## Operate a station

The reference deployment targets a Linux Station G3 running openHop Repeater 1.1.5 and Core 1.1.4. The live integration checks specific upstream files before applying compatibility patches. Installing the Python package alone leaves your radio untouched. Use the full source tree and review the station account, paths and service versions before deploying.

- [Deployment and rollback](DEPLOYMENT.md) covers passive monitoring, live replies, visitor access and startup policy.
- [Link tests and local chat](LINKTEST.md) explains what the station can measure and what the model can see.
- [Operator dashboard](GUI.md) covers optional MeshCore GUI integration.
- [Diagnostics](DIAGNOSTICS.md) and [RF measurement semantics](RF_MEASUREMENT_SEMANTICS.md) explain how to read results.
- [Privacy](PRIVACY.md) covers consent, retention, deletion and separate archives.

## Development

```sh
python3 -m unittest discover -s tests -q
```

See [architecture](ARCHITECTURE.md), [contributing](CONTRIBUTING.md), [security reporting](SECURITY.md) and [third-party notices](THIRD_PARTY_NOTICES.md).
