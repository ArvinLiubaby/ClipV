"""Wayland 支持相关单元测试（不依赖 GUI 库）。

覆盖：
- wlclip：MIME 图片挑选、wl-paste 调用参数、超时/超限；
- images.save_image_bytes：PNG 原字节直存与去重；
- cli.cmd_ingest：CLIPBOARD_TYPE/STATE 解析、图片优先、敏感内容跳过、
  图片文件 URI 转存、守护进程离线回退存储；
- GNOME 自定义快捷键：install/remove 与 de_binds_toggle 检测。
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from clipv import cli, images, wlclip

PNG_RAW = wlclip.PNG_SIGNATURE + b"\x00\x00\x00\rIHDR" + b"\x00" * 16

GNOME_MEDIA = cli._GNOME_MEDIA_SCHEMA
GNOME_CUSTOM_ROOT = cli._GNOME_CUSTOM_ROOT
GNOME_CUSTOM0 = GNOME_CUSTOM_ROOT + "custom0/"
GNOME_ENTRY0 = cli._gnome_entry_schema(GNOME_CUSTOM0)


class WlclipTest(unittest.TestCase):
    def test_preferred_image_mime_png_first(self):
        self.assertEqual(
            wlclip.preferred_image_mime(["text/plain", "image/jpeg", "image/png"]),
            "image/png")

    def test_preferred_image_mime_other_format(self):
        self.assertEqual(
            wlclip.preferred_image_mime(["text/html", "image/webp", "text/plain"]),
            "image/webp")

    def test_preferred_image_mime_ignores_svg(self):
        self.assertIsNone(
            wlclip.preferred_image_mime(["image/svg+xml", "text/plain"]))

    def test_preferred_image_mime_unknown_image(self):
        self.assertEqual(wlclip.preferred_image_mime(["image/avif"]), "image/avif")

    def test_preferred_image_mime_empty(self):
        self.assertIsNone(wlclip.preferred_image_mime([]))

    def test_list_types_parses_lines(self):
        proc = subprocess.CompletedProcess(
            [], 0, b"text/plain;charset=utf-8\nimage/png\n", b"")
        with mock.patch.object(wlclip, "wl_paste_path",
                               return_value="/usr/bin/wl-paste"), \
                mock.patch.object(wlclip, "_run", return_value=proc.stdout):
            self.assertEqual(wlclip.list_types(),
                             ["text/plain;charset=utf-8", "image/png"])

    def test_list_types_without_tool(self):
        with mock.patch.object(wlclip, "wl_paste_path", return_value=None):
            self.assertEqual(wlclip.list_types(), [])

    def test_list_types_failure_returns_empty(self):
        with mock.patch.object(wlclip, "wl_paste_path",
                               return_value="/usr/bin/wl-paste"), \
                mock.patch.object(wlclip, "_run", return_value=None):
            self.assertEqual(wlclip.list_types(), [])

    def test_fetch_text_adds_no_newline(self):
        with mock.patch.object(wlclip, "wl_paste_path",
                               return_value="/usr/bin/wl-paste"), \
                mock.patch.object(wlclip, "_run", return_value=b"hi") as run_mock:
            out = wlclip.fetch("text/plain;charset=utf-8")
        self.assertEqual(out, b"hi")
        argv = run_mock.call_args.args[0]
        self.assertIn("--no-newline", argv)
        self.assertEqual(argv[-2:], ["--type", "text/plain;charset=utf-8"])

    def test_fetch_image_has_no_newline_flag(self):
        with mock.patch.object(wlclip, "wl_paste_path",
                               return_value="/usr/bin/wl-paste"), \
                mock.patch.object(wlclip, "_run", return_value=PNG_RAW) as run_mock:
            out = wlclip.fetch("image/png")
        self.assertEqual(out, PNG_RAW)
        argv = run_mock.call_args.args[0]
        self.assertNotIn("--no-newline", argv)
        self.assertEqual(argv[-2:], ["--type", "image/png"])

    def test_fetch_over_limit_returns_none(self):
        with mock.patch.object(wlclip, "wl_paste_path",
                               return_value="/usr/bin/wl-paste"), \
                mock.patch.object(wlclip, "_run", return_value=b"12345"):
            self.assertIsNone(wlclip.fetch("image/png", max_bytes=3))

    def test_is_image_mime(self):
        self.assertTrue(wlclip.is_image_mime("image/png"))
        self.assertTrue(wlclip.is_image_mime("image/jpeg;foo=bar"))
        self.assertFalse(wlclip.is_image_mime("image/svg+xml"))
        self.assertFalse(wlclip.is_image_mime("text/plain"))
        self.assertFalse(wlclip.is_image_mime(""))


class SaveImageBytesTest(unittest.TestCase):
    def _env(self, tmp: str):
        return mock.patch.dict(os.environ, {"XDG_DATA_HOME": tmp})

    def test_png_bytes_stored_direct_and_deduped(self):
        with tempfile.TemporaryDirectory() as tmp, self._env(tmp):
            path = images.save_image_bytes(PNG_RAW)
            self.assertIsNotNone(path)
            self.assertTrue(path.startswith(
                os.path.join(tmp, "clipv", "images")))
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), PNG_RAW)
            self.assertEqual(images.save_image_bytes(PNG_RAW), path)

    def test_invalid_or_empty_bytes_return_none(self):
        with tempfile.TemporaryDirectory() as tmp, self._env(tmp):
            self.assertIsNone(images.save_image_bytes(b""))
            self.assertIsNone(images.save_image_bytes(b"not-an-image-data"))


class IngestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {
            "XDG_DATA_HOME": self.tmp.name,
            "XDG_CONFIG_HOME": os.path.join(self.tmp.name, "config"),
            "XDG_STATE_HOME": os.path.join(self.tmp.name, "state"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, raw=b"", state="data", mime="", types=None, fetch=None,
             ipc_side_effect=None):
        calls = []

        def fake_call(request, timeout=5):
            calls.append(request)
            return {"ok": True}

        if ipc_side_effect is not None:
            fake_call = ipc_side_effect
        env = {"CLIPBOARD_STATE": state, "CLIPBOARD_TYPE": mime}
        stdin = SimpleNamespace(buffer=io.BytesIO(raw))
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(cli.sys, "stdin", stdin), \
                mock.patch.object(cli.ipc, "call", side_effect=fake_call), \
                mock.patch.object(cli.wlclip, "list_types",
                                  return_value=list(types or [])), \
                mock.patch.object(cli.wlclip, "fetch", return_value=fetch) as fetch_mock:
            rc = cli.cmd_ingest(None)
        return rc, calls, fetch_mock

    def test_text_captured(self):
        rc, calls, fetch_mock = self._run(raw=b"hello wayland",
                                          mime="text/plain;charset=utf-8")
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [{"cmd": "add", "content": "hello wayland",
                                  "kind": "text"}])
        fetch_mock.assert_not_called()

    def test_png_image_direct_store(self):
        rc, calls, _ = self._run(raw=PNG_RAW, mime="image/png")
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["cmd"], "add")
        self.assertEqual(calls[0]["kind"], "image")
        path = calls[0]["content"]
        self.assertTrue(os.path.isfile(path))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), PNG_RAW)

    def test_sensitive_state_skipped(self):
        rc, calls, _ = self._run(raw=b"secret", state="sensitive",
                                 mime="text/plain")
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])

    def test_nil_state_skipped(self):
        rc, calls, _ = self._run(state="nil")
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])

    def test_text_path_prefers_offered_image(self):
        rc, calls, fetch_mock = self._run(
            raw=b"alt text", mime="text/plain",
            types=["text/plain", "image/png"], fetch=PNG_RAW)
        self.assertEqual(rc, 0)
        fetch_mock.assert_called_once_with("image/png")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["kind"], "image")
        self.assertTrue(os.path.isfile(calls[0]["content"]))

    def test_uri_list_image_file(self):
        src = os.path.join(self.tmp.name, "photo.png")
        with open(src, "wb") as fh:
            fh.write(b"fake")
        stored = os.path.join(self.tmp.name, "stored.png")
        with mock.patch.object(cli, "save_image_file", return_value=stored) as sif:
            rc, calls, _ = self._run(
                raw=f"file://{src}\n".encode(), mime="text/uri-list")
        self.assertEqual(rc, 0)
        sif.assert_called_once_with(src)
        self.assertEqual(calls[0]["kind"], "image")
        self.assertEqual(calls[0]["content"], stored)

    def test_blank_text_ignored(self):
        rc, calls, _ = self._run(raw=b"  \n\t", mime="text/plain")
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])

    def test_unknown_binary_ignored(self):
        rc, calls, _ = self._run(raw=b"\xff\xfe\x00\x01", mime="")
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])

    def test_fallback_store_when_daemon_down(self):
        def fail_call(request, timeout=5):
            raise cli.ipc.IpcNotRunning("down")

        stdin = SimpleNamespace(buffer=io.BytesIO(b"offline text"))
        with mock.patch.dict(os.environ, {"CLIPBOARD_STATE": "data",
                                          "CLIPBOARD_TYPE": "text/plain"}), \
                mock.patch.object(cli.sys, "stdin", stdin), \
                mock.patch.object(cli.ipc, "call", side_effect=fail_call), \
                mock.patch.object(cli.wlclip, "list_types", return_value=[]):
            rc = cli.cmd_ingest(None)
        self.assertEqual(rc, 0)
        config = cli.Config.load()
        store = cli.open_store(config)
        try:
            entries = store.list()
            self.assertEqual([e.content for e in entries], ["offline text"])
        finally:
            store.close()


class GnomeShortcutTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backup_path = os.path.join(self.tmp.name, "shortcut-backup.json")

    def test_gsettings_get_strips_gvariant_annotation(self):
        proc = SimpleNamespace(returncode=0, stdout="@as []\n")
        with mock.patch.object(cli.subprocess, "run", return_value=proc):
            self.assertEqual(
                cli._gsettings_get(GNOME_MEDIA, "custom-keybindings"), [])

    def test_de_binds_toggle_gnome_bound(self):
        table = {
            (GNOME_MEDIA, "custom-keybindings"): [GNOME_CUSTOM0],
            (GNOME_ENTRY0, "binding"): "<Super>v",
            (GNOME_ENTRY0, "command"): "/usr/bin/clipv toggle",
        }
        with mock.patch.object(cli.shutil, "which",
                               return_value="/usr/bin/gsettings"), \
                mock.patch.object(cli, "_gsettings_get",
                                  side_effect=lambda s, k: table.get((s, k))), \
                mock.patch.dict(os.environ,
                                {"XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}):
            self.assertTrue(cli.de_binds_toggle("Super+V"))

    def test_de_binds_toggle_gnome_other_binding(self):
        table = {
            (GNOME_MEDIA, "custom-keybindings"): [GNOME_CUSTOM0],
            (GNOME_ENTRY0, "binding"): "<Super>c",
            (GNOME_ENTRY0, "command"): "/usr/bin/clipv toggle",
        }
        with mock.patch.object(cli.shutil, "which",
                               return_value="/usr/bin/gsettings"), \
                mock.patch.object(cli, "_gsettings_get",
                                  side_effect=lambda s, k: table.get((s, k))), \
                mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}):
            self.assertFalse(cli.de_binds_toggle("Super+V"))

    def test_install_gnome_creates_entry(self):
        sets = []

        def fake_set(schema, key, value):
            sets.append((schema, key, value))
            return True

        table = {(GNOME_MEDIA, "custom-keybindings"): []}
        with mock.patch.object(cli, "_gsettings_get",
                               side_effect=lambda s, k: table.get((s, k))), \
                mock.patch.object(cli, "_gsettings_set", side_effect=fake_set), \
                mock.patch.object(cli, "_STATE_KEYS_BACKUP", self.backup_path), \
                mock.patch.object(cli.cfg_mod, "state_dir",
                                  return_value=self.tmp.name):
            rc = cli._shortcut_install_gnome("Super+V", "/usr/bin/clipv")
        self.assertEqual(rc, 0)
        list_sets = [c for c in sets if c[1] == "custom-keybindings"]
        self.assertEqual(len(list_sets), 1)
        self.assertIn(GNOME_CUSTOM0, list_sets[0][2])
        fields = {k: v for s, k, v in sets if s == GNOME_ENTRY0}
        self.assertEqual(fields["binding"], "'<Super>v'")
        self.assertIn("clipv toggle", fields["command"])
        with open(self.backup_path, "r", encoding="utf-8") as fh:
            backup = json.load(fh)
        self.assertEqual(backup, {"desktop": "gnome", "action": "created",
                                  "path": GNOME_CUSTOM0})

    def test_install_gnome_modifies_existing_entry(self):
        sets = []

        def fake_set(schema, key, value):
            sets.append((schema, key, value))
            return True

        table = {
            (GNOME_MEDIA, "custom-keybindings"): [GNOME_CUSTOM0],
            (GNOME_ENTRY0, "command"): "/old/bin/clipv toggle",
            (GNOME_ENTRY0, "binding"): "<Super>v",
            (GNOME_ENTRY0, "name"): "旧名称",
        }
        with mock.patch.object(cli, "_gsettings_get",
                               side_effect=lambda s, k: table.get((s, k))), \
                mock.patch.object(cli, "_gsettings_set", side_effect=fake_set), \
                mock.patch.object(cli, "_STATE_KEYS_BACKUP", self.backup_path), \
                mock.patch.object(cli.cfg_mod, "state_dir",
                                  return_value=self.tmp.name):
            rc = cli._shortcut_install_gnome("Super+V", "/usr/bin/clipv")
        self.assertEqual(rc, 0)
        # 复用已有条目：不再改 custom-keybindings 列表
        self.assertFalse(any(k == "custom-keybindings" for _s, k, _v in sets))
        with open(self.backup_path, "r", encoding="utf-8") as fh:
            backup = json.load(fh)
        self.assertEqual(backup["action"], "modified")
        self.assertEqual(backup["path"], GNOME_CUSTOM0)
        self.assertEqual(backup["command"], "/old/bin/clipv toggle")

    def test_remove_gnome_created_entry(self):
        custom1 = GNOME_CUSTOM_ROOT + "custom1/"
        sets = []
        with open(self.backup_path, "w", encoding="utf-8") as fh:
            json.dump({"desktop": "gnome", "action": "created",
                       "path": GNOME_CUSTOM0}, fh)
        table = {(GNOME_MEDIA, "custom-keybindings"): [GNOME_CUSTOM0, custom1]}
        with mock.patch.object(cli, "_gsettings_get",
                               side_effect=lambda s, k: table.get((s, k))), \
                mock.patch.object(cli, "_gsettings_set",
                                  side_effect=lambda s, k, v:
                                  (sets.append((s, k, v)) or True)), \
                mock.patch.object(cli, "_STATE_KEYS_BACKUP", self.backup_path):
            rc = cli._shortcut_remove_gnome()
        self.assertEqual(rc, 0)
        self.assertEqual(len(sets), 1)
        self.assertEqual(sets[0][1], "custom-keybindings")
        self.assertNotIn(GNOME_CUSTOM0, sets[0][2])
        self.assertIn(custom1, sets[0][2])
        self.assertFalse(os.path.exists(self.backup_path))

    def test_cmd_shortcut_install_routes_gnome(self):
        args = SimpleNamespace(action="install")
        with mock.patch.object(cli.shutil, "which",
                               return_value="/usr/bin/gsettings"), \
                mock.patch.object(cli, "_shortcut_install_gnome",
                                  return_value=0) as inst_mock, \
                mock.patch.object(cli, "_clipv_command",
                                  return_value="/usr/bin/clipv"), \
                mock.patch.object(cli, "Config") as config_cls, \
                mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}):
            config_cls.load.return_value.get.return_value = "Super+V"
            rc = cli.cmd_shortcut(args)
        self.assertEqual(rc, 0)
        inst_mock.assert_called_once_with("Super+V", "/usr/bin/clipv")


if __name__ == "__main__":
    unittest.main()
