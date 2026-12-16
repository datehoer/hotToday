"""Mac login-agent: independent host heartbeat and monthly isolated recovery."""

import fcntl
import hashlib
import json
import os
import shlex
import shutil
import subprocess as sp
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from lab import exercise
from restore import recover, require

ROOT = Path(__file__).resolve().parent


def call(*args, timeout=45, **kw):
    from sshlib import ssh

    cmd = (
        "cd /opt/hotday-backup && PYTHONPATH=/srv/projects/hotToday/.venv/lib/python3.12/site-packages python3 -B bridge.py "
        + shlex.join(args)
    )
    if "stdout" not in kw:
        kw["stdout"] = sp.PIPE
    return ssh(cmd, timeout=timeout, check=True, **kw).stdout


def message(body):
    sp.run(
        [
            "/usr/bin/osascript",
            "-e",
            'display notification "' + body + '" with title "HotDay"',
        ],
        check=True,
        timeout=12,
    )


def ping():
    state = ROOT / "heartbeat.json"
    now = int(time.time())
    previous = json.loads(state.read_bytes()) if state.exists() else dict(ok=now)
    try:
        health = json.loads(call("health", timeout=30))
        require(abs(now - health["epoch"]) < 900, "monitor stale")
    except Exception:
        if now - previous["ok"] >= 900 and now - previous.get("notified", 0) >= 21600:
            message("超过 15 分钟未收到服务器监测数据，请检查网络和主机。")
            previous["notified"] = now
    else:
        if previous.get("notified"):
            message("服务器监测已恢复。")
        previous = dict(ok=now)
    state.write_text(json.dumps(previous))


def monthly():
    state = ROOT / "last.json"
    if (
        state.exists()
        and time.time() - json.loads(state.read_bytes())["time"] < 28 * 86400
    ):
        return
    r = json.loads(call("latest"))
    identity = r["id"]
    try:
        require(
            shutil.disk_usage(ROOT).free > r["size"] * 6 + 8 * 2**30, "lab free space"
        )
        with tempfile.TemporaryDirectory(dir=ROOT, prefix="download-") as td:
            d = Path(td)

            def get(name):
                require(
                    Path(name).name == name and name not in ("", ".", ".."),
                    "invalid name",
                )
                for n in range(3):
                    try:
                        with (d / name).open("wb") as out:
                            call("get", identity, name, stdout=out, timeout=1800)
                        return
                    except (sp.SubprocessError, OSError):
                        if n == 2:
                            raise
                        time.sleep(10)

            for name in ["manifest.json", "recovery-v2.pem", identity + ".wrap"]:
                get(name)
            body = (d / "manifest.json").read_bytes()
            require(
                hashlib.sha256(body).hexdigest() == r["manifest"], "manifest changed"
            )
            m = json.loads(body)
            require(
                m["id"] == identity
                and m["sha256"] == r["sha256"]
                and 0 < len(m["parts"]) <= 1000,
                "receipt mismatch",
            )
            with ThreadPoolExecutor(3) as pool:
                list(
                    pool.map(
                        get, [f"{identity}.{i:05d}.aes" for i in range(len(m["parts"]))]
                    )
                )
            recover(
                d,
                d / "recovery-v2.pem",
                Path.home() / ".local/share/hotday-keys/recovery-v2.pass",
                d / (identity + ".wrap"),
                d / "hotday.dump",
            )
            report = exercise(d)
            call("report", identity, input=json.dumps(report).encode(), timeout=180)
            state.write_text(json.dumps(dict(time=int(time.time()), report=report)))
    except Exception:
        message("自动恢复演练失败，请查看本机演练记录。")
        call("failed", identity)
        raise


if __name__ == "__main__":
    os.umask(0o077)
    action = sys.argv[1]
    with (ROOT / (action + ".lock")).open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        {"heartbeat": ping, "monthly": monthly}[action]()
