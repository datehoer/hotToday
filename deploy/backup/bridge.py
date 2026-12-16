"""Read latest encrypted objects for the Mac rehearsal and publish its verified receipt."""

import json
import os
import re
import sys
import time

from cloud import fetch, private, putbytes
from restore import require
from snapshot import STATE, write


def main():
    os.umask(0o077)
    cmd = sys.argv[1]
    cfg = json.loads((STATE / "dest.json").read_bytes())
    if cmd == "health":
        print((STATE / "status.json").read_text())
        return
    latest = json.loads((STATE / "latest.json").read_bytes())
    if cmd == "latest":
        print(json.dumps(latest))
        return
    identity = latest["id"]
    require(
        sys.argv[2] == identity and re.fullmatch(r"hotday-\d{8}T\d{6}Z", identity),
        "snapshot changed",
    )
    parent = latest["folder"]
    if cmd == "failed":
        (STATE / "lab.failed").touch()
        return
    private(parent, cfg["root"])
    if cmd == "report":
        report = json.load(sys.stdin)
        require(
            report["id"] == identity
            and report["sha256"] == latest["sha256"]
            and report["tables"] >= 143
            and report["rows"] > 0
            and report["windows"] in [1, 2],
            "report",
        )
        require(
            set(report)
            <= set(
                "id sha256 tables rows indexes boards day_packs topics missing_embeddings windows articles versions datasets attachments".split()
            ),
            "report fields",
        )
        receipt = dict(**report, verified=int(time.time()))
        putbytes(
            parent,
            "RESTORED.json",
            json.dumps(report, sort_keys=True, indent=2).encode(),
        )
        write(STATE / "lab.json", receipt)
        (STATE / "lab.failed").unlink(missing_ok=True)
        print("rehearsal recorded")
        return
    require(cmd == "get", "unknown action")
    name = sys.argv[3]
    if name in (identity + ".wrap", "recovery-v2.pem"):
        parent = cfg["keys"]
    else:
        require(
            name == "manifest.json" or re.fullmatch(identity + r"\.\d{5}\.aes", name),
            "name",
        )
    sys.stdout.buffer.write(fetch(parent, name))


if __name__ == "__main__":
    main()
