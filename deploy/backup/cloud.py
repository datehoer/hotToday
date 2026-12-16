"""Owner-only, create-only Drive storage for encrypted backups."""

import json
import subprocess as sp
import tempfile
import time
from pathlib import Path

from restore import digest, require

gws = str(Path.home() / ".npm-global/bin/gws")
fields = "id,name,mimeType,webViewLink,shared,permissions(type,role),trashed,parents,sha256Checksum,size,ownedByMe"


def drive(action, params, *opts):
    p = sp.run(
        [gws, "drive", "files", action, "--params", json.dumps(params), *opts],
        capture_output=True,
        text=True,
        timeout=240,
    )
    if p.returncode:
        raise OSError("Drive " + action + " failed")
    return json.loads(p.stdout)


def private(fid, parent=None):
    r = drive("get", {"fileId": fid, "fields": fields})
    require(
        not r["trashed"]
        and r["ownedByMe"]
        and not r["shared"]
        and r["permissions"] == [{"type": "user", "role": "owner"}],
        "Drive permission",
    )
    if parent:
        require(r["parents"] == [parent], "unexpected parent")
    return r


def find(parent, name):
    require(Path(name).name == name and "'" not in name and "\\" not in name, "name")
    rows = drive(
        "list",
        {
            "q": f"trashed=false and '{parent}' in parents and name='{name}'",
            "fields": "nextPageToken,files(id,name)",
        },
    )
    require(len(rows["files"]) < 2 and not rows.get("nextPageToken"), "duplicate")
    return rows["files"][0]["id"] if rows["files"] else None


def folder(parent, name):
    private(parent)
    mt = "application/vnd.google-apps.folder"
    fid = (
        find(parent, name)
        or drive(
            "create",
            {"fields": "id"},
            "--json",
            json.dumps(dict(name=name, parents=[parent], mimeType=mt)),
        )["id"]
    )
    f = private(fid, parent)
    require(f["mimeType"] == mt and f["name"] == name, "folder")
    return f


def retry(fn):
    for n in range(4):
        try:
            return fn()
        except (OSError, sp.TimeoutExpired):
            if n == 3:
                raise
            time.sleep(3 * 2**n)


def upload(parent, path):
    name = path.name
    size = path.stat().st_size
    import hashlib

    with path.open("rb") as f:
        checksum = hashlib.file_digest(f, "sha256").hexdigest()

    def send():
        private(parent)
        fid = find(parent, name)
        if not fid:
            r = sp.run(
                [
                    gws,
                    "drive",
                    "files",
                    "create",
                    "--params",
                    '{"fields":"id"}',
                    "--json",
                    json.dumps(dict(name=name, parents=[parent])),
                    "--upload",
                    name,
                    "--upload-content-type",
                    "application/octet-stream",
                ],
                cwd=path.parent,
                capture_output=True,
                timeout=240,
            )
            if r.returncode:
                raise OSError("Drive upload failed")
            fid = json.loads(r.stdout)["id"]
        row = private(fid, parent)
        require(
            row["name"] == name
            and row["sha256Checksum"] == checksum
            and int(row["size"]) == size,
            "remote mismatch",
        )
        return row

    return retry(send)


def media(row):
    def get():
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "part"
            p = sp.run(
                [
                    gws,
                    "drive",
                    "files",
                    "get",
                    "--params",
                    json.dumps({"fileId": row["id"], "alt": "media"}),
                    "--output",
                    dst.name,
                ],
                cwd=td,
                capture_output=True,
                timeout=240,
            )
            if p.returncode:
                raise OSError("readback failed")
            b = dst.read_bytes() if dst.exists() else p.stdout
            # The CLI writes JSON to stdout with an extra LF if the object lacked one.
            if (
                not dst.exists()
                and row["mimeType"] == "application/json"
                and len(b) == int(row["size"]) + 1
                and b.endswith(b"\n")
            ):
                b = b[:-1]
            require(
                len(b) == int(row["size"]) and digest(b) == row["sha256Checksum"],
                "readback digest",
            )
            return b

    return retry(get)


def put(parent, path):
    r = upload(parent, path)
    require(media(r) == path.read_bytes(), "readback")
    return r


def putbytes(parent, name, data):
    if name.endswith(".json"):
        data = (json.dumps(json.loads(data), indent=2, sort_keys=True) + "\n").encode()
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / name
        p.write_bytes(data)
        return put(parent, p)


def fetch(parent, name):
    fid = find(parent, name)
    require(fid, "missing " + name)
    r = private(fid, parent)
    require(r["name"] == name, "name")
    return media(r)
