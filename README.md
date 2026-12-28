# MeshMate

MeshMate is a **proof-of-concept test system** for trying out new MeshCore features by direct message.

## Add G3-Console

On Austin’s MeshCore network, **G3-Console** is the bot that answers your DMs. **G3-Rover** is the repeater.

**On your phone**, connect MeshCore to your radio and copy the entire link below. Tap **⋮ → Add Contact → Import from Clipboard Link** and save **G3-Console**.

```text
meshcore://contact/add?name=G3-Console&public_key=7bddde84b727ae01a05c92b4ed3dbb9e9d2738e086d7cc72fa5378aee29cd5d7&type=1
```

**Reading this on a computer?** In MeshCore on your phone, tap **⋮ → Add Contact → Scan QR Code** and scan the code below.

<img src="docs/g3-console.png" alt="MeshCore contact QR code for G3-Console" width="244" height="244">

You’ll need a route to the station over the mesh. [New to Austin Mesh? Start here.](https://www.austinmesh.org/join/meshcore-setup/)

**Before you send a DM**, know that the station operator can read it. G3’s dashboard can keep incoming messages for 30 days, even a `PING` sent without signing up. [See what the operator can learn, what goes online and how to delete your data](PRIVACY.md).

[Set up your inbox](#send-your-first-dm) · [Pair a second radio](#pair-a-second-radio) · [Explore other features](#what-else-can-i-try) · [Run MeshMate yourself](#run-meshmate-yourself)

## While You Were Out

Our goal is **practical message storage that respects your privacy and uses mesh airtime efficiently**. You opt in and choose which channels to watch. MeshMate sends you saved mentions only when you ask for them.

**Set up While You Were Out (WYWO) before you go offline.** For a new community inbox, [send `REG` to G3-Console](#send-your-first-dm) and confirm with `YES`. If you own the station’s approved handset and want to use a second radio with the same name, [pair the radios](#pair-a-second-radio).

Your inbox starts empty. G3-Console only saves new mentions it hears after you sign up. When you’re back, DM `?` to read the first saved mention and `M` for more.

## Send your first DM

1. For a community inbox, choose a unique radio name. Check your location settings first. Coordinates in an advert can appear on [public maps](PRIVACY.md#what-leaves-the-station). Tap the **signal icon** and send one **Flood Routed Advert** so G3-Console can recognize you and reply.
2. Tap **Contacts → G3-Console**, type `REG` and tap **Send**. This asks for the signup terms. Wait for G3-Console’s reply.
3. Read the terms. If you agree, reply `YES` in the same DM within **10 minutes**.

**How do I know I’m registered?** After `YES`, G3-Console sends this confirmation for a new community inbox.

> Signed up for mentions only. Watching Public. WYWO ADD #name adds a channel. WYWO CHANNELS lists watches. ? reads, M continues.

If you missed the reply, send `WYWO CHANNELS` from the same radio. A list of your watches, such as **“Your watches include Public”**, confirms you have an inbox. If the reply tells you to send `REG` to sign up, registration hasn’t completed.

**Just saying hello?** DM `Hi` to G3-Console. You can also send `PING` to [check your signal](LINKTEST.md#check-your-signal). Both work without signing up or turning on chat.

**Want to chat with the local AI?** Anyone who can DM G3-Console can send `CHAT ON` without operator approval or WYWO signup. Wait for confirmation, give the AI about 15 seconds if the confirmation asks for it, then try [a two-choice moon base adventure](LINKTEST.md#chat-with-the-on-board-model). Send `CHAT` to check your session or `CHAT OFF` to end it. Guest sessions end after ten idle minutes.

## Pair a second radio

You can keep the same name on both radios. Only the station’s **approved handset** with an existing WYWO inbox can issue a pairing code. A community signup alone doesn’t grant that permission.

1. **Second radio** — [Add G3-Console](#add-g3-console), check your location settings and send one **Flood Routed Advert**. Skip `REG` on this radio.
2. **Approved handset** — DM `WYWO PAIR` to G3-Console. Keep the one-use code private.
3. **Second radio** — Within **10 minutes**, DM `WYWO PAIR <code>` to G3-Console. Replace `<code>` with the 12 characters you received. Wait for the terms and check the name.
4. **Second radio** — If you agree, reply `YES` within **10 minutes** of the offer. For a new inbox, look for **“Paired for future mentions. Watching Public only.”**

**Missed the pairing confirmation?** Send `REG` from the second radio. If the link is active, G3-Console replies **“Already paired.”** The `WYWO CHANNELS` command checks the inbox but can’t tell you whether the radios are paired.

Each radio has its own watches and saved posts. Ask a friend to [post a new mention](#what-gets-saved) on a channel both radios watch, then DM `?` from each radio. Reading one copy leaves the other unread.

The second radio doesn’t inherit old messages or operator privileges. While paired, it has the approved handset’s reply limits rather than a visitor’s. To stop future copies, send `WYWO UNPAIR` from the approved handset. [More about pairing and unpairing](LIVE_HELP.md#pair-a-second-radio) · [What the station stores](PRIVACY.md#paired-radios)

## Choose your channels

**New inboxes start with the built-in `Public` channel only.** Want mentions from `#austin` too? DM `WYWO ADD #austin` to G3-Console. Wait for the confirmation, then add any other channels you want, one at a time.

For example, send `WYWO ADD #sanantonio` to follow that channel too. Send `WYWO CHANNELS` to check your list or `WYWO DEL #austin` to stop watching Austin. Your existing choices stay in place if you register again.

## What gets saved?

On channels you watch, G3-Console saves new posts it hears that begin with a single mention of your radio’s name. Ordinary conversation and DMs stay out of your inbox.

**Try it after signup.** Ask a friend to mention your radio by name in the built-in `Public` channel. You can leave your radio on. For example, if your radio is named **Avery**, Rae could post this.

```text
@[Avery] We moved to the north gate.
```

Once G3-Console hears the post, send `?` in your DM with the bot.

```text
You         ?
G3-Console  1 held. Public Rae? “@[Avery] We moved to the north gate.”
```

**“You have no WYWO inbox”** means you need to [register first](#send-your-first-dm). **“No held replies”** means you’re signed up and your inbox is empty.

The `?` after Rae’s name means the sender’s name is unverified. Once your radio acknowledges the last page, the post leaves your inbox. Senders can include `!nohold` to keep a post out.

Your inbox holds **20 posts for up to 72 hours**. When it’s full, new mentions are skipped. WYWO keeps your name and public key until you [delete your registration](PRIVACY.md#while-you-were-out) with `LEAVE`.

The 72-hour limit applies only to the inbox copy. The original post can remain on other radios, in [station archives](PRIVACY.md#what-else-does-the-station-keep) and on public sites.

## Useful DMs

| Send | What happens |
| --- | --- |
| `Hi` | Get a short greeting. On your first visit, two tips may follow. A new DM stops the tips. |
| `REG` | [Start WYWO signup](#send-your-first-dm). Read the terms, then send `YES` within 10 minutes if you agree. |
| `?` | Read your first saved mention. |
| `M` | Get the next page or post. |
| `WYWO CHANNELS` | Check your registration and see [which channels you’re watching](LIVE_HELP.md#manage-an-inbox). |
| `WYWO PAIR` or `WYWO UNPAIR` | From the approved handset, [invite a second radio or stop future copies](#pair-a-second-radio). |
| `WYWO ADD #testing` or `WYWO DEL #testing` | Start or stop watching a public channel the station carries. |
| `PAUSE` or `RESUME` | Stop or restart collection. |
| `CLEAR` | Empty your inbox and keep your channel choices. |
| `LEAVE` | End chat and delete your MeshMate inbox, watches and registration. [What remains?](PRIVACY.md#reply-records) |
| `HELP` | See what’s available to your radio. |

**No reply?** On a busy mesh, G3-Console can wait up to 75 seconds for a chance to transmit. Give it that time before sending another DM. A new message can replace a pending reply. Check that you picked G3-Console and advertised your radio.

**Did replies stop after you moved?** In MeshCore, choose **Reset Path** for G3-Console, then send one `PING`. Wait up to 75 seconds for an incoming **Pong**. “Delivered” on your outgoing message only confirms that G3 heard you.

If your DM arrived as a flood, your radio has no working route to G3. G3 then answers along the route your radio teaches it in the next few seconds, or back through the repeaters that carried that DM, and not along a route it saved earlier. If that way back has six or more repeaters, G3 floods the reply instead. A DM that arrived as a directed packet gets a directed reply over the saved route first. If the route is missing or your radio’s acknowledgment doesn’t come back, G3 [sends the same encrypted reply by flood](LINKTEST.md#repair-a-route), as a companion radio does. A reply that was flooded first to a radio that far away can be flooded once more if no acknowledgment comes back. Either way a reply goes out twice at most, not counting the copies of a flood that no neighboring repeater was heard passing on: G3 then sends the same packet up to two more times, and repeaters that have it already ignore the copies. After two floods G3 doesn’t answer your radio’s own retries of that message, so send a new one if neither reached you. Your radio’s answer to a flood teaches G3 a new route. Floods are limited to six per radio and twelve for everyone in ten minutes.

**Got a Pong?** Send `HELP` once. Seeing an incoming command list confirms an ordinary directed reply can reach you. The “Delivered” label on your outgoing DM only tells you that G3 acknowledged your request.

If you’re using the **operator’s approved handset**, you can also [request a route check with `REPATH`](LINKTEST.md#repair-a-route). This option is reserved for the approved radio.

**Already got “Not sure what you asked”?** G3-Console sends that hint only once every ten minutes per radio. **`Hi` bypasses that wait** and gets its own greeting. It still counts toward the reply limits below and needs airtime like any other DM.

**How many replies can I get?** G3-Console allows up to **12 replies per radio in ten minutes** and **40 in a rolling 24 hours**. All visitors share 20 replies in ten minutes and 120 in 24 hours. G3 also accepts up to 24 incoming requests per radio and 72 across all visitors in ten minutes.

The last available directed reply may include a warning like `Reply limit reached. Wait 7m.` Give it seven minutes before trying again. G3 won’t send another DM to remind you. [See how G3 estimates the wait](LIVE_HELP.md#other-visitor-services).

If a community signup offer expires, send `REG` again. If a pairing code or offer expires, request a fresh code with `WYWO PAIR` on the approved handset.

## What else can I try?

Once you’ve [added G3-Console](#add-g3-console) and advertised your radio, open **Contacts → G3-Console**. Your first DM can be `PING` or even `Can you hear me directly?` Both work without `REG` or `CHAT ON`. Send one DM at a time and wait for the reply. For a short introduction, send `TOUR`.

| What you want to know | Send | Read the example |
| --- | --- | --- |
| How strong was the signal? | `PING` | [Whose signal did the station measure?](LINKTEST.md#check-your-signal) |
| Which repeaters carried my message? | `PATH` | [Follow a message through two repeaters](LINKTEST.md#follow-your-route) |
| Is the mesh busy around here? | `MESH` | [Make sense of a ten-minute MeshDiag report](DIAGNOSTICS.md#read-a-traffic-report) |
| What do the numbers mean? | `What is SNR?` | [Try a few questions in plain English](LINKTEST.md#plain-questions) |
| Can we play a game? | `CHAT ON` | [Play a text adventure with the local AI](LINKTEST.md#chat-with-the-on-board-model) |

The **operator’s approved handset** can also [compare signal readings over time with LinkIQ](LINKTEST.md#compare-signals-with-linkiq) and [check for multiple routes](LINKTEST.md#more-tests-for-the-approved-handset). See the [full DM guide](LIVE_HELP.md#approved-handset) for commands and permissions.

## About MeshMate

In Austin, we run MeshMate on a [Radxa Cubie A7Z](https://docs.radxa.com/en/cubie/a7z) with 2 GB of RAM inside a [BQ Voyage Station G3](https://pro.bqvoy.com/product/motherboard-for-station-g3/). The board runs Debian 13 and uses openHop to control the G3’s SX1262 LoRa radio.

[ttroutman](https://github.com/ttroutman) welcomes feedback, ideas and bug reports. [Open a GitHub issue](https://github.com/ttroutman/meshmate/issues/new) to share what worked, what didn’t or what you’d change. Please [report sensitive issues privately](SECURITY.md).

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

For a live station, [choose an installation path](DEPLOYMENT.md#choose-an-installation-path). Our G3 uses openHop Repeater 1.1.5 and Core 1.1.4. Installing the Python package alone leaves your radio untouched.

- **Station operators** can [open the dashboard](GUI.md#open-the-panels), [offer community inboxes](DEPLOYMENT.md#community-wywo) and [restore DM replies after a reboot](DEPLOYMENT.md#restore-on-boot).
- **Curious how it works?** [Follow a DM from arrival to reply](ARCHITECTURE.md#from-a-direct-message-to-a-reply) or [see how MeshMate interprets signal readings](RF_MEASUREMENT_SEMANTICS.md#identify-the-hop-first).
- [Architecture](ARCHITECTURE.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Third-party notices](THIRD_PARTY_NOTICES.md)
