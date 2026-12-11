# Evaluating MeshMate offline

Run the [evaluator](tools/evaluate.py) from the repository root with Python 3.11 or newer.

```sh
python3 tools/evaluate.py
```

The evaluator reads [labeled examples](fixtures/evaluation.json), creates fresh in-memory databases and exercises the command dispatcher, collection policy and diagnostics. It uses synthetic events throughout. No radio, network connection, model or station credentials are needed.

The JSON report lists disagreements and five acceptance checks. The process exits with a nonzero status if any check fails. **A passing run can include missed mentions.** The WYWO score checks precision and correct addressing. Recall is reported separately.

## While You Were Out

The 35 examples cover one or more addressees, a sender veto, private or unwatched channels, duplicate receptions, Unicode and control words inside quotes or URLs. Each label identifies one intended recipient or says to save nothing. The evaluator checks each stored row against the recipient, channel, original text and unverified sender label.

| Outcome on the supplied examples | Count |
|---|---:|
| Saved for the intended recipient | 13 |
| Saved in error | 0 |
| Missed intended replies | 2 |
| Correctly excluded | 20 |
| Saved in the wrong inbox | 0 |

Precision is 13/13 and recall is 13/15, or 86.7%. In both missed cases the mention appeared after other text. The parser expects a single leading `@[Name]`. This fixture uses the explicit `!hold` policy. Community sign-up, duplicate contact names, private retrieval and deletion have additional tests.

```sh
python3 -m unittest tests.test_community_wywo tests.test_visitor_inboxes
```

A separate boundary check exercises a long channel name and sender label. It reconstructs a Unicode reply across 12 pages of at most 120 UTF-8 bytes each. It also checks that `LINK OFF` preserves held messages and `CLEAR` preserves independent link consent.

## LinkIQ

The supplied examples produce 5 direct, 6 relayed, 13 unknown and 2 ignored outcomes. All 26 match their labels. The evaluator checks for erroneous attribution of a relay's signal to the originating handset and for unsupported measurements. The cases include absent signal values, conflicting hop counts, unverified senders and mismatched physical reception IDs. See [How MeshMate interprets a radio reading](RF_MEASUREMENT_SEMANTICS.md).

## MeshDiag

Each of eight traces spans 101 simulated minutes. For statistical findings, the evaluator compares baseline and observed values with the injected change and allowed variation. It also checks source, metric, coverage, sample count and evidence. Times below are minutes elapsed since each injection.

| Injected event | First potential finding | First expected severity |
|---|---:|---|
| Noise floor rises by 10 dB | 5 min | Persistent at 15 min |
| Direct SNR falls by 8 dB | 3 min | Persistent at 13 min |
| Queue grows by eight packets | 4 min | Persistent at 14 min |
| Modem reports a disconnect | — | Confirmed on the same observation |

The four controls cover normal variation, one signal outlier, a two-minute queue spike and a sparse baseline. None of 32 control checks produces a finding. The sparse trace finishes with insufficient data. [MeshDiag](DIAGNOSTICS.md) explains why coverage matters.

## Limits of the results

These numbers describe only the supplied cases. They cannot estimate real-world delivery rates, how often people miss a reply or the causes of interference. For a field comparison, use independently labeled examples with consent, account for missed receptions and report the number of attempts, acknowledgements and minutes observed. Compare periods with similar traffic and hardware settings.
