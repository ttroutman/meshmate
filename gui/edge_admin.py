"""Private, client-scoped panels for the station's existing NiceGUI process."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import stat
import time
from pathlib import Path

SECTIONS = {
    "overview": "Overview",
    "wywo": "WYWO",
    "meshdiag": "MeshDiag",
    "linkiq": "LinkIQ",
    "experiments": "Experiments",
    "resources": "AI and resources",
    "privacy": "Privacy and RF controls",
}
MAX_REPLY = 1024 * 1024


class AccessDenied(Exception):
    """The operator must unlock this browser client."""


class ServiceError(Exception):
    """Displayable failure without request bodies, keys, or host paths."""


def token_digest(token_file):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(token_file, flags), "rb") as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_size > 256
        ):
            raise AccessDenied
        value = handle.read(257).strip()
    if len(value) < 32 or len(value) > 256:
        raise AccessDenied
    return hashlib.sha256(value).digest()


class Operator:
    """One instance per NiceGUI page. Never stored in browser or shared app state."""

    def __init__(self, token_file, socket_path, clock=time.monotonic):
        self.token_file = token_file
        self.socket_path = socket_path
        self.clock = clock
        self.lock()

    def lock(self):
        self.digest = None
        self.until = 0

    def unlock(self, token):
        self.lock()
        if not isinstance(token, str) or not 32 <= len(token) <= 256:
            return False
        try:
            expected = token_digest(self.token_file)
        except (OSError, AccessDenied):
            return False
        if hmac.compare_digest(hashlib.sha256(token.encode()).digest(), expected):
            self.digest = expected
            self.until = self.clock() + 600
            return True
        return False

    def authorize(self, touch=False):
        if self.digest and self.clock() < self.until:
            try:
                if hmac.compare_digest(self.digest, token_digest(self.token_file)):
                    if touch:
                        self.until = self.clock() + 600
                    return
            except (OSError, AccessDenied):
                pass
        self.lock()
        raise AccessDenied

    def request(self, op, **args):
        self.authorize(touch=True)
        request = json.dumps({"op": op, "args": args}, allow_nan=False).encode() + b"\n"
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(3)
                client.connect(self.socket_path)
                client.sendall(request)
                with client.makefile("rb") as stream:
                    line = stream.readline(MAX_REPLY + 1)
            if len(line) > MAX_REPLY or not line.endswith(b"\n"):
                raise ValueError
            data = json.loads(line)
            if not isinstance(data, dict) or data.get("ok") is not True or "result" not in data:
                raise ServiceError("The edge service declined this request.")
            return data["result"]
        except (OSError, ValueError, RecursionError) as exc:
            raise ServiceError(
                "The edge service is unavailable or returned an incomplete response."
            ) from exc


def fmt(value):
    if value is None:
        return "Unavailable"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        return f"{value:,.3f}".rstrip("0").rstrip(".")
    if isinstance(value, (list, tuple)):
        return ", ".join(fmt(item) for item in value) or "None"
    return str(value)


def heading(key):
    return key.replace("_", " ").capitalize()


def fields(ui, values):
    if not isinstance(values, dict):
        ui.label(fmt(values))
        return
    for name, value in values.items():
        if isinstance(value, dict):
            with ui.expansion(heading(name)).classes("w-full"):
                fields(ui, value)
        elif isinstance(value, list) and any(isinstance(v, dict) for v in value):
            with ui.expansion(f"{heading(name)} ({len(value)})").classes("w-full"):
                for item in value:
                    fields(ui, item)
                    ui.separator()
        else:
            value_row(ui, heading(name), value)


def value_row(ui, label, value):
    with ui.row().classes("w-full justify-between gap-3"):
        ui.label(label)
        ui.label(fmt(value)).classes("text-right")


def wywo_ui(ui, summary):
    privacy = summary.get("privacy") or {}
    counts = summary.get("wywo") or {}
    value_row(ui, "Collection enabled", (summary.get("features") or {}).get("wywo"))
    policies = {
        "EXPLICIT_HOLD": "A sender must address @[Name] and include !hold.",
        "APPROVED_MENTIONS": "A sender can address @[Name] without !hold after the recipient confirms automatic mentions.",
        "DISABLED": "Collection disabled",
    }
    value_row(ui, "Collection rule", policies.get(privacy.get("hold_policy")))
    value_row(ui, "Approved public channels", privacy.get("channels"))
    value_row(ui, "Maximum retention (hours)", privacy.get("retention_hours"))
    if privacy.get("hold_policy") in ("EXPLICIT_HOLD", "APPROVED_MENTIONS"):
        ui.label(
            "Recipients register by DM with REG then YES. A sender can add !nohold to exclude a reply."
        )
    if trial := privacy.get("trial_channel"):
        with ui.expansion("One-post handset trial").classes("w-full"):
            pilot = (summary.get("transport") or {}).get("help_pilot") or {}
            value_row(ui, "Trial channel", trial)
            value_row(ui, "Verified on the current companion", pilot.get("verified_trial_channel") == trial)
            ui.label(
                f"DM WYWO TEST {trial} to the service contact. Post the exact addressed text it returns "
                f"in {trial} within ten minutes, then DM ? to retrieve it. "
                "Only that single matching post is eligible. It expires after 15 minutes."
            )
    for key, label in (
        ("registrations", "Registered recipients"),
        ("held", "Retained replies"),
        ("oldest_held_hours", "Oldest retained reply (hours)"),
        ("expired", "Expired replies"),
    ):
        value_row(ui, label, counts.get(key))
    rf = summary.get("rf") or {}
    fields(
        ui,
        {
            "Shared service delivery outcomes": rf.get("outcomes"),
            "Shared service suppressions": rf.get("suppressed"),
        },
    )


def linkiq_ui(ui, summary):
    data = summary.get("linkiq") or {}
    counts = data.get("link_counts") or {}
    value_row(ui, "Participants with link history enabled", data.get("link_opt_ins"))
    value_row(
        ui,
        "Maximum history window (hours)",
        (summary.get("privacy") or {}).get("link_hours"),
    )
    ui.label("Correlated receptions from opted-in participants").classes("text-h6")
    for key, label in (
        ("direct", "Direct receptions"),
        ("relayed", "Relayed receptions"),
        ("unknown", "Receptions with unknown route"),
    ):
        value_row(ui, label, counts.get(key))
    ui.label(
        "Direct RX measures the sender at this G3. Relayed RX measures the final hop. "
        "An unknown route leaves the sender’s direct signal unknown."
    )
    bins = data.get("link_distributions")
    if isinstance(bins, list):
        labels = {
            "snr": "Direct SNR (dB)",
            "rssi": "Direct RSSI (dBm)",
            "hops": "Observed hop count",
        }
        rows = [
            {
                "id": i,
                "metric": labels[item["metric"]],
                "bin": item["bin"],
                "samples": item["n"],
            }
            for i, item in enumerate(bins)
            if item["metric"] in labels
        ]
        if rows:
            table(
                ui,
                rows,
                {"metric": "Measurement", "bin": "Bin", "samples": "Samples"},
                "id",
            )
        else:
            ui.label("No retained signal or hop-count samples.")
        ack = {item["bin"]: item["n"] for item in bins if item["metric"] == "ack"}
        attempts = sum(ack.values())
        value_row(
            ui,
            "Acknowledged service transmissions",
            f"{ack.get(1, 0)} of {attempts} settled attempts"
            if attempts
            else "No settled attempts",
        )
    else:
        ui.label("Signal distributions and service ACK outcomes unavailable.")
    reference = data.get("snr_reference")
    if isinstance(reference, dict):
        with ui.expansion("SNR reference").classes("w-full"):
            fields(ui, reference)
    else:
        value_row(ui, "SNR reference", reference)
    # A grade needs a reference whose profile is exactly this label.
    profile = data.get("rx_profile")
    value_row(ui, "Receiver profile on the latest request", profile or "None reported yet")
    if profile and isinstance(reference, dict) and reference.get("profile") != profile:
        ui.label("The SNR reference names a different profile, so replies carry no grade.")
    if profile and not isinstance(reference, dict):
        ui.label("No SNR reference is set, so replies give the SNR without calling it strong, fair or weak. "
                 f"Run python -m tools.snr_reference {profile} to print the block for this profile and the "
                 "replies it would give.")
    with ui.expansion("How to read a LINK reply").classes("w-full"):
        value_row(ui, "I hear you directly", "The request was heard directly at this station. How the handset hears the station is untested. A grade (strong, fair, weak) appears only when an SNR reference is commissioned.")
        value_row(ui, "Your message came through N repeaters", "RSSI and SNR describe the last transmitter heard here. The handset’s direct signal is unknown.")
        value_row(ui, "I can't tell if I heard you or a repeater", "The DM used a saved path, so the observation cannot establish the handset’s signal at this station. Reset Path in the handset app makes the next DM a flood, which can.")
        ui.label("Participants can DM LINK ON and confirm with YES for personal history, LINK HIST for their summary, and LINK OFF to erase it.")


def render(section="overview"):
    from nicegui import ui

    if section not in SECTIONS:
        section = "overview"
    client = ui.context.client
    operator = Operator(
        os.getenv("MESH_EDGE_GUI_TOKEN_FILE", Path.home() / ".config/mesh-edge/operator-token"),
        os.getenv("MESH_EDGE_SOCKET", "/run/mesh-edge/admin.sock"),
    )
    generation = 0
    active = section
    ui.dark_mode(True)
    with ui.column().classes("w-full max-w-5xl mx-auto px-5 py-4"):
        ui.link("MeshCore dashboard", "/")
        ui.label("Edge Intelligence").classes("text-h4")
        container = ui.column().classes("w-full")

    def login():
        nonlocal generation
        generation += 1
        operator.lock()
        container.clear()
        with container:
            entry = ui.input("Operator token", password=True).props(
                "autocomplete=off maxlength=256"
            )
            message = ui.label("")

            async def unlock():
                token = entry.value
                entry.set_value("")
                if not operator.unlock(token):
                    message.set_text("Access denied. Check the operator token.")
                    return
                await show(active)

            entry.on("keydown.enter", unlock)
            ui.button("Unlock", on_click=unlock)

    async def call(op, **args):
        version = generation
        try:
            result = await asyncio.to_thread(operator.request, op, **args)
            if version == generation:
                operator.authorize()
                return result
        except AccessDenied:
            login()
        except ServiceError as exc:
            ui.notify(str(exc), type="negative")
        return None

    def export(name, data):
        try:
            operator.authorize(touch=True)
            download(ui, name, data)
        except AccessDenied:
            login()

    def check_expiry():
        if operator.digest is not None:
            try:
                operator.authorize()
            except AccessDenied:
                login()

    def button(label, fn):
        return ui.button(label, on_click=fn).props("outline no-caps")

    async def show(selected):
        nonlocal active, generation
        active = selected
        generation += 1
        version = generation
        container.clear()
        with container:
            with ui.row().classes("w-full items-center gap-2"):
                for key, label in SECTIONS.items():

                    async def select(k=key):
                        await show(k)

                    button(label, select).props(
                        "color=primary" if key == selected else "color=grey"
                    )
                button("Lock", login)
            with ui.row().classes("items-center"):
                ui.label(SECTIONS[selected]).classes("text-h5")

                async def refresh():
                    await show(selected)

                button("Refresh", refresh)
            body = ui.column().classes("w-full")
        summary = await call("status")
        if version != generation or not isinstance(summary, dict):
            return
        with body:

            async def kill():
                if await call("kill") is not None:
                    await show(selected)

            if selected == "overview":
                rf, resources = summary.get("rf", {}), summary.get("resources", {})
                diag = summary.get("diagnostics") or {}
                transport = summary.get("transport") or {}
                repeater = (transport.get("station_services") or {}).get("openhop-repeater.service") or {}
                ui.button("Stop edge transmissions", on_click=kill, color="negative")
                with ui.row().classes("w-full gap-3"):
                    for label, value in [
                        ("Service mode", summary.get("mode")),
                        ("Repeater service", repeater.get("state")),
                        ("Live attempts in 24 hours", rf.get("live_responses_24h")),
                        ("Estimated local application TX in 24 hours (ms)", rf.get("day_estimated_live_ms")),
                        ("Measured local application TX in 24 hours (ms)", rf.get("actual_edge_tx_ms")),
                        ("Available RAM (MiB)", resources.get("mem_available_mib")),
                        ("CPU temperature (°C)", resources.get("cpu_temp_c")),
                    ]:
                        with ui.card():
                            ui.label(label)
                            ui.label(fmt(value)).classes("text-h5")
                fields(
                    ui,
                    {
                        "Enabled features": summary.get("features"),
                        "Transport": summary.get("transport"),
                        "Measurement sources": summary.get("availability"),
                        "Diagnostics": diag.get("status"),
                        "AI enabled": resources.get("ai_enabled"),
                    },
                )
                findings(ui, diag.get("findings", []))
            elif selected == "meshdiag":
                diagnostics_ui(ui, summary.get("diagnostics") or {}, call, export)
            elif selected == "wywo":
                wywo_ui(ui, summary)
            elif selected == "linkiq":
                linkiq_ui(ui, summary)
            elif selected == "resources":
                resources_ui(ui, summary.get("resources") or {}, (summary.get("diagnostics") or {}).get("findings") or [])
            elif selected == "experiments":
                await experiments_ui(ui, call, export)
            else:
                ui.button("Stop edge transmissions", on_click=kill, color="negative")
                controls_ui(ui, summary, call, refresh)

    login()
    client.on_disconnect(login)
    ui.timer(15, check_expiry)


def findings(ui, entries):
    if not entries:
        ui.label("No current findings.")
        return
    for item in entries:
        panel = ui.expansion(
            f"{item.get('severity', '')} · {item.get('finding_id', 'Finding')}"
        ).classes("w-full")
        with panel:
            details = ui.column().classes("w-full")

        def toggle(event, target=details, finding=item):
            target.clear()
            if event.value:
                with target:
                    fields(
                        ui,
                        {
                            k: utc_time(v)
                            if k in ("first_observed", "last_observed")
                            and isinstance(v, (float, int))
                            else v
                            for k, v in finding.items()
                        },
                    )

        panel.on_value_change(toggle)


def resources_ui(ui, resources, entries):
    unit = resources.get("model_unit") or {}
    for label, value in (
        ("Model", resources.get("model")),
        ("Local model service", unit.get("state")),
        ("Model HTTP health check", {True: "Healthy", False: "Failed"}.get(resources.get("model_available"))),
        ("Model service memory (MiB)", unit.get("cgroup_memory_mib")),
        ("Edge inference enabled", resources.get("ai_enabled")),
        ("Resource guard", resources.get("resource_guard")),
        ("Missing guard measurements", resources.get("missing_inference_guards")),
        ("Running inference", resources.get("inference_active")),
        ("Queued jobs", resources.get("queue_depth")),
        ("Skipped jobs", resources.get("skipped")),
        ("Last inference latency (s)", resources.get("latency_seconds")),
        ("Deterministic fallback available", resources.get("deterministic_fallback")),
        ("Available RAM (MiB)", resources.get("mem_available_mib")),
        ("Swap used (MiB)", resources.get("swap_used_mib")),
        ("CPU temperature (°C)", resources.get("cpu_temp_c")),
        ("CPU load", resources.get("cpu_load")),
    ):
        value_row(ui, label, value)
    interpretation = resources.get("interpretation")
    if not isinstance(interpretation, dict):
        ui.label("No finding has a completed interpretation.")
        return
    with ui.expansion("Latest interpreted finding").classes("w-full"):
        fields(ui, interpretation)
        # Match both the finding and its revision. Evidence may have expired
        # or changed since the daemon completed inference.
        ref = interpretation.get("finding_id")
        if isinstance(ref, (tuple, list)) and len(ref) == 2:
            identifier, observed = ref
        else:
            identifier, observed = ref, interpretation.get("last_observed")
        evidence = [
            item for item in entries if observed is not None
            and item.get("finding_id") == identifier and item.get("last_observed") == observed
        ]
        if evidence:
            findings(ui, evidence)
        else:
            ui.label("The referenced observation is outside the current findings.")


def controls_ui(ui, summary, call, refresh):
    privacy = summary.get("privacy") or {}
    rf = summary.get("rf") or {}
    features = summary.get("features") or {}
    if modes := summary.get("mode_options"):
        choice = ui.select(modes, value=summary.get("mode"), label="Operating mode")

        async def review_mode():
            mode = choice.value
            if mode not in modes or mode == summary.get("mode"):
                return

            async def change():
                result = await call("set_mode", mode=mode)
                if result is not None:
                    await refresh()
                return result

            confirm(ui, f"Change edge service mode to {mode}?", change)

        ui.button("Review mode change", on_click=review_mode)
    value_row(ui, "Edge TX kill switch active", rf.get("tx_killed"))
    value_row(ui, "Learned route required", rf.get("learned_route_required"))
    value_row(ui, "Manual advertisement", rf.get("manual_advert"))
    if rf.get("manual_advert_available") is True:
        def review_advert():
            request_id = secrets.token_hex(16)

            async def transmit():
                return await call("manual_advert", request_id=request_id)

            confirm(
                ui,
                "Send one local, zero-hop identity advertisement for the edge contact over the radio?",
                transmit,
                result_message=lambda report: f"Advert decision: {fmt(report.get('decision'))}",
            )

        ui.button("Review discovery advert", on_click=review_advert)
    value_row(ui, "Estimated local application TX in 24 hours (ms)", rf.get("day_estimated_live_ms"))
    ui.label("Collection and retention").classes("text-h6")
    widgets = {}
    for key, label in [
        ("meshdiag", "Passive diagnostics"), ("wywo", "WYWO"), ("linkiq", "LinkIQ"),
        ("ai", "Allow resource-guarded local inference"),
    ]:
        if key in features and (key != "ai" or (summary.get("resources") or {}).get("ai_configurable")):
            widgets[key] = ui.switch(label, value=features[key])
    for key, label, maximum in [
        ("retention_hours", "Held reply retention (hours)", 72),
        ("link_hours", "Link history retention (hours)", 168),
    ]:
        if key in privacy:
            widgets[key] = ui.number(label, value=privacy[key], min=1, max=maximum, precision=0)
    channels = None
    if "channels" in privacy:
        channels = ui.input(
            "Approved public test channels (comma separated)",
            value=", ".join(privacy["channels"] or []),
        ).classes("w-full")
    for key, label in [
        ("busy_tx_pct", "Busy threshold (% local TX airtime)"),
        ("airtime_budget_ms", "Service airtime budget (ms)"),
    ]:
        value = rf.get(key, privacy.get(key))
        if value is not None:
            widgets[key] = ui.number(label, value=value, min=0)
    limits = (
        ("cooldown_seconds", "Minimum seconds between replies per user", 0, 86400),
        ("user_per_10m", "Per-user replies per 10 minutes", 1, 30),
        ("global_per_10m", "Station replies per 10 minutes", 1, 30),
        ("global_per_day", "Station replies per rolling 24 hours", 1, 4320),
    )
    ui.label("Shared response limits").classes("text-h6")
    editable = rf.get("editable_limits") or {}
    if not editable:
        fields(ui, {key: rf.get(key) for key in ("user_cooldown_seconds", "max_user_10min", "max_global_10min", "max_global_24h")})
    for key, label, minimum, maximum in limits:
        if key in editable:
            widgets[key] = ui.number(
                label, value=editable[key], min=minimum, max=maximum, precision=0
            )

    async def save():
        changes = {k: w.value for k, w in widgets.items()}
        try:
            for k in ("retention_hours", "link_hours", "airtime_budget_ms", *(row[0] for row in limits)):
                if k in changes:
                    number = float(changes[k])
                    if not number.is_integer():
                        raise ValueError
                    changes[k] = int(number)
            if channels is not None:
                changes["channels"] = [s.strip() for s in channels.value.split(",") if s.strip()]
        except (ValueError, TypeError, OverflowError):
            ui.notify("Enter whole numbers for retention, airtime budget and response limits.", type="warning")
            return
        if await call("configure", **changes) is not None:
            await refresh()

    ui.button("Save controls", on_click=save)
    with ui.expansion("Revoke consent or delete user data").classes("w-full"):
        key = ui.input("Full public key").props("maxlength=64 autocomplete=off").classes("w-full")
        scopes = {
            "all": "All registration, consent, held replies and link history",
            "wywo": "Only WYWO registration, trial and held replies",
            "linkiq": "Only LinkIQ consent and link history",
        }
        scope = ui.select(scopes, value=None, label="Data to delete").classes("w-full")

        async def delete():
            value, feature = key.value.strip().lower(), scope.value
            if not re.fullmatch(r"[a-f0-9]{64}", value):
                ui.notify("Enter the complete 64-digit hexadecimal key.", type="warning")
                return
            if feature not in scopes:
                ui.notify("Select which data to delete.", type="warning")
                return
            async def revoke():
                if feature == "all":
                    return await call("delete_user", public_key=value)
                return await call("revoke_feature", public_key=value, feature=feature)

            confirm(
                ui,
                f"Permanently delete data for key …{value[-8:]}? {scopes[feature]}.",
                revoke,
            )
            key.set_value("")

        ui.button("Review deletion", on_click=delete, color="negative")
    with ui.expansion("Purge diagnostic aggregates").classes("w-full"):
        ui.button(
            "Review purge",
            on_click=lambda: confirm(
                ui, "Permanently purge diagnostic aggregates?", lambda: call("purge_metrics")
            ),
            color="negative",
        )


def confirm(ui, prompt, action, *, result_message=None):
    with ui.dialog() as dialog, ui.card():
        ui.label(prompt)
        with ui.row():
            ui.button("Cancel", on_click=dialog.close)

            async def accept():
                if not submit.enabled:
                    return
                submit.disable()
                dialog.close()
                result = await action()
                if result is not None:
                    ui.notify(result_message(result) if result_message else "Completed.")

            submit = ui.button("Confirm", color="negative", on_click=accept)
    dialog.open()


def topology_ui(ui, topology):
    ui.label("Observed infrastructure paths").classes("text-h6")
    ui.link("Open the existing MeshCore station map", "/?panel=map")
    if not topology:
        ui.label("Path observations unavailable.")
        return
    last = topology.get("last_sample")
    sources = ", ".join(topology.get("sources", ())) or "Source unavailable"
    fresh = utc_time(last) if last is not None else "Unavailable"
    ui.label(f"{fmt(topology.get('hours'))} h · {sources} · Last path sample: {fresh}")
    with ui.row().classes("gap-4"):
        for key, label in [
            ("resolved_hops", "Resolved"),
            ("ambiguous_hops", "Ambiguous"),
            ("unresolved_hops", "Unresolved"),
            ("withheld_hops", "Withheld"),
        ]:
            ui.label(f"{label} hops: {fmt(topology.get(key))}")
    rows = [
        {
            "id": i,
            "path": " · ".join(item["hops"]),
            "samples": item["samples"],
            "source": item["source"],
        }
        for i, item in enumerate(topology.get("paths", []))
        if item.get("hops")
    ]
    if rows:
        ui.label(
            "Labels follow the order recorded in packets heard at this station. Adjacency is unverified."
        )
        table(
            ui,
            rows,
            {"path": "Recorded sequence", "samples": "Observations", "source": "Source"},
            "id",
        )
    else:
        ui.label("No complete paths with approved infrastructure labels in this window.")


def diagnostics_ui(ui, diag, call, export):
    metrics = diag.get("metrics") or {}
    fields(ui, {k: diag.get(k) for k in ("status", "diagnostic_rf_transmissions")})
    activity = diag.get("last_hour_activity") or {}
    ui.label("Packets observed in the last 60 complete minutes").classes("text-h6")
    if activity.get("observations"):
        value_row(ui, "UTC window", format_window([activity["start"], activity["end"]]))
        rows = []
        for i, entry in enumerate(activity["observations"]):
            coverage = entry.get("coverage")
            rows.append({
                "id": i, **{k: fmt(entry.get(k)) for k in ("direction", "source", "packets", "method")},
                "coverage": f"{coverage:.1%}" if isinstance(coverage, (int, float)) else "Unavailable",
            })
        table(ui, rows, {"direction": "Direction", "source": "Source", "packets": "Observed packets",
                         "coverage": "Time covered", "method": "Method"}, "id")
        ui.label("Sources may overlap. Counter intervals are assigned by their end time.")
    else:
        ui.label("Hourly packet totals unavailable.")
    findings(ui, diag.get("findings", []))
    topology_ui(ui, diag.get("topology"))
    if not metrics:
        ui.label("No local measurements available.")
        return
    rows = [
        {
            "metric": key,
            **{
                name: fmt((item.get("percentiles") or {}).get(name))
                for name in ("p10", "p50", "p90")
            },
            **{
                name: fmt(item.get(name))
                for name in ("value", "unit", "source", "kind", "samples", "age_seconds")
            },
        }
        for key, item in metrics.items()
    ]
    labels = {
        "metric": "Metric",
        "value": "Current",
        "unit": "Unit",
        "source": "Source",
        "kind": "Measurement",
        "samples": "Samples",
        "age_seconds": "Age (s)",
        "p10": "P10",
        "p50": "Median",
        "p90": "P90",
    }
    table(ui, rows, labels, "metric")
    with ui.row().classes("items-end"):
        metric = ui.select(
            {k: heading(k) for k in metrics}, value=next(iter(metrics)), label="Metric"
        ).classes("min-w-48")
        window = ui.select(
            {1: "1 hour", 24: "24 hours", 168: "7 days", 720: "30 days"}, value=1, label="Window"
        )

        async def chart():
            key, hours = metric.value, window.value
            data = await call("series_sources", metric=key, hours=hours)
            if data is None:
                return
            plot.clear()
            with plot:
                sources = data["sources"]
                if not sources:
                    ui.label("No measurements in this window.")
                    return
                preferred = (metrics[key] or {}).get("source")
                selected = preferred if preferred in sources else sources[0]
                source = ui.select(sources, value=selected, label="Measurement source")
                chart_area = ui.column().classes("w-full")
            version = 0

            async def show_source():
                nonlocal version
                version += 1
                current = version
                name = source.value
                points = await call("series", metric=key, hours=hours, source=name)
                if current != version or points is None or chart_area.is_deleted:
                    return
                chart_area.clear()
                with chart_area:
                    if not points:
                        ui.label("No measurements in this window.")
                        return
                    opts = chart_options(key, points)
                    opts["xAxis"].update(min=data["start"] * 1000, max=data["end"] * 1000)
                    ui.echart(opts).classes("w-full h-72")
                    sample_count = sum(p.get("samples", 0) for p in points)
                    ui.label(f"{sample_count} samples · {hours} h · {name} · {points[0]['kind']}")
                    ui.button("Export aggregate series", on_click=lambda: export(key, points))

            source.on_value_change(show_source)
            await show_source()

        ui.button("Plot series", on_click=chart)
    plot = ui.column().classes("w-full")


def chart_options(metric, points):
    # A scatter series leaves gaps where the station collected no samples.
    sources = {}
    for point in points:
        source = point.get("source") or "Source unavailable"
        sources.setdefault(source, []).append([1000 * point["timestamp"], point.get("mean")])
    return {
        "legend": {"show": len(sources) > 1},
        "tooltip": {"trigger": "axis", "renderMode": "richText"},
        "grid": {"left": 55, "right": 20, "top": 25, "bottom": 40},
        "xAxis": {"type": "time"},
        "yAxis": {"type": "value", "name": points[0].get("unit", ""), "scale": True},
        "series": [
            {
                "type": "scatter",
                "symbolSize": 5,
                "name": f"{heading(metric)} · {source}",
                "data": data,
            }
            for source, data in sources.items()
        ],
    }


def table(ui, rows, labels, row_key):
    columns = [
        {"name": k, "field": k, "label": label, "align": "left", "sortable": True}
        for k, label in labels.items()
    ]
    ui.table(columns=columns, rows=rows, row_key=row_key, pagination=10).classes("w-full")


async def experiments_ui(ui, call, export):
    description = ui.input("Change description").props("maxlength=160").classes("w-full")
    fingerprint = (
        ui.input("Configuration fingerprint (optional)").props("maxlength=80").classes("w-full")
    )
    marker_column = ui.column().classes("w-full")

    async def load():
        markers = await call("markers")
        if markers is None:
            return
        marker_column.clear()
        with marker_column:
            if not markers:
                ui.label("No experiment markers recorded.")
                return
            options = {m["id"]: f"{utc_time(m['timestamp'])} · {m['description']}" for m in markers}
            select = ui.select(options, value=next(iter(options)), label="Experiment").classes(
                "w-full"
            )
            window = ui.select(
                {1: "1 hour", 24: "24 hours", 168: "7 days"}, value=1, label="Window on each side"
            )
            result = ui.column().classes("w-full")

            async def compare():
                data = await call("compare", marker_id=select.value, hours=window.value)
                if not data:
                    return
                result.clear()
                with result:
                    marker = data.get("marker") or {}
                    fields(
                        ui,
                        {
                            "Change": marker.get("description"),
                            "Configuration fingerprint": marker.get("fingerprint"),
                            "Before (UTC)": format_window(data.get("before_window")),
                            "After (UTC)": format_window(data.get("after_window")),
                        },
                    )
                    rows = []
                    for k, item in data.get("metrics", {}).items():
                        before, after = item.get("before") or {}, item.get("after") or {}
                        rows.append(
                            {
                                "metric": k,
                                "before": fmt(before.get("mean")),
                                "after": fmt(after.get("mean")),
                                "change": fmt(item.get("change")),
                                "n": fmt(before.get("samples")),
                                "m": fmt(after.get("samples")),
                                "coverage": fmt(before.get("coverage")),
                                "after_coverage": fmt(after.get("coverage")),
                            }
                        )
                    table(
                        ui,
                        rows,
                        {
                            "metric": "Metric",
                            "before": "Before",
                            "after": "After",
                            "change": "Change",
                            "n": "Before samples",
                            "m": "After samples",
                            "coverage": "Before coverage",
                            "after_coverage": "After coverage",
                        },
                        "metric",
                    )
                    ui.label(fmt(data.get("uncertainty")))
                    # Exclude operator-authored descriptions and station fingerprints.
                    ui.button(
                        "Export comparison",
                        on_click=lambda: export(
                            "comparison",
                            {
                                "before_window": data.get("before_window"),
                                "after_window": data.get("after_window"),
                                "metrics": data.get("metrics", {}),
                            },
                        ),
                    )

            ui.button("Compare windows", on_click=compare)

    async def mark():
        if not description.value.strip():
            ui.notify("Enter a description for the change.", type="warning")
            return
        if (
            await call(
                "mark", description=description.value.strip(), fingerprint=fingerprint.value.strip()
            )
            is not None
        ):
            description.set_value("")
            fingerprint.set_value("")
            await load()

    ui.button("Record marker now", on_click=mark)
    await load()


def utc_time(timestamp):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def format_window(value):
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return " – ".join(utc_time(t) for t in value)
    return fmt(value)


def download(ui, name, aggregates):
    ui.download.content(
        json.dumps(aggregates, indent=2, allow_nan=False).encode(),
        f"{name}.json",
        media_type="application/json",
    )
