"""Station operator policy. The authenticated HELP pilot requires a separate explicit opt-in."""

import json
import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

# People the station has not approved ("visitors"). See LIVE_HELP.md and mesh_edge/visitors.py.
# The stages, in the order an operator would walk them:
#   off     a direct message from any other key is dropped, as before
#   count   the station counts such messages: a number, no key, no text, no reply
#   shadow  the worker works out what it would reply and sends nothing
#   named   the keys listed in visitor_keys are answered, everyone else stays in shadow
#   open    any contact is answered, and a review record says who was asked
VISITOR_STAGES = ("off", "count", "shadow", "named", "open")
# Each limit: (default, lowest, highest). An operator can change them while the service
# runs, within these bounds. The highest is twice the default, so no setting lets visitors
# take more than a small share of the repeater's transmit time. Zero welcomes switches
# the welcome off.
VISITOR_LIMITS = {
    "per_10m": (3, 1, 6),              # replies to one visitor in ten minutes
    "per_day": (10, 1, 20),            # replies to one visitor in a day
    "all_per_10m": (6, 1, 12),         # replies to all visitors together in ten minutes
    "all_per_day": (60, 1, 120),       # replies to all visitors together in a day
    "new_per_hour": (10, 1, 20),       # keys answered for the first time, in an hour
    "new_per_day": (30, 1, 60),        # and in a day
    "welcomes_per_hour": (2, 0, 4),    # welcomes and tours started, in an hour
    "welcomes_per_day": (6, 0, 12),    # and in a day
}


