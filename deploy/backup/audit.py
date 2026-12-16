"""Fail closed on lost access, missing objects, integrity or privacy changes."""

import json
import os
import time

from cloud import drive, fetch, private
from restore import digest, require
from snapshot import STATE, write


def audit():
    cfg = json.loads((STATE / "dest.json").read_bytes())
    private(cfg["root"])
    private(cfg["keys"])
    require(
        digest(fetch(cfg["keys"], "recovery-v2.pem"))
        == (STATE / "private.sha256").read_text().strip(),
        "encrypted private key",
    )
    for role in ["latest", "site"]:
        r = json.loads((STATE / (role + ".json")).read_bytes())
        parent = r["folder"]
        private(parent, cfg["root"])
        require(json.loads(fetch(parent, "READBACK.json")) == r, "receipt")
        body = fetch(parent, "manifest.json")
        require(digest(body) == r["manifest"], "manifest changed")
        m = json.loads(body)
        require(
            m["id"] == r["id"]
            and r["sha256"] == m["sha256"]
            and m["bytes"] == r["size"],
            "metadata",
        )
        require(
            digest(fetch(cfg["keys"], m["id"] + ".wrap")) == m["wrap_sha256"], "key"
        )
        files = []
        token = None
        while True:
            params = {
                "q": f"'{parent}' in parents and trashed=false",
                "fields": "nextPageToken,files(name,size,sha256Checksum,shared,ownedByMe)",
                "pageSize": 1000,
            }
            if token:
                params["pageToken"] = token
            page = drive("list", params)
            files += page["files"]
            token = page.get("nextPageToken")
            if not token:
                break
        require(all(f["ownedByMe"] and not f["shared"] for f in files), "permissions")
        require(
            sorted((p["name"], p["size"], p["sha256"]) for p in m["parts"])
            == sorted(
                (f["name"], int(f["size"]), f["sha256Checksum"])
                for f in files
                if f["name"].endswith(".aes")
            ),
            "parts",
        )
        require(
            {"restore.py", "verify.py", "RESTORE-zh.md"} <= {f["name"] for f in files},
            "tools",
        )


if __name__ == "__main__":
    os.umask(0o077)
    ok = False
    try:
        audit()
        ok = True
    finally:
        write(STATE / "audit.json", dict(checked=int(time.time()), ok=ok))
