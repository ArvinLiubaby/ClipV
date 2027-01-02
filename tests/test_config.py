"""配置与快捷键解析单元测试。"""
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from clipv.config import (Config, ConfigError, DEFAULTS, config_dir, ensure_dir,
                          format_hotkey, parse_hotkey, socket_path)


class HotkeyParseTest(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(parse_hotkey("Super+V"), (["super"], "v"))
        self.assertEqual(parse_hotkey("ctrl+shift+f2"), (["ctrl", "shift"], "f2"))
        self.assertEqual(parse_hotkey("Alt+1"), (["alt"], "1"))

    def test_aliases(self):
        self.assertEqual(parse_hotkey("Meta+V"), (["super"], "v"))
        self.assertEqual(parse_hotkey("Win+V"), (["super"], "v"))
        self.assertEqual(parse_hotkey("Control+Alt+V"), (["ctrl", "alt"], "v"))

    def test_errors(self):
        for bad in ("V", "Super+", "Super+Bogus", "Ctrl+Ctrl+V", "+V", ""):
            with self.assertRaises(ValueError):
                parse_hotkey(bad)

    def test_format(self):
        self.assertEqual(format_hotkey(["super"], "v"), "Super+V")
        self.assertEqual(format_hotkey(["ctrl", "shift"], "f2"), "Ctrl+Shift+F2")


class ConfigFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "config.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_load_creates_default_file(self):
        cfg = Config.load(self.path)
        self.assertTrue(os.path.exists(self.path))
        self.assertEqual(cfg.get("history.max_items"), 100)
        self.assertEqual(cfg.get("ui.theme"), "auto")

    def test_set_validates_and_persists(self):
        cfg = Config.load(self.path)
        cfg.set("history.max_items", "5")
        cfg.set("ignore.apps", "Foo, Bar baz")
        cfg.set("hotkey.toggle", "ctrl+shift+v")
        fresh = Config.load(self.path)
        self.assertEqual(fresh.get("history.max_items"), 5)
        self.assertEqual(fresh.get("ignore.apps"), ["foo", "bar", "baz"])
        self.assertEqual(fresh.get("hotkey.toggle"), "Ctrl+Shift+V")

    def test_set_many_validates_before_one_write_and_rolls_back(self):
        cfg = Config.load(self.path)
        with patch.object(cfg, "save", wraps=cfg.save) as save:
            with self.assertRaises(ConfigError):
                cfg.set_many({"ui.width": 480, "ui.height": 419})
            save.assert_not_called()
            self.assertEqual(cfg.get("ui.width"), 0)
            changes = cfg.set_many({"ui.width": "480", "ui.height": 620,
                                    "privacy.skip_sensitive": "yes"})
            save.assert_called_once_with()
        self.assertEqual(changes["ui.width"], 480)
        self.assertIs(changes["privacy.skip_sensitive"], True)
        with patch("clipv.config.os.replace", side_effect=OSError("mock")):
            with self.assertRaises(OSError):
                cfg.set_many({"ui.width": 720, "privacy.skip_sensitive": False})
        for key, value in changes.items():
            self.assertEqual(cfg.get(key), value)
            self.assertEqual(Config.load(self.path).get(key), value)

    def test_panel_dimensions_are_auto_or_in_range(self):
        cfg = Config.load(self.path)
        for key, low, high in (("ui.width", 360, 1440), ("ui.height", 420, 1600)):
            for value in (0, low, high):
                self.assertEqual(cfg.set(key, value), value)
            for invalid in (False, -1, 1, low - 1, high + 1):
                with self.subTest(key=key, invalid=invalid), self.assertRaises(ConfigError):
                    cfg.set(key, invalid)

    def test_set_invalid_raises(self):
        cfg = Config.load(self.path)
        with self.assertRaises(ConfigError):
            cfg.set("ui.theme", "neon")
        with self.assertRaises(ConfigError):
            cfg.set("hotkey.toggle", "V")
        with self.assertRaises(ConfigError):
            cfg.set("not.exist", 1)

    def test_reload_if_changed(self):
        cfg = Config.load(self.path)
        with open(self.path, encoding="utf-8") as fh:
            data = json.loads(fh.read())
        data["history"]["max_items"] = 42
        time.sleep(0.01)
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.utime(self.path, (time.time() + 2, time.time() + 2))
        self.assertTrue(cfg.reload_if_changed())
        self.assertEqual(cfg.get("history.max_items"), 42)
        self.assertFalse(cfg.reload_if_changed())

    def test_broken_file_falls_back(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{ not json")
        cfg = Config.load(self.path)
        self.assertTrue(cfg.load_error)
        self.assertEqual(cfg.get("history.max_items"), DEFAULTS["history"]["max_items"])

    def test_invalid_section_and_fields_use_defaults(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"ui": 1, "history": {"max_items": None, "max_item_kb": 23},
                       "paste": {"auto_paste": "false"}, "plugin": {"x": 3}}, f)
        cfg = Config.load(self.path)
        self.assertTrue(cfg.load_error)
        self.assertEqual(cfg.get("ui.theme"), "auto")
        self.assertIs(cfg.get("paste.auto_paste"), False)
        self.assertEqual(cfg.get("history.max_items"), 100)
        self.assertEqual(cfg.get("history.max_item_kb"), 23)
        self.assertEqual(cfg.get("plugin.x"), 3)
        for invalid in (True, -5, [], 0.5, float("inf")):
            with self.assertRaises(ConfigError):
                cfg.set("history.max_items", invalid)

    def test_bad_reload_preserves_live_values_and_does_not_overwrite_file(self):
        cfg = Config.load(self.path)
        cfg.set("paste.auto_paste", False)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('{"history":null}')
        cfg.loaded_mtime = 0
        self.assertFalse(cfg.reload_if_changed())
        self.assertTrue(cfg.load_error)
        self.assertFalse(cfg.get("paste.auto_paste"))
        with open(self.path, encoding="utf-8") as f:
            self.assertIsNone(json.load(f)["history"])

    def test_save_failure_rolls_back_and_keeps_shared_directory_mode(self):
        os.chmod(self.tmp.name, 0o750)
        cfg = Config.load(self.path)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.tmp.name).st_mode & 0o777, 0o750)
        with patch("clipv.config.os.replace", side_effect=OSError("mock")):
            with self.assertRaises(OSError):
                cfg.set("history.max_items", 500)
        self.assertEqual(cfg.get("history.max_items"), 100)
        self.assertEqual(os.listdir(self.tmp.name), ["config.json"])
        self.assertEqual(Config.load(self.path).get("history.max_items"), 100)

    def test_private_directory_and_untrusted_old_tmp(self):
        with patch.dict(os.environ, XDG_CONFIG_HOME=self.tmp.name):
            os.mkdir(config_dir())
            os.chmod(config_dir(), 0o755)
            ensure_dir(config_dir())
            self.assertEqual(os.stat(config_dir()).st_mode & 0o777, 0o700)
        victim = os.path.join(self.tmp.name, "victim")
        with open(victim, "w", encoding="utf-8") as f:
            f.write("保留")
        os.symlink(victim, self.path + ".tmp")
        Config.load(self.path).set("paste.auto_paste", "false")
        self.assertIs(Config.load(self.path).get("paste.auto_paste"), False)
        with open(victim, encoding="utf-8") as f:
            self.assertEqual(f.read(), "保留")

    def test_corrupt_input_and_recovery(self):
        cfg = Config.load(self.path)
        cfg.set("ui.theme", "dark")
        for raw in (b"\xff", b"[" * 2000, b'{"storage":{"path":"\\ud800"}}',
                    b'{"history":{"max_items":1e999}}', b'{"paste":{"auto_paste":"maybe"}}'):
            with self.subTest(raw=raw[:60]):
                with open(self.path, "wb") as f:
                    f.write(raw)
                stamp = cfg.loaded_mtime + 1
                os.utime(self.path, (stamp, stamp))
                self.assertFalse(cfg.reload_if_changed())
                self.assertTrue(cfg.load_error)
                self.assertEqual(cfg.get("ui.theme"), "dark")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('{"ui":{"theme":"light"}}')
        self.assertTrue(cfg.reload_if_changed())
        self.assertFalse(cfg.load_error)
        self.assertEqual(cfg.get("ui.theme"), "light")

    def test_db_path_follows_storage_setting(self):
        cfg = Config.load(self.path)
        custom = os.path.join(self.tmp.name, "custom.db")
        cfg.set("storage.path", custom)
        self.assertEqual(cfg.db_path(), custom)

    def test_socket_path_sane(self):
        path = socket_path()
        self.assertTrue(path.endswith(".sock"))
        self.assertLess(len(path), 100)  # Unix socket 路径长度限制


if __name__ == "__main__":
    unittest.main()
