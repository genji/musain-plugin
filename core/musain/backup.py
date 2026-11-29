"""An encrypted copy of the provenance log on the server, so a lost computer or a second one does not break the chain.

The key is made on the computer and shown once as a recovery code. The server stores bytes it cannot read. Each
computer sends its own copy; restoring merges them all into this computer's log.

Cipher, from the standard library only: HMAC-SHA256 in counter mode for the keystream, then HMAC-SHA256 over the
nonce and ciphertext (encrypt-then-MAC). Separate keys for the two, both derived from the member's key.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
import zlib

from . import provenance

MAGIC = b"MB1"
PART_BYTES = 300 * 1024          # one request each; the server takes at most 512 KB of JSON
MAX_PARTS = 80                   # 24 MB of compressed log per computer
EVERY = 86400                    # at most one automatic copy a day
PACE = 0.6                       # seconds between requests in a long transfer: the server takes 120 a minute


class BadKey(Exception):
    pass


def _keys(key):
    return (hmac.new(key, b"musain backup encrypt", hashlib.sha256).digest(),
            hmac.new(key, b"musain backup mac", hashlib.sha256).digest())


def _stream(enc, nonce, n):
    out = bytearray()
    counter = 0
    while len(out) < n:
        out += hmac.new(enc, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:n])


def encrypt(key, plain):
    enc, mac = _keys(key)
    nonce = secrets.token_bytes(16)
    ks = _stream(enc, nonce, len(plain))
    ct = (int.from_bytes(plain, "big") ^ int.from_bytes(ks, "big")).to_bytes(len(plain), "big") if plain else b""
    return MAGIC + nonce + ct + hmac.new(mac, MAGIC + nonce + ct, hashlib.sha256).digest()


def decrypt(key, blob):
    if len(blob) < len(MAGIC) + 16 + 32 or not blob.startswith(MAGIC):
        raise BadKey("this is not a musain backup")
    enc, mac = _keys(key)
    nonce, ct, tag = blob[3:19], blob[19:-32], blob[-32:]
    if not hmac.compare_digest(tag, hmac.new(mac, MAGIC + nonce + ct, hashlib.sha256).digest()):
        raise BadKey("the recovery code does not open this backup")
    ks = _stream(enc, nonce, len(ct))
    return (int.from_bytes(ct, "big") ^ int.from_bytes(ks, "big")).to_bytes(len(ct), "big") if ct else b""


def code_of(key):
    """32 bytes -> 'ABCD-EFGH-...' (base32, groups of four)."""
    s = base64.b32encode(key).decode().rstrip("=")
    return "-".join(s[i:i + 4] for i in range(0, len(s), 4))


def key_of(code):
    s = "".join(ch for ch in (code or "").upper() if ch.isalnum())
    try:
        key = base64.b32decode(s + "=" * (-len(s) % 8))
    except (ValueError, TypeError):
        raise BadKey("that is not a recovery code")
    if len(key) != 32:
        raise BadKey("that is not a recovery code")
    return key


def _meta(con, key, value=None):
    if value is not None:
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (f"backup:{key}", value))
        con.commit()
        return value
    row = con.execute("SELECT value FROM meta WHERE key = ?", (f"backup:{key}",)).fetchone()
    return row[0] if row else None


def key(con):
    k = _meta(con, "key")
    return bytes.fromhex(k) if k else None


def turn_on(con):
    """Make this computer's key. -> the recovery code, to show once (None if a key exists already)."""
    if key(con):
        return None
    k = secrets.token_bytes(32)
    _meta(con, "key", k.hex())
    return code_of(k)


def use_code(con, code):
    """Take the key of a recovery code (a second computer, or a new install)."""
    _meta(con, "key", key_of(code).hex())


def device(con):
    return _meta(con, "device") or _meta(con, "device", secrets.token_hex(8))


def pack(con):
    """This computer's log, compressed and encrypted, cut into parts. -> [base64 str]"""
    k = key(con)
    if not k:
        raise BadKey("backups are off: run `musain commons backup on`")
    blob = encrypt(k, zlib.compress(json.dumps(provenance.export(con)).encode(), 9))
    parts = [blob[i:i + PART_BYTES] for i in range(0, len(blob), PART_BYTES)] or [b""]
    if len(parts) > MAX_PARTS:
        raise ValueError(f"the log is too large to back up ({len(blob) // 1048576} MB)")
    return [base64.b64encode(p).decode() for p in parts]


def unpack(con, parts):
    k = key(con)
    if not k:
        raise BadKey("no recovery code on this computer: run `musain commons restore <code>`")
    blob = b"".join(base64.b64decode(p) for p in parts)
    return json.loads(zlib.decompress(decrypt(k, blob)).decode())


def upload(con, call, now):
    parts = pack(con)
    dev = device(con)
    for i, data in enumerate(parts):
        if i and len(parts) > 60:
            time.sleep(PACE)
        call(con, "/api/backup", {"device": dev, "part": i, "parts": len(parts), "data": data})
    _meta(con, "last", str(now))
    return len(parts)


def restore(con, call):
    """Merge every computer's copy into this one's log. -> sessions added"""
    added = 0
    devices = call(con, "/api/backup/list", {})["devices"]
    slow = sum(d["parts"] for d in devices) > 60
    for d in devices:
        parts = []
        for i in range(d["parts"]):
            if slow:
                time.sleep(PACE)
            parts.append(call(con, "/api/backup/get", {"device": d["device"], "part": i})["data"])
        added += provenance.merge(con, unpack(con, parts))
    return added


def due(con, now):
    last = _meta(con, "last")
    return bool(key(con)) and (not last or now - float(last) >= EVERY)
