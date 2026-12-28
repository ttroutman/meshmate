"""Prepare a mountable copy of the verified openHop repeater package without editing its installation."""

import argparse
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

ASSETS = Path(__file__).resolve().parent
PINNED = {
    "engine.py": "53f905b9cac2926af90c00eed1b52c96d54e864e8331d1f46145e4fac6586ca2",
    "packet_router.py": "fa46a854ef4c1536902cfad3cca5121af3620be9d467ea95d1e52bbe5be109b1",
    "web/companion_endpoints.py": "6c2a66d537f168b526d87d515afb730e76f4c82338b43a1dbd53443b1459c551",
}


def replace_once(source, before, after):
    if source.count(before) != 1:
        raise ValueError("unexpected pilot endpoint layout")
    return source.replace(before, after)


def prepare(package, work):
    core = package.parent / "openhop_core"
    for name, expected in {
        "protocol/packet_builder.py": "031c0003355bfa0d841eb61b429eaa7f118f33a65262eee44a79b967c0122111",
        "node/handlers/text.py": "2144dd02bff88a89762e8464af75dee4927d14433d646205fbb22fbfc658170f",
        "node/dispatcher.py": "7185913d3d2681d6a6d1bb841db2334cb4670c455f4005c0db6a43e3f3e24e28",
        "hardware/sx1262_wrapper.py": "fcf8a2e4f98891f1adc75db5069cb99588c334e0921965649dcbcf295c170506",
    }.items():
        if hashlib.sha256((core / name).read_bytes()).hexdigest() != expected:
            raise ValueError(f"unverified openHop core version at {name}")
    for name, expected in PINNED.items():
        if hashlib.sha256((package / name).read_bytes()).hexdigest() != expected:
            raise ValueError(f"unverified openHop version at {name}")
    work.mkdir(parents=True, exist_ok=True)
    # Mount only this pinned driver file to carry RX metadata from the actual
    # SX1262 callback. The core package remains available from its installation.
    driver = work / "sx1262_wrapper.py"
    if driver.exists():
        raise ValueError("staging directory already contains a radio driver")
    shutil.copyfile(core / "hardware/sx1262_wrapper.py", driver)
    subprocess.run(
        [
            "patch",
            "--batch",
            "--forward",
            "--fuzz=0",
            "-p1",
            "-i",
            str(ASSETS.parent / "openhop/pilot-sx1262.patch"),
        ],
        cwd=work,
        check=True,
    )
    copy = work / "repeater"
    shutil.copytree(package, copy, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for patch in (ASSETS / "openhop-directed.patch", ASSETS.parent / "openhop/pilot-events.patch",
                  ASSETS / "openhop-bot.patch", ASSETS / "openhop-advert.patch"):
        subprocess.run(
            ["patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i", str(patch)],
            cwd=work,
            check=True,
        )
    for src, dest in (
        (ASSETS / "directed_reply.py", "directed_reply.py"),
        (ASSETS / "bot_reply.py", "web/bot_reply.py"),
        (ASSETS.parent / "openhop/bot_events.py", "web/bot_events.py"),
        (ASSETS.parent / "openhop/pilot_events.py", "web/pilot_events.py"),
        (ASSETS.parent / "openhop/visitor_events.py", "web/visitor_events.py"),
        (ASSETS.parent.parent / "mesh_edge/wywo_channels.py", "web/wywo_channels.py"),
        (ASSETS / "pilot_auth.py", "web/pilot_auth.py"),
        (ASSETS / "pilot_requests.py", "web/pilot_requests.py"),
        (ASSETS / "pilot_stats.py", "web/pilot_stats.py"),
        (ASSETS / "manual_advert.py", "web/manual_advert.py"),
        (ASSETS / "forward_latency.py", "forward_latency.py"),
        (ASSETS / "first_hop.py", "first_hop.py"),
    ):
        if (copy / dest).exists():
            raise ValueError(f"unexpected existing module {dest}")
        shutil.copyfile(src, copy / dest)
    engine = copy / "engine.py"
    src = replace_once(engine.read_text(), "from repeater.airtime import AirtimeBudgets",
                       "from repeater.airtime import AirtimeBudgets\nfrom repeater.first_hop import FirstHop\n"
                       "from repeater.forward_latency import ForwardLatency")
    src = replace_once(src, "        self.forwarded_count = 0\n",
                       "        self.forwarded_count = 0\n        self.forward_latency = ForwardLatency()\n"
                       "        self.first_hop = FirstHop(self)\n")
    src = replace_once(src, "        # Only count as receive when packet came from the radio",
                       "        handler_start_ns = None if local_transmission else time.monotonic_ns()\n\n"
                       "        # Only count as receive when packet came from the radio")
    src = replace_once(src, "                if tx_result.any_success:\n                    self.forwarded_count += 1",
                       "                if tx_result.any_success:\n"
                       "                    if handler_start_ns is not None:\n"
                       "                        try:\n"
                       "                            self.forward_latency.observe(handler_start_ns)\n"
                       "                        except Exception:\n"
                       "                            pass  # A telemetry failure cannot change forwarding.\n"
                       "                    self.forwarded_count += 1")
    src = replace_once(src, "            tx_delay_ms = delay * 1000.0\n",
                       "            tx_delay_ms = delay * 1000.0\n"
                       "            if local_transmission:\n"
                       "                tx_delay_ms, delay = await self.first_hop.before_send(fwd_pkt, delay)\n")
    src = replace_once(src, "\n        return transmitted\n",
                       "\n        if transmitted:\n"
                       "            self.first_hop.after_send(packet, packet_record, local_transmission)\n"
                       "        return transmitted\n")
    engine.write_text(src)
    endpoints = copy / "web/companion_endpoints.py"
    source = replace_once(endpoints.read_text(), "    from .pilot_stats import pilot_stats",
                          "    from .pilot_stats import pilot_stats\n    from .manual_advert import manual_advert")
    s = replace_once(
        source,
        "@require_auth\n    def pilot_events(",
        "@require_pilot\n    def pilot_events(",
    )
    s = replace_once(
        s,
        'pilot_events._cp_config = {"response.stream": True}',
        'pilot_events._cp_config.update({"response.stream": True})',
    )
    s = replace_once(s, "    from .manual_advert import manual_advert",
                     "    from .manual_advert import manual_advert\n    from .bot_reply import bot_reply")
    s = replace_once(s, "        self._directed_replies = DirectedReplies()",
                     "        self._directed_replies = DirectedReplies()\n"
                     "        from repeater.web.bot_reply import BotReplies\n"
                     "        self._bot_replies = BotReplies()")
    s = replace_once(s, "    from .bot_reply import bot_reply",
                     "    from .bot_reply import bot_reply\n    from .pilot_auth import wywo_watches")
    endpoints.write_text(s)
    subprocess.run([sys.executable, "-m", "compileall", "-q", str(copy), str(driver)], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    prepare(args.package, args.destination)
