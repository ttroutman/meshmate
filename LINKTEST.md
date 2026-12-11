# Link tests and local chat

## Interpret a link test

Send a direct message to the companion. The reply describes what that station received. The return path may be different.

| Request | Evidence |
| --- | --- |
| `PING` | Available signal-to-noise ratio (SNR) and how the packet arrived |
| `PATH` | Incoming route, hop count and any available short repeater identifiers |
| `MULTI` | Distinct routes observed on copies of this request over six seconds |
| `HEALTH` | Current station observations such as noise and transmit activity, when available |
| `TRACE` | An availability notice when the station has no verified round-trip trace source |

**Direct** means the receiver can attribute the observed transmission to your radio. **Relayed** means the signal reading belongs to the final hop into the station. A directed packet can arrive without the earlier path attached. Missing route information cannot establish a direct link. Short path identifiers can also refer to more than one repeater.

Visitors can use PING and PATH when offered. The other tests require the approved handset. See the [DM guide](LIVE_HELP.md) for permissions and [measurement details](RF_MEASUREMENT_SEMANTICS.md) for interpretation.

## Plain questions

Try `how many hops was that?`, `is the mesh busy?` or `what is SNR?` The service chooses from measurements, fixed explanations and enabled station features. Only explicit inbox commands such as `?` and `M` retrieve stored text.

With chat off, the station can ask a local model to classify a question the rules could not place. The response still comes from code. A separate TF-IDF classifier compares topic choices in memory. Its counters are diagnostic only and cannot change replies or enable services.

## Chat with the on-board model

When enabled for the approved handset, send `CHAT ON` and try a short exchange. Send each line separately.

```text
Let's play a text adventure. I'm in an abandoned moon base. Give me 2 choices.
I pick the second option. What happens next?
```

Model replies start with `AI:`. Each reply fits a single radio message. The context holds up to eight exchanges, fewer when messages are long, and expires after ten idle minutes. Restarting the worker or sending `CHAT OFF` clears that context. Use `CHAT` to check the setting.

The reference integration calls a local model server on `127.0.0.1:8080` with model identifier `qwen3-0.6b`. Weights and a server are optional and installed separately. The model has no web search, forwarding permission or access to held messages. It can make mistakes. Use `PING` and `PATH` for measured answers even during chat.

## Offline checks

From the repository root, exercise the same routing and formatting rules with synthetic traffic.

```sh
python3 -m mesh_edge linktest-replay fixtures/linktest.jsonl --config deploy/linktest.json
python3 -m unittest tests.test_linktest_replay tests.test_chat tests.test_topic_shadow
```

The replay reports each decision, available facts, reply length and simulated transmission count. The [reference prompt](llm-linktest-brief.md) documents the optional report formatter.

## Operator scope

Use `python3 -m mesh_edge pilot status` from the active release to check the negotiated scope and arming state. The station must be commissioned for live link tests. A public `#bot` scope requires separate configuration. When enabled, users can address the bot there with `llm ping`, `llm path`, `llm multi`, `llm alive`, `llm about` or `llm help`. Both question and reply are public. Inbox contents and free-form chat stay in DMs.

See [installation](DEPLOYMENT.md) for station prerequisites and [privacy](PRIVACY.md) for the separate LinkIQ and detailed ping histories.
