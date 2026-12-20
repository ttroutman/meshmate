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

This step enables the command services and defaults to requiring `!hold` on mentions. Local AI needs a separately running model server. For subsequent code-only upgrades use `sudo bash deploy/live/update_commands.sh`. The updater checks both policy files, runs in-memory radio tests, keeps the existing database and quotas, and validates the new worker disarmed. It can keep the repeater running when the native code and policy are unchanged.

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

With local AI enabled, visitors eligible for replies in `named` or `open` can DM `CHAT ON` without individual approval or community WYWO. To check this on a guest radio, send `CHAT ON`, wait for confirmation, try [a short conversation](LINKTEST.md#chat-with-the-on-board-model) and send `CHAT OFF`. Pausing visitor service ends guest sessions.

Verify `visitors.negotiated` matches the selected audience, `visitors.wywo_negotiated` is true and `wywo_watches.synced` is true. After arming, test with a second handset using `REG`, wait for the terms, reply `YES`, then check `WYWO CHANNELS`. After a matching public mention, send `?` by DM. Use `M` for more.

For a temporary stop use `python3 -m mesh_edge visitors pause` from the active release as the service user. Use `visitors resume` to continue and `visitors status` for counts. **Decommissioning deletes affected inboxes.** This includes `--visitor-wywo off`, changing to visitor stage `off`, `count` or `shadow`, and removing keys from the permitted audience.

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

Each advert is a single transmission with no retry. It carries the companion's name and never a location. It counts against the same daily budget, 10-minute limits and airtime checks as a reply, and two adverts must be `cooldown_seconds` apart. A busy station spends nothing: the command asks again for up to 30 seconds, or for the time given with `--wait SECONDS`.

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
