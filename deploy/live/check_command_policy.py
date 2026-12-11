"""Validate agreement between the commissioned station credential and application policy."""

import argparse
import hmac
import json
import os
import secrets
from pathlib import Path

from mesh_edge.config import Config


def validate_config(directory, destination=None, review_file=None, channels=(), trial_channel=None,
                    manual_discovery=None, enable_review=None, linktest_live=None, visitors=None,
                    visitor_wywo=None):
    cfg = json.loads((directory / "commands.json").read_text())
    policy = json.loads((directory / "command-policy.json").read_text())
    if (manual_discovery in ("on", "off")
            and cfg.get("allow_manual_advert") is True and policy.get("allow_manual_advert") is True
            and "manual_advert_key" not in cfg and "manual_advert_key" not in policy):
        # Allow an explicit recommission or removal of the earlier unsigned
        # capability. Ordinary upgrades must fail closed on that setting.
        cfg["allow_manual_advert"] = policy["allow_manual_advert"] = False
    config = Config(**cfg)
    if not config.live_commands or not config.operator_approved:
        raise ValueError("A commissioned full command pilot is required.")
    peer, alias = next(iter(config.users.items()))
    expected = {
        "peer": peer,
        "alias": alias,
        "station": config.pilot_companion_key,
        "name": config.pilot_companion_name,
        "channels": list(config.channels),
        "mode": "commands-v1",
    }
    token = (directory / "openhop-token").read_text().strip()
    if (
        any(policy.get(key) != value for key, value in expected.items())
        or policy.get("live_commands") is not True
        or policy.get("allow_manual_advert", False) is not config.allow_manual_advert
        or not hmac.compare_digest(policy.get("manual_advert_key") or "", config.manual_advert_key or "")
        or (config.manual_advert_key is not None and hmac.compare_digest(token, config.manual_advert_key))
        or policy.get("hold_policy", "EXPLICIT_HOLD") != config.hold_policy
        or policy.get("community_review", "") != config.community_review
        or policy.get("service_mode", "PILOT") != config.mode
        or policy.get("deployment_review", "") != config.deployment_review
        or policy.get("trial_channel") != cfg.get("trial_channel")
        or policy.get("linktest_live") != config.linktest_live
        # Who the station answers besides the approved handset. A file written before this
        # option existed has no visitor fields, which reads as off.
        or policy.get("visitors", "off") != config.visitors
        or policy.get("visitor_keys", []) != list(config.visitor_keys)
        or policy.get("visitor_review", "") != config.visitor_review
        or policy.get("visitor_wywo", False) is not config.visitor_wywo
        or not hmac.compare_digest(policy["token"], token)
    ):
        raise ValueError("The saved command configuration and station credential disagree.")
    if visitor_wywo is not None and (visitor_wywo not in ("on", "off")
                                     or any((review_file, trial_channel, manual_discovery, enable_review, linktest_live))
                                     or (visitors is None and channels)):
        raise ValueError("Use --visitor-wywo on or off alone or with --visitors.")
    if visitors is not None:
        # channels holds what follows the stage on the command line: the keys of the named
        # stage, or the review file of the open stage.
        if any((review_file, trial_channel, manual_discovery, enable_review, linktest_live)):
            raise ValueError("Use --visitors on its own.")
        keys, review = [], ""
        if visitors == "named":
            keys = list(channels)
            if not keys:
                raise ValueError("Use --visitors named KEY..., with the full key of each handset.")
        elif visitors == "open":
            if len(channels) != 1:
                raise ValueError("Use --visitors open FILE, with the dated review you wrote.")
            review = Path(channels[0]).read_text(encoding="utf-8").strip()
            if not review:
                raise ValueError("Supply a nonblank review record.")
        elif visitors not in ("off", "count", "shadow") or channels:
            raise ValueError("Use --visitors off, count or shadow on its own.")
        if visitor_wywo is None and config.visitor_wywo and visitors in ("open", "named"):
            if visitors != config.visitors or set(keys) != set(config.visitor_keys):
                raise ValueError("Changing the visitor audience with active inboxes needs --visitor-wywo on or off.")
            visitor_wywo = "on"
        for data in (cfg, policy):
            for name, value in (("visitors", visitors), ("visitor_keys", keys), ("visitor_review", review)):
                if value in ("off", [], ""):
                    data.pop(name, None)
                else:
                    data[name] = value
    if visitors is not None or visitor_wywo is not None:
        # A change of audience never silently widens private inbox access.
        # Code-only releases retain the exact previously commissioned scope.
        for data in (cfg, policy):
            if visitor_wywo == "on":
                data["visitor_wywo"] = True
            else:
                data.pop("visitor_wywo", None)
        Config(**cfg)
    elif linktest_live is not None:
        if linktest_live not in ("dm", "#bot", "off") or any((review_file, channels, trial_channel, manual_discovery, enable_review)):
            raise ValueError("Use --linktest-live dm, '#bot' or off on its own.")
        for data in (cfg, policy):
            if linktest_live == "off":
                data.pop("linktest_live", None)
            else:
                data["linktest_live"] = linktest_live
        Config(**cfg)
    elif enable_review is not None:
        if review_file is not None or channels or trial_channel is not None or manual_discovery is not None:
            raise ValueError("Use --enable-reviewed-service FILE on its own.")
        review = enable_review.read_text(encoding="utf-8").strip()
        if not review or config.mode != "PILOT":
            raise ValueError("Live ENABLED needs a commissioning pilot and a documented deployment review.")
        # The temporary one-person test challenge is a PILOT-only exception.
        # Keep the actual channel collection policy, aliases and handle fixed.
        for data in (cfg, policy):
            data.pop("trial_channel", None)
            data["deployment_review"] = review
        cfg["mode"] = policy["service_mode"] = "ENABLED"
        Config(**cfg)
    elif manual_discovery is not None:
        if (manual_discovery not in ("on", "off") or trial_channel is not None
                or review_file is not None or channels):
            raise ValueError("Use --manual-discovery on or off on its own.")
        signing_key = secrets.token_hex(32) if manual_discovery == "on" else None
        for data in (cfg, policy):
            data["allow_manual_advert"] = manual_discovery == "on"
            if signing_key:
                data["manual_advert_key"] = signing_key
            else:
                data.pop("manual_advert_key", None)
        Config(**cfg)
    elif trial_channel is not None:
        if review_file is not None or channels or trial_channel not in ("#testing", "off"):
            raise ValueError("Use --trial-channel '#testing' or --trial-channel off on its own.")
        for data in (cfg, policy):
            if trial_channel == "off":
                data.pop("trial_channel", None)
            else:
                data["trial_channel"] = trial_channel
        Config(**cfg)
    elif review_file is None:
        if channels:
            raise ValueError("Channel arguments require a review record.")
    else:
        review = review_file.read_text(encoding="utf-8").strip()
        if not review:
            raise ValueError("Supply a nonblank review record.")
        if not channels or sorted(channels) != sorted(config.channels):
            raise ValueError("The review must cover the exact commissioned channel set.")
        for data in (cfg, policy):
            data.update(hold_policy="APPROVED_MENTIONS", community_review=review)
        Config(**cfg)
    if cfg.get("visitor_wywo") and not (cfg.get("wywo") and cfg.get("channels")):
        raise ValueError("Commission WYWO and its default channels before enabling visitor inboxes.")
    if destination:
        for name, data in (("commands.json", cfg), ("command-policy.json", policy)):
            descriptor = os.open(destination / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                json.dump(data, stream)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--stage", type=Path)
    parser.add_argument("--reviewed-mentions", type=Path)
    parser.add_argument("--trial-channel", choices=("#testing", "off"))
    parser.add_argument("--manual-discovery", choices=("on", "off"))
    parser.add_argument("--enable-reviewed-service", type=Path)
    parser.add_argument("--linktest-live", choices=("dm", "#bot", "off"))
    parser.add_argument("--visitors", choices=("off", "count", "shadow", "named", "open"))
    parser.add_argument("--visitor-wywo", choices=("on", "off"))
    parser.add_argument("channels", nargs="*")
    args = parser.parse_intermixed_args()
    validate_config(args.directory, args.stage, args.reviewed_mentions, args.channels, args.trial_channel,
                    args.manual_discovery, args.enable_reviewed_service, args.linktest_live, args.visitors,
                    args.visitor_wywo)
