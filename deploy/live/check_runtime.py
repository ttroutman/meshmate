"""Check either the commissioned stream or an intentionally offline operating mode."""

import argparse
import json
import sys
from pathlib import Path


def ready(status, *, disarmed=False, policy=None, linktest_shadow=False):
    if not isinstance(status, dict):
        return False
    # Earlier releases only reported connected/armed. An offline state needs
    # an explicit mode and kill status from a runtime-mode-aware service.
    mode = status.get("mode", "PILOT")
    if mode in {"OFF", "PASSIVE", "SHADOW"}:
        return status.get("enabled") is False and status.get("killed") is True
    if mode not in {"PILOT", "ENABLED"} or status.get("connected") is not True:
        return False
    if disarmed and status.get("armed") is not False:
        return False
    if linktest_shadow:
        if policy and policy.get("linktest_live") in ("dm", "#bot"):
            if not status.get("linktest_live_negotiated") or status.get("linktest_live_error"):
                return False
        elif (status.get("linktest_shadow_negotiated") is not True
              or status.get("linktest_shadow_error") is not None):
            return False
    if policy is not None and policy.get("visitors", "off") != "off":
        # The station and the worker must have agreed on the commissioned visitor stage.
        visitors = status.get("visitors")
        if (not isinstance(visitors, dict) or visitors.get("negotiated") != policy["visitors"]
                or visitors.get("wywo_negotiated", False) is not policy.get("visitor_wywo", False)
                or visitors.get("error")):
            return False
        if policy.get("visitor_wywo"):
            watches = status.get("wywo_watches")
            if (not isinstance(watches, dict) or watches.get("negotiated") is not True
                    or watches.get("synced") is not True):
                return False
    return policy is None or (
        policy.get("mode", "PILOT") == mode
        and policy.get("trial_channel") == status.get("verified_trial_channel")
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disarmed", action="store_true")
    parser.add_argument("--linktest-shadow", action="store_true")
    parser.add_argument("--policy", type=Path)
    args = parser.parse_args()
    try:
        commissioning = json.loads(args.policy.read_text()) if args.policy else None
        ok = ready(json.load(sys.stdin), disarmed=args.disarmed, policy=commissioning,
                   linktest_shadow=args.linktest_shadow)
    except (OSError, ValueError, TypeError):
        ok = False
    sys.exit(0 if ok else 1)
