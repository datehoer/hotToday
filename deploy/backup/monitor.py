"""Five-minute checks, deduplicated alerts and sanitized status for the ops UI."""

import fcntl
import json
import os
import subprocess as sp
import sys
import time
from contextlib import closing

import psycopg2

from notify import notify
from snapshot import PG, STATE, write

GIB = 1024**3
HOUR = 3600
LABELS = {
    "disk1": "空间预警，低于 25 GiB",
    "disk2": "空间危险，低于 16 GiB",
    "disk3": "空间紧急，低于 8 GiB",
    "inodes": "可用文件节点不足 5%",
    "stale": "最近验证快照超过 26 小时或缺失",
    "site": "配置备份过期或缺失",
    "lab": "完整演练逾期或失败",
    "capacity": "数据库采样过期或查询失败",
    "window": "索引轮换失败或停用",
    "backup": "备份服务失败或停用",
    "forecast": "预计 14 天内低于 16 GiB",
    "drive": "归档完整性或权限复查失败",
}


def read(name):
    try:
        return json.loads((STATE / (name + ".json")).read_bytes())
    except (OSError, ValueError):
        return {}


def disk_level(free, previous):
    level = 3 if free < 8 else 2 if free < 16 else 1 if free < 25 else 0
    if level < previous and free < [0, 27, 18, 10][previous]:
        return previous
    return level


def trend(rows, free):
    if len(rows) < 8 or not all(r[1] and r[2:] == rows[0][2:] for r in rows):
        return False
    if not all(20 * HOUR < rows[i][0] - rows[i + 1][0] < 28 * HOUR for i in range(7)):
        return False
    rate = (rows[-1][1] - rows[0][1]) / 7 / GIB
    return rate > 0 and free - 14 * rate < 16


def service(name):
    s = sp.run(
        ["systemctl", "show", name + ".service", "-p", "Result", "--value"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    return (
        s.returncode == 0
        and s.stdout.strip() == "success"
        and sp.run(
            ["systemctl", "is-active", "--quiet", name + ".timer"], timeout=5
        ).returncode
        == 0
    )


def checks(now, old):
    fs = os.statvfs("/")
    free = fs.f_bavail * fs.f_frsize / GIB
    previous = old.get("level", 0)
    level = disk_level(free, previous)
    issues = set()
    if fs.f_files and fs.f_favail < 0.05 * fs.f_files:
        issues.add("inodes")
    if level and (level > 1 or old.get("level") == 1):
        issues.add("disk" + str(level))
    try:
        with (
            closing(psycopg2.connect(**PG, options="-c statement_timeout=5000")) as c,
            c.cursor() as cur,
        ):
            cur.execute("""SELECT extract(epoch from sampled_at)::bigint,free_bytes,mount_device,mount_host,total_bytes
                FROM rank_store.capacity_daily WHERE sampled_at>='2026-12-16 02:00 UTC' ORDER BY day_utc DESC LIMIT 8""")
            rows = cur.fetchall()
            if trend(rows, free):
                issues.add("forecast")
            cur.execute(
                "select extract(epoch from max(sampled_at))::bigint from rank_store.capacity_daily"
            )
            age = now - cur.fetchone()[0]
            if not 0 <= age <= 30 * HOUR or not service("hottoday-capacity"):
                issues.add("capacity")
    except Exception:
        issues.add("capacity")
    latest = read("latest")
    site = read("site")
    lab = read("lab")
    audit = read("audit")
    if not 0 <= now - latest.get("epoch", 0) <= 26 * HOUR:
        issues.add("stale")
    if not 0 <= now - site.get("epoch", 0) <= 26 * HOUR:
        issues.add("site")
    if now - lab.get("verified", 0) > 35 * 24 * HOUR or (STATE / "lab.failed").exists():
        issues.add("lab")
    if not service("hottoday-window"):
        issues.add("window")
    if not service("hotday-backup"):
        issues.add("backup")
    if now - audit.get("checked", 0) > 2 * HOUR or not audit.get("ok"):
        issues.add("drive")
    return dict(
        epoch=now,
        free=round(free, 2),
        level=level,
        snapshot=latest.get("epoch"),
        verified=latest.get("verified"),
        site=site.get("verified"),
        lab=lab.get("verified"),
        issues=sorted(issues),
    )


def update(now, old, new, send):
    issues = set(new["issues"])
    previous = set(old.get("active", []))
    cleared = previous - issues
    pending = cleared - set(old.get("clearing", []))
    if any(code.startswith("disk") for code in issues):
        pending = {code for code in pending if not code.startswith("disk")}
    active = issues | pending
    changed = issues - previous
    if (
        changed
        or previous - active
        or (active and now - old.get("sent", 0) >= 6 * HOUR)
    ):
        text = (
            "\n".join(LABELS[k] for k in sorted(active)) or "所有已触发的告警已解除。"
        )
        date = (
            time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(new["snapshot"]))
            if new["snapshot"]
            else "暂无"
        )
        send(
            "运维告警" if active else "运行恢复",
            f"{text}\n主机可用空间 {new['free']} GiB\n最近验证快照 {date}",
        )
        new["sent"] = now
    else:
        new["sent"] = old.get("sent", 0)
    new.update(active=sorted(active), clearing=sorted(pending))
    return new


def main():
    os.umask(0o077)
    with (STATE / "monitor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = read("monitor")
        now = int(time.time())
        new = checks(now, old)
        write(STATE / "status.json", new)
        if "--preview" in sys.argv:
            print(json.dumps(new))
            return
        write(STATE / "monitor.json", update(now, old, new, notify))


if __name__ == "__main__":
    main()
