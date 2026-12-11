# Contributing to MeshMate

Use Python 3.11 or newer on Linux or macOS. The standard library covers the worker, replay tools and core tests. Run the following from a checkout.

```sh
python3 -m unittest discover -s tests -q
python3 -m mesh_edge replay fixtures/station.jsonl
python3 -m mesh_edge linktest-replay fixtures/linktest.jsonl --config deploy/linktest.json
```

The fixtures use fictional keys, messages and observations. Both replays should report zero RF transmissions. For a shorter test cycle, select the modules that cover your change.

```sh
python3 -m unittest tests.test_community_wywo tests.test_visitor_inboxes
```

## Before opening a pull request

- Describe the user-visible change, which modes it affects and how you verified it.
- Include a regression test with invented inputs. Never use an actual contact list, captured packet, inbox, private key, operator token or local station configuration.
- For inbox changes, test two distinct keys, duplicate delivery, consent, expiry and deletion. For measured replies, cover direct, relayed and unknown routes.
- Keep the radio silent in ordinary tests. Use a temporary directory for builds, generated overlays and synthetic databases.
- Update the [DM guide](LIVE_HELP.md), [operator instructions](DEPLOYMENT.md) or [privacy guide](PRIVACY.md) when behavior changes.

## Optional integration checks

The four optional GUI checks use the compatible NiceGUI environment. The browser test also needs Playwright and a Chromium executable supplied through `MESH_EDGE_TEST_CHROMIUM`. See [the GUI guide](GUI.md).

For the native suite, use a Python environment containing the matching openHop packages and their dependencies. The following creates a temporary overlay and uses simulated radios. It neither installs services nor restarts a repeater.

```sh
(
    set -eu
    check_dir=$(mktemp -d)
    package=$(python3 -c 'from importlib.util import find_spec; print(next(iter(find_spec("repeater").submodule_search_locations)))')
    python3 deploy/live/prepare_overlay.py "$package" "$check_dir/overlay"
    export PYTHONPATH="$check_dir/overlay:$PWD${PYTHONPATH:+:$PYTHONPATH}"
    for suite in deploy/live/test_*.py deploy/openhop/test_*.py; do
        python3 "$suite" -q
    done
)
```

The overlay builder checks file hashes for the supported versions. If the upstream source differs, review the changes before updating the compatibility patches. Keep third-party notices with upstream code.

For security issues, follow [private reporting](SECURITY.md).
