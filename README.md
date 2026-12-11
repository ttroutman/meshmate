# MeshMate

MeshMate is a **proof-of-concept test system** for trying out new MeshCore features by direct message.

Your radio was off all afternoon. Did anyone on `#austin` call for you?

MeshMate gives you a **While You Were Out** (WYWO) inbox on Austin’s MeshCore network. Once you’ve signed up, DM `?` to **G3-Console** to read the first public mention it saved for you. Send `M` for more.

Already have **G3-Console** in Contacts? [Send your first DM](#send-your-first-dm). If you see **G3-Rover** too, that’s the repeater. G3-Console is the bot that answers you.

## Add G3-Console

Connect the MeshCore app to your radio. You’ll need a route to the station over the mesh. [New to Austin Mesh? Start here.](https://www.austinmesh.org/join/meshcore-setup/)

**On your phone**, copy the entire contact URL below. In MeshCore, tap **⋮ → Add Contact → Import from Clipboard Link** and save **G3-Console**.

```text
meshcore://contact/add?name=G3-Console&public_key=7bddde84b727ae01a05c92b4ed3dbb9e9d2738e086d7cc72fa5378aee29cd5d7&type=1
```

**Reading this on a computer?** In MeshCore on your phone, tap **⋮ → Add Contact → Scan QR Code** and scan the code below.

<img src="docs/g3-console.png" alt="MeshCore contact QR code for G3-Console" width="244" height="244">

## Send your first DM

1. Choose a unique name for your radio. If you’re new or just renamed it, tap the **signal icon** and send one **Flood Routed Advert**. This shares your contact on the mesh so G3-Console can recognize you and reply.
2. Tap **Contacts → G3-Console**, type `REG` and tap **Send**. Wait for the signup terms.
3. If you agree, reply `YES` in the same DM within **10 minutes**. Your inbox starts when you see **“Signed up for mentions only.”**

Just want to check your signal? Send `PING` instead of `REG`. No signup needed.

## What gets saved?

G3-Console starts by watching `#austin`, `#sanantonio` and the built-in `Public` channel for you. It saves new posts it hears that begin with a single mention of your radio’s name. Ordinary conversation and DMs stay out of your inbox.

Say your radio is named **Avery**. While it’s off, Rae posts this in `#austin`.

```text
@[Avery] We moved to the north gate.
```

When you turn your radio back on, open your DM with G3-Console.

```text
You         ?
G3-Console  1 held. #austin Rae? “@[Avery] We moved to the north gate.”
```

The `?` after Rae’s name means the sender’s name is unverified. Once your radio acknowledges the last page, the post leaves your inbox. Senders can include `!nohold` to keep a post out.

Your inbox holds **20 posts for up to 72 hours**. When it’s full, new mentions are skipped. WYWO keeps your name and public key until you [delete your registration](PRIVACY.md) with `LEAVE`.

## Useful DMs

| Send | What happens |
| --- | --- |
| `?` | Read your first saved mention. |
| `M` | Get the next page or post. |
| `WYWO CHANNELS` | See which channels you’re watching. |
| `WYWO ADD #testing` or `WYWO DEL #testing` | Start or stop watching a public channel the station carries. |
| `PAUSE` or `RESUME` | Stop or restart collection. |
| `CLEAR` | Empty your inbox and keep your channel choices. |
| `LEAVE` | Delete your inbox, watches and registration. |
| `PATH` | See what G3-Console knows about your DM’s route. |
| `MESH` | Find out how busy the mesh sounds at the station. |
| `HELP` | See what else you can use. |

**No reply?** Give it a minute. A new DM can replace a pending reply. Check that you picked G3-Console and advertised your radio.

Visitors normally get up to three replies in ten minutes and ten a day. If you’ve hit that limit, wait before trying again. If your signup offer expired, send `REG` again.

The [full DM guide](LIVE_HELP.md) also covers link history and local AI chat, available to the operator’s approved handset.

## Run MeshMate yourself

From the project directory, use Python 3.11 or newer to replay [sample traffic](EVALUATION.md) without a radio.

```sh
python3 -m mesh_edge replay fixtures/station.jsonl --skill wywo
python3 -m mesh_edge linktest-replay fixtures/linktest.jsonl --config deploy/linktest.json
```

The first example uses a station that requires `!hold`. On G3-Console, the mention alone is enough.

<details>
<summary>Install the command line tools and run the tests</summary>

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
meshmate --help
meshmate replay fixtures/station.jsonl --skill linkiq
python -m unittest discover -s tests -q
```

The `mesh-edge` command and `mesh_edge` Python package remain available for existing integrations.

</details>

For a live station, start with [deployment and rollback](DEPLOYMENT.md). The reference setup uses a Linux Station G3 with openHop Repeater 1.1.5 and Core 1.1.4. Installing the Python package alone leaves your radio untouched.

- [Operator dashboard](GUI.md) · [Link tests and chat](LINKTEST.md) · [Diagnostics](DIAGNOSTICS.md) · [Radio measurements](RF_MEASUREMENT_SEMANTICS.md)
- [Architecture](ARCHITECTURE.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Third-party notices](THIRD_PARTY_NOTICES.md)
