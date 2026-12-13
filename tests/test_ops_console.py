"""Offline checks for paged ops configuration and source-specific chats."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

CONFIG = SimpleNamespace(PROXIES={}, PG_DB="", PG_HOST="", PG_PORT=0, PG_USER="", PG_PASSWORD="")
with patch.dict(sys.modules, {"config": CONFIG}):
    import plugins
    import repair
    import task


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.enterContext(patch.object(plugins, "SOURCES_DIR", self.root))
        self.enterContext(patch.object(plugins, "PROXIES", {"pool": "http://user:secret@localhost"}))
        for key in ("one", "two", "three", "broken", "_private"):
            path = self.root / key
            path.mkdir()
            if key != "broken":
                (path / "source.yaml").write_text(
                    f"key: {key}\nname: Example {key}\nproxy: pool\n"
                    "fetch: {type: json, url: 'https://example.org/?token=private'}\n"
                    "extract: {list: data, fields: {title: title, url: url, heat: heat}}\n",
                    encoding="utf8")

    def test_only_opens_asked_page_and_does_not_list_models(self):
        with patch.object(plugins, "_load", wraps=plugins._load) as load, \
                patch.dict(sys.modules, {"repair": None}):
            page = task.read_config("sources", 2, 2)
        self.assertEqual([c.args[0].name for c in load.call_args_list], ["three", "two"])
        self.assertEqual((page["total"], page["matches"], page["page"]), (4, 4, 2))
        self.assertEqual(page["proxies"]["pool"], "http://***@localhost")
        self.assertEqual(page["sources"][0]["target"], "https://example.org/?token=***")
        self.assertNotIn("repair", page)

    def test_search_before_paging_clamps_and_preserves_bad_configs(self):
        self.assertEqual(task.read_config("sources", 99, 2)["page"], 2)
        self.assertEqual(task.read_config("sources", 5, 1, "missing")["sources"], [])
        result = task.read_config("sources", 2, 1, "BROK")
        self.assertEqual(result["matches"], 1)
        self.assertEqual(result["page"], 1)
        self.assertIn("error", result["sources"][0])
        users = task.read_config("usage")["usage"]["pool"]
        self.assertEqual([s["key"] for s in users], ["one", "three", "two"])
        self.assertTrue(all(set(s) == {"key", "name", "enabled"} for s in users))

    def test_repair_tab_skips_manifests_and_full_cli_still_reports_both(self):
        fake = Mock()
        fake.settings.return_value = {"model": "demo"}
        with patch.dict(sys.modules, {"repair": fake}):
            with patch.object(plugins, "source_folders", side_effect=AssertionError):
                self.assertEqual(task.read_config("repair"), {"repair": {"model": "demo"}})
            self.assertEqual(set(task.read_config()), {"sources", "proxies", "keep_days", "repair"})

    def test_target_is_bound_on_creation_and_cannot_be_switched(self):
        cur = Mock()
        cur.fetchone.return_value = (7,)
        self.assertEqual(repair.say(cur, None, "Please optimize", "demo", "one"), 7)
        event = cur.execute.call_args.args[1][4].adapted[0]
        self.assertEqual(event["target"], "one")
        for target in ("", "../one", "nonexistent", "x" * 41):
            with self.assertRaises(ValueError):
                repair.say(cur, None, "hello", "demo", target)
        with self.assertRaises(ValueError):
            repair.say(cur, 7, "hello", "demo", "two")
        cur.fetchone.return_value = ("thinking", None, [], 0, "one")
        chat = repair.Chat(cur, 7, 600)
        self.assertIn("不能切换", chat.open_source("two"))
        self.assertIsNone(chat.key)
        cur.fetchall.return_value = [("one", "ok", 25)]
        with patch.object(plugins, "_load", wraps=plugins._load) as load:
            prompt = repair.chat_prompt(cur, chat.target)
        self.assertIn("Example one", prompt)
        self.assertNotIn("Example two", prompt)
        self.assertEqual(load.call_count, 1)

    def test_general_chat_remains_unrestricted(self):
        cur = Mock()
        cur.fetchone.return_value = (8,)
        repair.say(cur, None, "Add a new source", "demo")
        event = cur.execute.call_args.args[1][4].adapted[0]
        self.assertNotIn("target", event)
