"""Offline tests. Run in this directory using python -m unittest test_backup."""

import copy
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import serialization as s
from cryptography.hazmat.primitives.asymmetric import rsa

import snapshot
from monitor import disk_level, trend, update
from restore import recover, verify


class Tests(unittest.TestCase):
    def test_alerts(self):
        self.assertEqual([disk_level(x, 0) for x in (7, 10, 22, 30)], [3, 2, 1, 0])
        self.assertEqual(disk_level(26, 1), 1)
        self.assertEqual(disk_level(27, 1), 0)
        rows = [(2000000 - i * 86400, (26 + i) * 2**30, "same") for i in range(8)]
        self.assertTrue(trend(rows, 26))
        self.assertFalse(trend(rows[:7], 26))
        rows[-1] = (rows[-1][0], rows[-1][1], "other")
        self.assertFalse(trend(rows, 26))
        send = Mock()

        def status(issues):
            return dict(issues=issues, free=10, snapshot=100)

        old = update(100, {}, status(["disk2"]), send)
        old = update(150, old, status(["disk2"]), send)
        self.assertEqual(send.call_count, 1)
        old = update(200, old, status(["disk3"]), send)
        self.assertEqual(send.call_count, 2)
        old = update(300, old, status([]), send)
        old = update(400, old, status([]), send)
        self.assertEqual(send.call_count, 3)
        self.assertFalse(old["active"])

    def test_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            (d / "recovery-v2.pub").write_bytes(
                k.public_key().public_bytes(
                    s.Encoding.PEM, s.PublicFormat.SubjectPublicKeyInfo
                )
            )
            pwd = os.urandom(32).hex().encode()
            (d / "priv").write_bytes(
                k.private_bytes(
                    s.Encoding.PEM,
                    s.PrivateFormat.PKCS8,
                    s.BestAvailableEncryption(pwd),
                )
            )
            (d / "pass").write_bytes(pwd)
            sink = snapshot.Spool()
            sink.base = d
            key = os.urandom(32)
            raw = os.urandom(121)
            with (
                patch.object(snapshot, "HOME", d),
                patch.object(snapshot, "SIZE", 50),
                patch.object(
                    snapshot.shutil, "disk_usage", return_value=Mock(free=32 * 2**30)
                ),
            ):
                m = snapshot.encrypt(
                    io.BytesIO(raw), "hotday-20261215T112233Z", {}, sink, key
                )
            self.assertEqual(len(m["parts"]), 3)
            args = (d, d / "priv", d / "pass", d / (m["id"] + ".wrap"), d / "out")
            snapshot.write(d / "manifest.json", m)
            recover(*args)
            self.assertEqual((d / "out").read_bytes(), raw)
            self.assertRaises(FileExistsError, recover, *args)
            (d / "out").unlink()
            for what in ["short", "order", "tamper"]:
                a = copy.deepcopy(m)
                if what == "short":
                    a["parts"].pop()
                elif what == "order":
                    a["parts"].reverse()
                else:
                    a["bytes"] += 1
                self.assertRaises(ValueError, verify, a, key)
            (d / m["parts"][1]["name"]).write_bytes(b"broken")
            self.assertRaises(ValueError, recover, *args)
            self.assertFalse((d / "out").exists())
            (d / "pass").write_bytes(b"incorrect")
            self.assertRaises(ValueError, recover, *args)
