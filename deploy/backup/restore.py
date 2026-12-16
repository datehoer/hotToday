"""Offline, authenticated HotDay v2 recovery. Never connects to a database."""

import argparse
import hashlib
import hmac
import json
import os
import re
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

OAEP = padding.OAEP(
    mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=b"hotday-v2"
)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(b):
    return hashlib.sha256(b).hexdigest()


def sign(key, m):
    body = json.dumps(m, sort_keys=True, separators=(",", ":")).encode()
    return hmac.digest(key, b"hotday-manifest-v2\0" + body, "sha256").hex()


def verify(m, key):
    m = m.copy()
    mac = m.pop("mac")
    require(hmac.compare_digest(mac, sign(key, m)), "manifest authentication failed")
    require(
        m["format"] == 2 and re.fullmatch(r"hotday-\d{8}T\d{6}Z(?:-site)?", m["id"]),
        "archive identity",
    )
    require(0 < len(m["parts"]) <= 100000 and m["bytes"] > 0, "invalid size")
    for i, p in enumerate(m["parts"]):
        require(
            p["name"] == f"{m['id']}.{i:05d}.aes" and 28 < p["size"] <= 134217756,
            "part order or length",
        )
    require(sum(p["size"] - 28 for p in m["parts"]) == m["bytes"], "incomplete")
    return m


def decrypt(key, p, data):
    require(
        len(data) == p["size"] and digest(data) == p["sha256"], "ciphertext mismatch"
    )
    return AESGCM(key).decrypt(data[:12], data[12:], p["name"].encode())


def recover(src, private, password, wrapped, dest):
    key = serialization.load_pem_private_key(
        private.read_bytes(), password.read_bytes().strip()
    )
    secret = key.decrypt(wrapped.read_bytes(), OAEP)
    m = verify(json.loads((src / "manifest.json").read_bytes()), secret)
    require(digest(wrapped.read_bytes()) == m["wrap_sha256"], "key mismatch")
    h = hashlib.sha256()
    with dest.open("xb") as out:
        try:
            for p in m["parts"]:
                b = decrypt(secret, p, (src / p["name"]).read_bytes())
                h.update(b)
                out.write(b)
            require(
                out.tell() == m["bytes"] and h.hexdigest() == m["sha256"],
                "archive digest",
            )
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            dest.unlink()
            raise
    print("verified", m["id"], h.hexdigest(), dest.stat().st_size)


if __name__ == "__main__":
    os.umask(0o077)
    a = argparse.ArgumentParser(description=__doc__)
    for p in ["src", "private", "password", "wrapped", "dest"]:
        a.add_argument(p, type=Path)
    recover(**vars(a.parse_args()))
