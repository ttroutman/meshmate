"""Print an `snr_reference` block for a receiver profile, and what LINK will then say. Writes nothing.

    python -m tools.snr_reference sx1262:sf7:bw62500:cr5
    python -m tools.snr_reference sx1262:sf7:bw62500:cr5 --uncertainty 2 --fair 5 --strong 12

The profile is the label the station writes on each reading. Pilot status (`rx_profile`)
and the admin page show the one in use. The reference figure is the LoRa demodulator SNR
limit for the label's spreading factor: -2.5 dB at SF5 and 2.5 dB lower for each step,
down to -20 dB at SF12. That is the table in the Semtech SX126x data sheet, and the
pinned openHop Core driver carries the same one as SF_DEMOD_SNR_LIMIT_DB. It is a typical
value for the chip, not a measurement of this receiver, which is what the uncertainty is
for. Pass --reference-db to use a bench figure instead.

Paste the block into the worker configuration (`/etc/mesh-edge/commands.json` on the G3)
and restart the worker. RF_MEASUREMENT_SEMANTICS.md describes each field.
"""

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mesh_edge.config import Config
from mesh_edge.linkiq import Observation, assess, margin

LABEL = re.compile(r"sx1262:sf(?P<sf>[5-9]|1[0-2]):bw(?P<bw>[1-9]\d{3,6}):cr(?P<cr>[5-8])")
SOURCE = "Semtech SX126x data sheet, LoRa demodulator SNR limit for SF{sf} (typical, not measured here)"


def limit(sf):
    """The demodulator SNR limit for a spreading factor, in dB."""
    return -7.5 - 2.5 * (sf - 7)


def reference(profile, uncertainty=1.0, fair=5.0, strong=10.0, reference_db=None, source=None):
    """The block for one profile. Raises ValueError for a label or figures the worker would refuse."""
    found = LABEL.fullmatch(profile)
    if not found:
        raise ValueError("the profile must look like sx1262:sf7:bw62500:cr5 (SF 5 to 12, CR 5 to 8)")
    sf = int(found["sf"])
    if reference_db is not None and source is None:
        raise ValueError("a figure of your own needs --source saying where it comes from")
    block = dict(
        profile=profile,
        source=source or SOURCE.format(sf=sf),
        reference_db=limit(sf) if reference_db is None else reference_db,
        uncertainty_db=uncertainty,
        moderate_db=fair,
        comfortable_db=strong,
    )
    Config(snr_reference=block)  # the worker's own check: it refuses what this refuses
    return block


def bands(block):
    """(lowest SNR, highest SNR, word) for each run of readings that get the same word, weakest first.

    Read from the code that grades a live reading, a quarter of a dB at a time, so this
    is what replies will say and not a second opinion.
    """
    words = {"comfortable": "strong", "moderate": "fair", "marginal": "weak", "uncertain": None}
    runs = []
    for step in range(-100, 81):
        snr = step / 4
        word = words[margin(Observation("direct", 0, snr, None, block["profile"]), block)[1]]
        if runs and runs[-1][2] == word:
            runs[-1][1] = snr
        else:
            runs.append([snr, snr, word])
    return [tuple(run) for run in runs]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Print an snr_reference block for a receiver profile.")
    parser.add_argument("profile", help="for example sx1262:sf7:bw62500:cr5")
    parser.add_argument("--uncertainty", type=float, default=1.0, metavar="DB",
                        help="how far the reference and one reading can be off (default 1)")
    parser.add_argument("--fair", type=float, default=5.0, metavar="DB",
                        help="margin above the reference where a link counts as fair (default 5)")
    parser.add_argument("--strong", type=float, default=10.0, metavar="DB",
                        help="margin where it counts as strong (default 10)")
    parser.add_argument("--reference-db", type=float, default=None, metavar="DB",
                        help="a measured figure for this receiver, in place of the data-sheet one")
    parser.add_argument("--source", default=None, help="where a figure of your own comes from")
    args = parser.parse_args(argv)
    try:
        block = reference(args.profile, args.uncertainty, args.fair, args.strong, args.reference_db, args.source)
    except ValueError as error:
        parser.error(str(error))
    print('Add this to the worker configuration, next to the other settings:\n')
    print('"snr_reference": ' + json.dumps(block, indent=2))
    print("\nWith it, a direct reading is graded like this:\n")
    runs = bands(block)
    for index, (low, high, word) in enumerate(runs):
        if index == 0:
            span = f"below {runs[1][0]:+.2f} dB"
        elif index == len(runs) - 1:
            span = f"{low:+.2f} dB and above"
        else:
            span = f"{low:+.2f} to {high:+.2f} dB"
        print(f"  SNR {span:<22} {word or 'no word, margin only (too close to a threshold to call)'}")
    print("\nFor example:\n")
    for snr in (12.0, 0.0, -5.0, -9.0):
        print("  " + assess("LINK", Observation("direct", 0, snr, None, block["profile"]), block))
    print("\nReplies over repeaters or a saved path are never graded. A reading whose profile label")
    print("differs from the one above is not graded either, so change this block when the radio's")
    print("settings change.")


if __name__ == "__main__":
    main()
