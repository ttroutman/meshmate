# Deploy MeshMate on a station

For local replay without a radio, start with the [quick start](README.md). The scripts below target an existing Linux Station G3 with systemd. They preserve the installed `mesh-edge` service names, paths and Python module.

## Choose an installation path

| Starting point | Action |
| --- | --- |
| Fresh station, diagnostics only | Install the passive observer below |
| Fresh station, direct messages planned | Start with the supervised HELP pilot below |
| Running HELP pilot | Enable commands once |
| Running command release | Update the release from a separate checkout |

The passive observer and the HELP pilot are alternative first installations. The pilot installer refuses an existing installation or state directory. Plan any migration separately and keep a consistent private backup of the configuration and SQLite database.

Use the complete source tree for deployment. Run installer commands from a reviewed staging directory on the board. The reference layout uses the `radxa` account for MeshMate, `g3radio` for archive access, and Python 3.13. The command integration expects `openhop-repeater.service`, an existing MeshCore companion, openHop Repeater 1.1.5 and Core 1.1.4 under `/opt/g3-openhop/venv`. It checks source hashes before patching a separate copy. A mismatch requires review of the integration. Schedule a forwarding interruption for installation and policy changes.

## Passive observer

On a fresh system with those accounts, run the following from the project root. The optional archive exporter supplies local radio metadata using a separate account and a Unix socket. Omit its unit from the commands if the station lacks that archive.

```sh
(
    set -eu
    sudo mkdir -m 0755 /opt/mesh-edge
    sudo mkdir -m 0755 /etc/mesh-edge
    sudo cp -R mesh_edge meshdiag_prompt.py gui deploy /opt/mesh-edge/
    sudo chown -R root:root /opt/mesh-edge
    sudo chmod -R u=rwX,go=rX /opt/mesh-edge
    sudo install -m 0644 deploy/passive.json /etc/mesh-edge/config.json
    sudo install -m 0644 deploy/mesh-edge.service deploy/mesh-edge-archive.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl start mesh-edge-archive mesh-edge
)
```

Check the mode using the status commands below. A fresh observer reports `PASSIVE` and `enabled` false for the command pilot. Allow two samples for changes in counters. If desired, run `sudo systemctl enable mesh-edge-archive mesh-edge` after verification. See [diagnostics](DIAGNOSTICS.md) for sources and coverage.

## Supervised HELP pilot

The first installer looks for a private `host-config.json` in the staging directory. Start with a copy of `deploy/pilot-preparation.json` outside version control, with permissions 0600. Configure the following fields for the approved station.

- Set `mode` to `PILOT`, `live_help` and `operator_approved` to true, and `live_commands` to false.
- Set `pilot_companion_name` and `pilot_companion_key` to the companion's exact advertised name and full public key. Set `users` to an object mapping one different handset public key to its approved display name. Use 64 lowercase hexadecimal characters per key.
- Leave the channel list empty for HELP. Use only public keys. The installer creates the local service credential.

Run `sudo bash deploy/live/install_pilot.sh`. Verify the connection and arm only when ready to test a private `HELP` from the approved handset. The initial credential allows just that fixed reply.

## Enable and update commands

To upgrade a healthy HELP pilot **once**, list up to four approved public channels installed on the companion. Quote hashtag names in the shell. For example, to watch only the built-in public channel, run

```sh
sudo bash deploy/live/enable_commands.sh Public
```

