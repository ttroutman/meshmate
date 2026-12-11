"""Read narrowly scoped link-test events from the local openHop 1.1.5 SQLite archive.

Supply a dedicated mode=ro connection. Nothing here configures an openHop
companion, pops its queue, queries a public server or generates a response.
"""

import hashlib
import hmac
import json
import re

from meshdiag_prompt import Router

from .linkiq import number
from .telemetry import approved_infrastructure
from .wywo import printable


_BOT_KEY = hashlib.sha256(b"#bot").digest()[:16]
_BOT_TAG = hashlib.sha256(_BOT_KEY).digest()[:1]
_KEY = re.compile(r"[0-9a-fA-F]{64}")
_TABLES = {"packets": "packets", "history": "companion_message_history"}
_CATALOG_LIMIT = 512


def _native_decrypt(key, authenticated_payload):
    # This pure protocol helper verifies the 2-byte HMAC before AES-128 ECB.
    from openhop_core.protocol.crypto import CryptoUtils

    return CryptoUtils.mac_then_decrypt(key, key.ljust(32, b"\0"), authenticated_payload)


def _route(encoded):
    if type(encoded) is int and 0 <= encoded <= 255:
        width, count = (encoded >> 6) + 1, encoded & 63
        if width <= 3 and width * count <= 64:
            return ("relayed" if count else "direct"), count
    return "unknown", None


def _measurement(route, hops, observed_at, path=None):
    # This deployment's archived readings come from the dispatcher's last-RX
    # cache. The per-frame signed SNR/RSSI lives only in the native RX callback.
    result = {"route": route, "hops": hops, "source": "openhop_archive", "observed_at": observed_at}
    if route == "relayed" and path:
        result["path_hashes"] = path
    return result