@dataclass
class Config:
    mode: str = "PASSIVE"
    meshdiag: bool = True
    linkiq: bool = False
    wywo: bool = False
    ai: bool = False
    model_id: str = "qwen3-0.6b"
    users: dict = field(default_factory=dict)
    channels: tuple = ()
    trial_channel: str | None = None
    hold_policy: str = "EXPLICIT_HOLD"
    retention_hours: int = 24
    link_hours: int = 24
    persistence_windows: int = 3
    marker_days: int = 365
    interval: int = 20
    busy_tx_pct: float = 5.0
    airtime_budget_ms: int = 30000
    cooldown_seconds: int = 60
    user_per_10m: int = 3
    global_per_10m: int = 6
    global_per_day: int = 24
    live_help: bool = False
    live_commands: bool = False
    linktest_live: str | None = None
    allow_manual_advert: bool = False
    manual_advert_key: str | None = field(default=None, repr=False)
    pilot_companion_name: str = ""
    pilot_companion_key: str = ""
    community_review: str = ""
    deployment_review: str = ""
    operator_approved: bool = False
    snr_reference: dict | None = None
    dm_cooldown_seconds: int | None = None
    visitors: str = "off"
    visitor_keys: tuple = ()
    visitor_review: str = ""
    visitor_limits: dict | None = None
    visitor_wywo: bool = False

    @property
    def effective_dm_cooldown(self):
        return self.cooldown_seconds if self.dm_cooldown_seconds is None else self.dm_cooldown_seconds

    def visitor_limit(self, name):
        """One visitor limit: the operator's value, or the default."""
        return (self.visitor_limits or {}).get(name, VISITOR_LIMITS[name][0])

    def __post_init__(self):
        if not isinstance(self.community_review, str) or not isinstance(self.deployment_review, str):
            raise ValueError("review records must be text")
        if self.mode not in {"OFF", "PASSIVE", "SHADOW", "PILOT", "ENABLED"}:
            raise ValueError("unknown mode")
        if not isinstance(self.model_id, str) or not re.fullmatch(r"[\w./:-]{1,128}", self.model_id):
            raise ValueError("invalid local model identifier")
        for name in (
            "meshdiag",
            "linkiq",
            "wywo",
            "ai",
            "operator_approved",
            "live_help",
            "live_commands",
            "allow_manual_advert",
            "visitor_wywo",
        ):
            if type(getattr(self, name)) is not bool:
                raise ValueError(name)
        for name, low, high in (
            ("retention_hours", 1, 72),
            ("link_hours", 1, 168),
            ("interval", 10, 30),
            ("marker_days", 1, 3650),
            ("persistence_windows", 2, 12),
            ("airtime_budget_ms", 1, 86400000),
            ("cooldown_seconds", 0, 86400),
            ("user_per_10m", 1, 30),
            ("global_per_10m", 1, 30),
            ("global_per_day", 1, 4320),
        ):
            val = getattr(self, name)
            if type(val) is not int or not low <= val <= high:
                raise ValueError(name)
        if self.dm_cooldown_seconds is not None and (
            type(self.dm_cooldown_seconds) is not int or not 0 <= self.dm_cooldown_seconds <= 86400
        ):
            raise ValueError("dm_cooldown_seconds")
        if type(self.busy_tx_pct) not in (int, float) or not 0 < self.busy_tx_pct <= 100:
            raise ValueError("busy_tx_pct")
        if not isinstance(self.users, dict) or any(
            not re.fullmatch(r"[0-9a-f]{64}", key)
            or not isinstance(alias, str)
            or not re.fullmatch(r"[\w .-]{1,24}", alias)
            or alias != alias.strip()
            for key, alias in self.users.items()
        ):
            raise ValueError("users require full lowercase keys and approved aliases")
        if len({v.casefold() for v in self.users.values()}) != len(self.users):
            raise ValueError("ambiguous alias")
        if self.live_commands and not self.live_help:
            raise ValueError("live commands require the explicitly armed pilot transport")
        if self.linktest_live not in (None, "dm", "#bot") or (self.linktest_live and not self.live_commands):
            raise ValueError("live link tests require the commissioned command transport")
        if self.allow_manual_advert and not self.live_commands:
            raise ValueError("manual discovery requires a commissioned command transport")
        if self.allow_manual_advert:
            if (not isinstance(self.manual_advert_key, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", self.manual_advert_key)
                    or self.manual_advert_key in self.users
                    or self.manual_advert_key == self.pilot_companion_key):
                raise ValueError("manual discovery requires a separate commissioning key")
        elif self.manual_advert_key is not None:
            raise ValueError("disabled manual discovery cannot retain a signing key")
        if not isinstance(self.channels, (tuple, list)) or any(
            not isinstance(c, str)
            or not (
                (self.live_commands and c == "Public")
                or (
                    re.fullmatch(r"#[\w-]{1,24}", c)
                    and (c.casefold() != "#public" or self.live_commands)
                )
            )
            for c in self.channels
        ):
            raise ValueError("channels require explicitly approved public channels")
        if len(set(self.channels)) != len(self.channels):
            raise ValueError("duplicate approved channel")
        if self.trial_channel is not None and (
            self.trial_channel != "#testing" or not self.live_commands
            or self.mode != "PILOT" or self.trial_channel in self.channels
        ):
            raise ValueError("channel trials require the separate #testing one-handset pilot")
        if (self.mode == "PILOT" or self.live_help) and (
            len(self.users) > 10 or len(self.channels) > (4 if self.live_commands else 1)
        ):
            raise ValueError("pilot participant/channel limit")
        if self.live_help and (
            self.mode not in {"PILOT", "ENABLED"}
            or not self.operator_approved
            or len(self.users) != 1
            or not isinstance(self.pilot_companion_name, str)
            or not re.fullmatch(r"[\w .-]{1,32}", self.pilot_companion_name)
            or not isinstance(self.pilot_companion_key, str)
            or not re.fullmatch(r"[0-9a-f]{64}", self.pilot_companion_key)
            or self.pilot_companion_key in self.users
        ):
            raise ValueError(
                "live service requires a named companion, one approved full key and commissioning approval"
            )
        if self.mode == "ENABLED" and not (
            self.operator_approved and (self.deployment_review.strip() or self.community_review.strip())
        ):
            raise ValueError("operator approval and community review required")
        if self.mode == "ENABLED" and self.live_help and not (
            self.live_commands and self.deployment_review.strip()
        ):
            raise ValueError("live ENABLED requires explicit full-service deployment review")
        if self.hold_policy not in {"EXPLICIT_HOLD", "APPROVED_MENTIONS", "DISABLED"}:
            raise ValueError("hold_policy")
        if self.hold_policy == "APPROVED_MENTIONS":
            if not self.community_review.strip():
                raise ValueError("automatic mention collection requires documented community review")
            if self.mode == "PILOT" and not self.live_commands:
                raise ValueError("reviewed mentions require the approved one-user command pilot")
        self._check_visitors()
        if self.snr_reference is not None:
            r = self.snr_reference
            if not isinstance(r, dict) or any(
                not isinstance(r.get(k), str) or not r[k].strip() for k in ("profile", "source")
            ):
                raise ValueError("SNR reference provenance")
            if any(
                type(r.get(k)) not in (int, float) or not math.isfinite(r[k])
                for k in (
                    "reference_db",
                    "uncertainty_db",
                    "comfortable_db",
                    "moderate_db",
                )
            ):
                raise ValueError("invalid SNR reference")
            if r["uncertainty_db"] < 0 or r["comfortable_db"] <= r["moderate_db"]:
                raise ValueError("invalid SNR categories")

    def _check_visitors(self):
        stage, keys, limits = self.visitors, self.visitor_keys, self.visitor_limits
        if stage not in VISITOR_STAGES:
            raise ValueError("visitors")
        # Commissioning permits this service. The ordinary runtime WYWO switch
        # can still stop it without changing the station's permissions.
        if self.visitor_wywo and (stage not in ("named", "open") or self.hold_policy == "DISABLED"):
            raise ValueError("visitor WYWO requires named or open visitors and public mention collection")
        if not isinstance(self.visitor_review, str):
            raise ValueError("review records must be text")
        if not isinstance(keys, (tuple, list)) or any(
                not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key) for key in keys):
            raise ValueError("visitor keys must be full lowercase keys")
        if limits is not None and (not isinstance(limits, dict) or any(
                name not in VISITOR_LIMITS or type(value) is not int
                or not VISITOR_LIMITS[name][1] <= value <= VISITOR_LIMITS[name][2]
                for name, value in limits.items())):
            raise ValueError("visitor_limits")
        if stage != "off" and not (self.live_commands and self.mode in {"PILOT", "ENABLED"}):
            raise ValueError("visitors require the commissioned command transport")
        if stage in ("shadow", "named", "open") and self.linktest_live not in ("dm", "#bot"):
            # A visitor's PING is answered from the reception of that message, which the
            # station hands over only where live link tests are commissioned.
            raise ValueError("visitor replies require live link tests")
        if stage == "named":
            if (not 1 <= len(keys) <= 4 or len(set(keys)) != len(keys)
                    or any(key in self.users or key == self.pilot_companion_key for key in keys)):
                raise ValueError("named visitors need one to four other full keys")
        elif keys:
            raise ValueError("visitor keys belong to the named stage")
        if stage == "open":
            if not self.visitor_review.strip():
                raise ValueError("open visitors require a documented community review")
        elif self.visitor_review:
            raise ValueError("a visitor review belongs to the open stage")

    @classmethod
    def load(cls, path=None):
        return cls(**json.loads(Path(path).read_text())) if path else cls()

    def updated(self, changes):
        return Config(**(asdict(self) | changes))