This step enables the command services and defaults to requiring `!hold` on mentions. Local AI needs a separately running model server ([Local AI on demand](#local-ai-on-demand)). For subsequent code-only upgrades use `sudo bash deploy/live/update_commands.sh`. The updater checks both policy files, runs in-memory radio tests, keeps the existing database and quotas, and validates the new worker disarmed. It can keep the repeater running when the native code and policy are unchanged.

Each of the following is a separate policy change. Apply only the options you intend from the staging tree. Verify the new release after each change.

| Option to `update_commands.sh` | Effect |
| --- | --- |
| `--linktest-live dm` | Enable DM [link tests](LINKTEST.md) and the feed needed for visitor replies |
| `--reviewed-mentions /root/mentions.txt Public` | Allow automatic mentions after review. Replace `Public` with the full commissioned channel list. Existing subscribers renew with `REG` and `YES` |
| `--enable-reviewed-service /root/deployment.txt` | Promote an approved pilot to `ENABLED` and retire the temporary channel trial |

## Community WYWO

Start with a working command release, DM link tests and WYWO enabled. Include the built-in `Public` channel in the commissioned channel list and verify it in slot 0. New community inboxes start on `Public` alone. If it’s unavailable, signup waits until it’s restored. Other configured channels remain available for people to add individually. Existing subscriptions and the approved handset’s defaults are unchanged.

Visitor access is off by default. For a limited trial use `--visitor-wywo on --visitors named` followed by one to four full visitor public keys. For all known contacts, prepare a private dated review documenting who was consulted and the decision on visitor replies and inbox retention. Then run

```sh
sudo bash deploy/live/update_commands.sh --visitor-wywo on --visitors open /root/visitor-review.txt
```

Visitors also get basic help, tours, link tests and mesh reports. Ordinary registration requires a unique contact name and an acknowledged prompt. The approved handset can [pair a second radio by DM](LIVE_HELP.md#pair-a-second-radio) when live DM link tests and community WYWO are available. The second key must be eligible for visitor replies. The community service holds up to 20 public mentions for each of 64 subscribers for up to the configured retention, capped at 72 hours. The station's `!hold` policy still applies. See the [DM guide](LIVE_HELP.md) and [privacy rules](PRIVACY.md).

With local AI enabled, visitors eligible for replies in `named` or `open` can DM `CHAT ON` without individual approval or community WYWO. To check this on a guest radio, send `CHAT ON`, wait for confirmation and about 15 seconds while the model loads, try [a short conversation](LINKTEST.md#chat-with-the-on-board-model) and send `CHAT OFF`. Pausing visitor service ends guest sessions.

Verify `visitors.negotiated` matches the selected audience, `visitors.wywo_negotiated` is true and `wywo_watches.synced` is true. After arming, test with a second handset using `REG`, wait for the terms, reply `YES`, then check `WYWO CHANNELS`. After a matching public mention, send `?` by DM. Use `M` for more.

For a temporary stop use `python3 -m mesh_edge visitors pause` from the active release as the service user. Use `visitors resume` to continue and `visitors status` for counts. **Decommissioning deletes affected inboxes.** This includes `--visitor-wywo off`, changing to visitor stage `off`, `count` or `shadow`, and removing keys from the permitted audience.

## Local AI on demand

The worker keeps the model out of memory until someone chats. `CHAT ON` has the model server load it. 15 minutes after the model last answered, the worker asks the server to unload it, and it asks once each time the service starts. A question that got no answer doesn't start the 15 minutes again.

Nothing else loads it. Every other request the worker sends, such as a chat question or the ranking of a diagnostic finding, carries `?autoload=false`, which tells the server to load nothing: it answers `model is not loaded` at once. The health check never touches a model. So if the server loses the model while the worker still counts it as loaded, for example because the kernel ended its process, the next chat question gets the line that asks for `CHAT ON`, and `CHAT ON` loads the model only if the board has the memory for a load. The worker unloads at its first 20-second tick after the 15 minutes. A `CHAT ON` that comes before that tick, up to a minute late, finds the model still loaded: it loads nothing and needs no memory for a load.

That takes a server which holds no model until a request names one, and which unloads on request. llama.cpp's `llama-server` does both when it starts with a preset file in place of a model.

```sh
llama-server --models-preset ~/.config/g3-llm/models.ini --models-max 1 --host 127.0.0.1 --port 8080
```

The section name in the preset is the model identifier the worker sends. G3 runs these settings.

```ini
version = 1

[qwen3-0.6b]
model = /home/radxa/.local/share/g3-llm/Qwen_Qwen3-0.6B-Q4_K_M.gguf
ngl = 0
c = 1024
no-repack = true
cache-ram = 128
np = 1
t = 2
tb = 2
b = 64
ub = 64
n = 48
reasoning = off
sleep-idle-seconds = 1200
```

| Setting | Why |
| --- | --- |
| `c = 1024` | The longest chat request is about 500 tokens. Each further 1,024 tokens of context cost about 110 MiB |
| `no-repack = true` | The weights stay in the file cache, which the kernel can drop and read again when memory runs short. Repacked, they are a private copy of about 370 MiB, which it can only swap out or kill the server for |
| `cache-ram = 128` | Room to park the conversations of people who chat by turns, up to 128 MiB on top of the model. With 32 MiB a second person's conversation didn't fit, and every answer took 9 to 14 seconds |
| `sleep-idle-seconds = 1200` | The server frees an idle model by itself too, 20 minutes after its last request. That is for a model someone loaded by hand, or a worker that isn't running. Keep it at 18 minutes or more, so that the worker is always the one that unloads: the worker can send a request up to 17.5 minutes after the server last worked for it, and a model the server has put to sleep is loaded again by the next request, whatever the request says |

Measured on the Station G3, which has 2 GB of memory, on 2026-12-24:

| | Always loaded, repacked, 2,048 tokens | On demand, settings above |
| --- | ---: | ---: |
| Memory the kernel can't reclaim while the model is loaded | 659 MiB | 175 MiB |
| Memory the server holds with no model loaded | not possible | 34 MiB, 21 MiB of which the kernel can't reclaim |
| Free memory with the board idle | 510 MiB | 1,070 to 1,150 MiB unloaded, about 180 MiB less loaded |
| From `CHAT ON` to a loaded model | already loaded | 6 s, or 12 s when the file comes from the card |
| Reading speed, tokens a second | 51 | 26 |
| A chat answer | 1 to 2 s | 1 to 3 s |

The memory levels in `mesh_edge/chat.py` belong to these settings. With the weights in the file cache, the kernel counts about 470 MiB of the loaded model as free memory. An answer therefore needs 576 MiB free (`MIN_FREE_MIB`), and `CHAT ON` needs 896 MiB to load the model (`MIN_FREE_MIB` plus `LOAD_MIB`: a load takes about 180 MiB, and the parked conversations up to 128 MiB more). If you run the model repacked or with a larger context, measure again and change both.

Change the server before you install this worker, and take both back together. A server that keeps its one model loaded has no unload request and takes no notice of `?autoload=false`. People see the same behavior with it, because the worker stops asking 15 minutes after the last answer and waits for `CHAT ON`, but the memory stays in use and the levels above still apply. G3's earlier command line (repacked, 2,048 tokens) left about 510 MiB free with the board idle, which is below both levels: with that server this worker refuses every `CHAT ON` as low on memory. To go back to it, also go back to a worker release from before this change, or set `MIN_FREE_MIB` to 384 and `LOAD_MIB` to 0.

`curl -s http://127.0.0.1:8080/models` lists each model as `unloaded`, `loading`, `loaded` or `sleeping`. `python3 -m mesh_edge linktest-status` shows the worker's view under `chat`: `model` is `asleep`, `waking`, `awake` or `failed`, next to counts of loads and unloads. `lost` counts the times the server said that it didn't hold a model the worker counted as loaded, or wasn't there at all. A `CHAT ON` whose request to a loaded model got no clear answer shows as `failed` and isn't counted there.

`tools/evaluate_ai.py --local-model` names the model and may load it, so its first request does. Each of its requests gives up after 6 seconds, which a load can outlast, so the first case or two can count as fallbacks while the load goes on: run it twice and keep the second result. `meshdiag_prompt.py --url` sends a prompt of about 1,700 tokens and names no model. For that tool, add a second preset section with `c = 2048` and pass `--extra '{"model": "<section name>"}' --timeout 180`: the first call loads the model and reads the whole prompt, which took 95 seconds on G3, and the tool's own limit is 60. With `--models-max 1`, loading one model unloads the other, so a run by hand ends a chat that is under way. Its next question gets the line that asks for `CHAT ON`. The worker doesn't count a model you loaded by hand. Its `CHAT ON` then checks for the memory of a load that isn't needed and can be refused as low on memory, until you unload that model with `curl -X POST -d '{"model": "<section name>"}' http://127.0.0.1:8080/models/unload` or the server's 20 minutes are over.

## Visitor reply limits

The station passes up to 24 incoming requests per visitor radio and 72 across all visitors in a rolling ten minutes. The worker counts outgoing replies separately. MeshMate defaults to three replies per radio and six shared in ten minutes, with ten per radio and 60 shared in 24 hours.

To match G3-Console’s [visitor limits](LIVE_HELP.md#other-visitor-services), run `python3 -m mesh_edge visitors status` from the active release as the service user. Record the current four reply limits for rollback. Then apply the new limits and verify the result.

```sh
python3 -m mesh_edge visitors limit all_per_day 120
python3 -m mesh_edge visitors limit per_day 40
python3 -m mesh_edge visitors limit all_per_10m 20
python3 -m mesh_edge visitors limit per_10m 12
python3 -m mesh_edge visitors status
```

These settings persist across restarts. Airtime checks still apply. The last allowed directed reply can include a wait estimate. The station sends no extra DM for a warning.

## Validate and control replies

Use the installed release for status and operator commands. The optional installed CLI names `meshmate` and `mesh-edge` accept the same arguments as `python3 -m mesh_edge`.

```sh
systemctl is-active mesh-edge
cd "$(systemctl show -p WorkingDirectory --value mesh-edge.service)"
sudo -u radxa python3 -m mesh_edge pilot status
```

On a command station also check `systemctl is-active openhop-repeater mesh-edge-archive`. Verify `connected`, the intended channels, the DM scope and the absence of stream errors. Use `sudo -u radxa python3 -m mesh_edge pilot arm` for the current process. `pilot kill` stops application transmissions and revokes boot approval. Native forwarding and protocol acknowledgements operate independently.

Use `python3 -m mesh_edge mode PASSIVE` as the service user for diagnostics only, `OFF` to stop sampling or `SHADOW` for evaluation without live replies. Changes persist. Returning to the commissioned `PILOT` or `ENABLED` mode starts disarmed. The [optional GUI](GUI.md) exposes mode controls.

## Advertise the companion

Handsets learn the companion's name and key from its advert. The operator's advert stays off until the station policy allows it. From staged source, `sudo bash deploy/live/update_commands.sh --manual-discovery on` enables it and restarts the repeater. Use `off` to remove it.

While replies are armed, run one of these from the active release as the service user.

```sh
python3 -m mesh_edge advert             # flood routed: repeaters pass it across the mesh
python3 -m mesh_edge advert --zero-hop  # direct neighbors only
```

Each advert is a single packet with no retry. It carries the companion's name and never a location. It counts against the same daily budget, 10-minute limits and airtime checks as a reply, and two adverts must be `cooldown_seconds` apart. A busy station spends nothing: the command asks again for up to 30 seconds, or for the time given with `--wait SECONDS`. If the station hears no neighboring repeater pass a flooded advert on, it sends the same packet up to two more times. The daily budget and the 10-minute limits don't count those copies.

`submitted single flood advert` means the radio took the packet. `handoff uncertain` means the advert may or may not have gone out. The debit stands and the command does not repeat it. The command exits nonzero unless an advert was submitted. The [optional GUI](GUI.md) offers the zero-hop advert as **Review discovery advert**.

## Restore on boot

Command installations use temporary systemd mounts. After a clean reboot, `sudo /opt/mesh-edge/resume-commands` restores a previously installed command release disarmed. For automatic recovery with a commissioned live link-test feed, first verify `linktest_stage` and the visitor permissions. From the active release, the following commands arm replies now and remember approval for that policy.

```sh
sudo -u radxa python3 -m mesh_edge pilot arm-at-boot
sudo install -m 0755 deploy/live/boot_commands.sh /opt/mesh-edge/boot-commands
sudo install -m 0644 deploy/mesh-edge-command-boot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mesh-edge-command-boot.service
systemctl status mesh-edge-command-boot.service --no-pager
```

Commissioning changes require fresh approval. Use `pilot kill` to revoke it and `sudo systemctl disable --now mesh-edge-command-boot.service` to stop automatic recovery.

## Rollback

**Restore the previous visitor limits before rolling back the software.** If you changed the [reply limits](#visitor-reply-limits), run the four commands again with the values you recorded and verify them with `visitors status`. Older releases can reject the higher ten-minute or daily settings on startup.

For a command upgrade, keep the release and any directory referenced by the repeater's systemd mounts. Use the exact `previous/rollback.sh` printed by the updater or found under the active release, after reviewing it. Run it with sudo during a maintenance window. It restores the predecessor disarmed and retains the database and airtime ledger. Verify status again. A rollback cannot recover previously deleted data. A predecessor from before the paired second radio had its own limits counts that radio's replies in the visitors' shared limits, so after a busy day with it, a rollback can refuse visitors until those replies are a day old.

For the standalone passive observer, `sudo systemctl disable --now mesh-edge mesh-edge-archive` stops both units. Preserve private state only as appropriate for your retention policy. Expiration needs a running worker. See [security](SECURITY.md) for handling credentials and [GUI rollback](GUI.md) for the independently installed panels.