class ArchiveReader:
    def __init__(self, db, *, companion_key=None, users=None, bot_name="<bot name>",
                 batch=128, approved=None, decrypt=None):
        if type(batch) is not int or not 1 <= batch <= 512:
            raise ValueError("archive batch outside 1..512")
        if companion_key is not None and not (
            isinstance(companion_key, str) and _KEY.fullmatch(companion_key)
        ):
            raise ValueError("expected full companion key")
        if not printable(bot_name, 48):
            raise ValueError("invalid bot name")
        users = {} if users is None else users
        if not isinstance(users, dict) or len(users) > 10 or any(
            not isinstance(k, str) or not _KEY.fullmatch(k) or not printable(alias, 48)
            for k, alias in users.items()
        ):
            raise ValueError("expected pilot full keys and aliases")
        self.users = {bytes.fromhex(k): v for k, v in users.items()}
        self.station = bytes.fromhex(companion_key) if companion_key else None
        self.router = Router(bot_name)
        self.batch = batch
        self.decrypt = decrypt or _native_decrypt
        self.approved = approved_infrastructure() if approved is None else approved
        self.db = db
        self.db.execute("PRAGMA query_only=ON")

        # Exact literals evaluated inside SQLite; only authorized plain requests
        # leave the pre-existing archive. Never open its one-byte-key DM queue.
        addresses = ("", "llm ", "llm: ", "llm, ", f"@[{bot_name.lower()}] ",
                     f"@[{bot_name.lower()}]: ", f"@[{bot_name.lower()}], ")
        self.dm_commands = tuple(prefix + address + cmd for prefix in ("", "!")
                                 for address in addresses for cmd in ("ping", "path"))

    def high_water(self):
        """Start at the current end. No existing message needs to be opened."""
        return {k: self.db.execute(f"SELECT coalesce(max(id),0) FROM {table}").fetchone()[0]
                for k, table in _TABLES.items()}

    def read(self, cursor):
        """Advance over at most batch rows per table, even amid unrelated traffic."""
        if not isinstance(cursor, dict) or cursor.keys() != _TABLES.keys() or any(
            type(n) is not int or n < 0 for n in cursor.values()
        ):
            raise ValueError("invalid archive cursor")
        water = self.high_water()
        if any(water[key] < cursor[key] for key in _TABLES):
            # A reset or rotation starts at the replacement archive's end.
            # Reading its earlier requests would replay other people's traffic.
            return water, []
        end = {}
        events = []
        for key, table in _TABLES.items():
            lo = cursor[key]
            hi = self.db.execute(
                f"SELECT max(id) FROM (SELECT id FROM {table} WHERE id>? ORDER BY id LIMIT ?)",
                (lo, self.batch),
            ).fetchone()[0]
            end[key] = lo if hi is None else hi
            if hi is not None:
                events.extend(self._channels(lo, hi) if key == "packets" else self._dms(lo, hi))
        return end, sorted(events, key=lambda event: (event["timestamp"], event["event_id"]))

    def _channels(self, lo, hi):
        rows = self.db.execute(
            """SELECT id,timestamp,route,length,raw_packet,payload,forwarded_path,packet_hash
               FROM packets WHERE id>? AND id<=? AND type=5 AND route IN (0,1)
               AND transmitted=1 AND is_duplicate=0 AND lower(substr(payload,1,2))=?
               AND typeof(payload)='text'
               AND length BETWEEN 2 AND 255 AND length(raw_packet)=length*2
               AND length(payload) BETWEEN 38 AND 368 AND length(forwarded_path)<=600
               ORDER BY id""", (lo, hi, _BOT_TAG.hex()),
        )
        for ident, ts, route, length, raw_hex, payload_hex, forwarded, digest in rows:
            if not number(ts, 1, 4102444800) or not isinstance(raw_hex, str):
                continue
            try:
                raw = bytes.fromhex(raw_hex)
                forward = json.loads(forwarded)
            except (TypeError, ValueError):
                continue
            offset = 5 if route == 0 else 1
            if len(raw) != length or len(raw) <= offset or raw[0] != ((5 << 2) | route):
                continue
            encoded = raw[offset]
            label, hops = _route(encoded)
            if hops is None:
                continue
            width = (encoded >> 6) + 1
            start = offset + 1
            stop = start + width * hops
            payload = raw[stop:]
            path = [raw[i:i + width].hex().upper() for i in range(start, stop, width)]
            # The engine forwards a deepcopy, appending its own prefix for
            # inbound floods. Locally injected packets retain their input path.
            if (not isinstance(forward, list) or len(forward) != hops + 1
                    or forward[:-1] != path or not isinstance(forward[-1], str)
                    or not re.fullmatch(r"[0-9A-F]{%d}" % (2 * width), forward[-1])):
                continue
            if (not (19 <= len(payload) <= 184) or payload.hex() != payload_hex.lower()
                    or payload[:1] != _BOT_TAG or (len(payload) - 3) % 16):
                continue
            expected = hashlib.sha256(b"\x05" + payload).hexdigest()[:16]
            if not isinstance(digest, str) or digest.lower() != expected:
                continue
            if not hmac.compare_digest(hmac.digest(_BOT_KEY, payload[3:], "sha256")[:2], payload[1:3]):
                continue
            try:
                plain = self.decrypt(_BOT_KEY, payload[1:])
                if len(plain) < 5 or plain[4] >> 2:
                    continue
                # The first four bytes are an unsigned little-endian sender
                # timestamp (GroupTextHandler._parse_plaintext_message).
                # It is untrusted. Use the local archive timestamp for intake.
                text = plain[5:].split(b"\0", 1)[0].decode("utf8")
            except ValueError:
                continue
            sender, sep, body = text.partition(": ")
            if (not sep or not printable(sender, 48) or sender != sender.strip()
                    or any(c in sender for c in "[]|")):
                continue
            addressed, request = self.router._address(body)
            verb = request.casefold()
            if addressed and verb in ("ping", "path") and sender.casefold() not in self.router.mute:
                yield {"event_id": f"archive/channel/{ident}", "timestamp": ts, "via": "channel",
                       "channel": "#bot", "public_channel": True, "sender": sender,
                       "text": "llm " + verb, "measurement": _measurement(label, hops, ts, path)}

    def _dms(self, lo, hi):
        if not self.station or not self.users:
            return
        # The full-key history only exists when already enabled for the
        # companion. A read never changes its retention or enables logging.
        keys = ",".join("?" for _ in self.users)
        verbs = ",".join("?" for _ in self.dm_commands)
        rows = self.db.execute(
            f"""SELECT id,created_at,sender_key,lower(trim(text)),path_len,packet_hash
                FROM companion_message_history WHERE id>? AND id<=?
                AND companion_public_key=? AND sender_key IN ({keys})
                AND sender_key!=companion_public_key AND is_channel=0 AND txt_type=0
                AND recipient_key=x'' AND sender_prefix='' AND expected_ack IS NULL
                AND length(packet_hash)=64 AND length(text)<=128
                AND lower(trim(text)) IN ({verbs}) ORDER BY id""",
            (lo, hi, self.station, *self.users, *self.dm_commands),
        )
        for ident, ts, peer, body, encoded, digest in rows:
            if not number(ts, 1, 4102444800) or not isinstance(digest, str) or not _KEY.fullmatch(digest):
                continue
            sender = self.users[peer]
            action, verb = self.router.route(body, "dm", sender, commit=False)
            if action == "run" and verb in ("ping", "path"):
                label, hops = _route(encoded)
                yield {"event_id": f"archive/dm/{ident}", "timestamp": ts, "via": "dm",
                       "public_key": peer.hex(), "verified": True, "sender": sender, "text": verb,
                       "measurement": _measurement(label, hops, ts)}

    def catalog(self):
        """Return bounded infrastructure metadata and ambiguous public prefixes only."""
        empty = {"repeaters": {}, "repeaters_complete": False, "ambiguous_prefixes": []}
        # On 1.1.5 there are two writers. Discovery imports always use route
        # 2, including full-key imports. The other writer is the repeater's
        # RF-only, signature-verifying advert handler. A true RF route 2
        # advert therefore cannot be distinguished from an import here.
        rows = self.db.execute(
            """SELECT pubkey,latitude,longitude,last_seen,advert_count FROM adverts
               WHERE is_repeater=1 AND route_type IN (0,1,3) ORDER BY id LIMIT ?""",
            (_CATALOG_LIMIT + 1,),
        ).fetchall()
        if len(rows) > _CATALOG_LIMIT:
            return empty
        roster = {}
        for key, lat, lon, seen, count in rows:
            if not isinstance(key, str) or not _KEY.fullmatch(key) or key.lower() in roster:
                return empty
            key = key.lower()
            name = self.approved.get(key, "") if isinstance(self.approved, dict) else ""
            # The archive uses 0.0 as a missing-coordinate sentinel and
            # zero_hop can be sticky. Only expose vetted infrastructure.
            a, b = number(lat, -90, 90), number(lon, -180, 180)
            record = {"last_seen": number(seen, 1, 4102444800)}
            if type(count) is int and 1 <= count < 2**63:
                record["advert_count"] = count
            if printable(name, 48):
                record["name"] = name
                if a and b:
                    record["position"] = [a, b]
            roster[key] = record

        invalid = self.db.execute(
            """SELECT 1 FROM adverts WHERE is_repeater NOT IN (0,1) OR
               length(pubkey) NOT IN (16,64) OR lower(pubkey) GLOB '*[^0-9a-f]*' LIMIT 1"""
        ).fetchone()
        if invalid:
            return empty
        # Every identity in the archive participates in collision checks,
        # even a discovered short key or an unsigned full-key import.
        blocked = []
        for width in (2, 4, 6):
            groups = self.db.execute(
                """SELECT substr(lower(pubkey),1,?) AS p FROM adverts GROUP BY p
                   HAVING count(DISTINCT lower(pubkey))>1
                   AND max(CASE WHEN is_repeater=1 AND route_type IN (0,1,3) THEN 1 ELSE 0 END)=1
                   AND min(CASE WHEN is_repeater=1 AND route_type IN (0,1,3) THEN 1 ELSE 0 END)=0
                   LIMIT ?""",
                (width, _CATALOG_LIMIT + 1),
            )
            blocked.extend(row[0] for row in groups)
            if len(blocked) > _CATALOG_LIMIT:
                return empty
        return {"repeaters": roster, "repeaters_complete": True, "ambiguous_prefixes": blocked}
