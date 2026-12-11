"""Channel selection commands used by both the edge worker and native RF ingress."""

import re


MAX_CHANNELS = 64


def valid_alias(name):
    """A contact label that can be addressed unambiguously inside @[...]."""
    return (isinstance(name, str) and name.isprintable() and name == name.strip()
            and "[" not in name and "]" not in name and 1 <= len(name.encode("utf-8")) <= 48)


def public_channel_name(name):
    if not isinstance(name, str):
        return False
    return name == "Public" or re.fullmatch(r"#[A-Za-z0-9_-]{1,31}", name, re.ASCII) is not None


def all_post_text(text):
    """Bound displayable public text, including line breaks and joined emoji."""
    if not isinstance(text, str) or not 1 <= len(text) <= 512:
        return False
    display = text.translate({9: " ", 10: " ", 13: " ", 0x200D: ""})
    return bool(display.strip()) and display.isprintable() and len(text.encode("utf-8")) <= 512


def channel_command(text):
    if not isinstance(text, str) or len(text) > 60 or not text.isascii() or not text.isprintable():
        return None
    words = text.upper().split()
    if len(words) == 2 and words[0] == "WYWO" and words[1] in {"CHANNELS", "ALL", "MENTIONS"}:
        return "WYWO " + words[1]
    if len(words) != 3 or words[0] != "WYWO":
        return None
    verb, arg = words[1:]
    if verb == "CHANNELS":
        if re.fullmatch(r"[1-9][0-9]?", arg):
            return "WYWO CHANNELS " + arg
        return None
    if verb not in {"ADD", "DEL", "DELETE"}:
        return None
    channel = "Public" if arg == "PUBLIC" else arg.lower()
    if public_channel_name(channel):
        return "WYWO " + ("ADD" if verb == "ADD" else "DEL") + " " + channel
    return None
