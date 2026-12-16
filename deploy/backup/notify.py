"""Deliver only fixed operational templates, never subprocess output or credentials."""

import ast
import smtplib
import ssl
import sys
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path


def settings(mail=False):
    tree = ast.parse(
        Path(
            "/srv/projects/hot-rank-web/" + ("tools/config.py" if mail else "config.py")
        ).read_text()
    )
    return {
        t.targets[0].id: ast.literal_eval(t.value)
        for t in tree.body
        if isinstance(t, ast.Assign)
        and isinstance(t.targets[0], ast.Name)
        and t.targets[0].id
        in ("EMAIL", "REDIS_HOST", "REDIS_PORT", "REDIS_DB", "REDIS_PASSWORD")
    }


def notify(title, body):
    to = Path("/var/lib/hotday-backup/recipient").read_text().strip()
    cfg = settings(True)["EMAIL"]
    cfg["host"] = Path("/var/lib/hotday-backup/smtp-host").read_text().strip()
    msg = EmailMessage()
    msg["From"] = cfg["user"]
    msg["To"] = to
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid()
    msg["Subject"] = "[HotDay] " + title
    msg.set_content(body + "\n\nHotDay 自动运维通知")
    context = ssl.create_default_context()
    with smtplib.SMTP(cfg["host"], int(cfg["port"]), timeout=18) as server:
        server.starttls(context=context)
        server.login(cfg["user"], cfg["password"])
        if server.send_message(msg):
            raise RuntimeError("recipient rejected")
    print("SMTP accepted", flush=True)


if __name__ == "__main__" and sys.argv[1:] == ["--test"]:
    notify(
        "告警通道测试",
        "这是你授权的 HotDay 测试邮件。当前没有触发故障。以后磁盘空间不足、备份或恢复验证失败时，会向此邮箱发送通知。无需回复。",
    )
