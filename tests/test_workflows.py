"""2.7 用户流程回归：使用独立目录，不读系统剪贴板或真实历史。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clipv import cli, ipc
from clipv.config import Config, ConfigError
from clipv.privacy import file_selection, is_paused, is_sensitive, pause_until
from clipv.store import Store

try:
    from clipv.panel import ClipvPanel, Gtk, GLib, Gdk
    from clipv.daemon import Daemon
    from clipv.settings_dialog import SettingsDialog
    from clipv.clipboard import ClipboardMonitor
    from clipv.session import SessionInfo
    HAS_GTK = True
except (ImportError, ValueError):
    HAS_GTK = False


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, HOME=tmp.name, XDG_RUNTIME_DIR=tmp.name,
                              XDG_CONFIG_HOME=tmp.name + "/config", XDG_DATA_HOME=tmp.name + "/data",
                              XDG_STATE_HOME=tmp.name + "/state")
        env.start()
        self.addCleanup(env.stop)
        self.cfg = Config.load()
        self.store = Store()
        self.addCleanup(self.store.close)

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(list(args))
        return code, out.getvalue()


class PolicyTest(Fixture):
    def test_auto_upgrade_preserves_custom_delay_and_no_file_rewrite(self):
        src = Path(self.cfg.path)
        for n in (350, 240):
            raw = json.dumps({"daemon": {"poll_interval_ms": n}})
            src.write_text(raw)
            self.assertEqual(Config.load().get("daemon.poll_interval_ms"), 100 if n == 350 else n)
            self.assertEqual(src.read_text(), raw)
        self.cfg.set("daemon.poll_interval_ms", 350)
        self.assertEqual(Config.load().get("daemon.poll_interval_ms"), 350)

    def test_broken_cli_config_no_overwrite_and_explicit_reset_backup(self):
        path = Path(self.cfg.path)
        path.write_text("{invalid")
        self.assertEqual(self.run_cli("config", "set", "ui.theme", "dark")[0], 1)
        self.assertEqual(path.read_text(), "{invalid")
        with self.assertRaises(ConfigError):
            Config.load().set_many({"ui.width": 540})
        self.assertEqual(self.run_cli("config", "reset")[0], 0)
        saved, = path.parent.glob("config-before-reset-*.json")
        self.assertEqual(saved.read_text(), "{invalid")
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ConfigError):
            self.cfg.set("storage.path", "relative.db")

    def test_timed_and_persistent_pause(self):
        with mock.patch("clipv.privacy.time.time", return_value=time.time()) as clock:
            self.cfg.set("privacy.pause_until", pause_until(5))
            self.assertTrue(is_paused(self.cfg))
            clock.return_value += 301
            self.assertFalse(is_paused(self.cfg))
        for minutes in (-2, True, 1441):
            with self.assertRaises(ValueError):
                pause_until(minutes)
        self.assertEqual(self.run_cli("pause", "-1")[0], 0)
        self.assertTrue(is_paused(Config.load()))
        self.assertEqual(self.run_cli("add", "discard")[0], 1)
        self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertEqual(self.run_cli("add", "accepted")[0], 0)
        self.assertEqual(self.store.stats(), (1, 0))

    def test_no_ingest_or_image_io_when_paused(self):
        self.cfg.set("privacy.pause_until", -1)
        with mock.patch.dict(os.environ, CLIPBOARD_TYPE="image/png", CLIPBOARD_STATE="data"), \
                mock.patch.object(cli.sys, "stdin") as stdin, mock.patch.object(cli, "save_png_bytes") as save:
            self.assertEqual(cli.cmd_ingest(None), 0)
            stdin.buffer.read.assert_not_called()
            save.assert_not_called()

    def test_sensitive_patterns_are_optional_and_work_offline(self):
        text = "本次验证码为 " + "123456"
        self.assertTrue(is_sensitive(text))
        self.assertTrue(is_sensitive("password: " + "abc-example"))
        self.assertFalse(is_sensitive("今日订单 123456"))
        self.cfg.set("privacy.skip_sensitive", True)
        self.assertEqual(self.run_cli("add", text)[0], 1)
        with mock.patch.dict(os.environ, CLIPBOARD_TYPE="text/plain", CLIPBOARD_STATE="data"), \
                mock.patch.object(cli.wlclip, "list_types", return_value=[]), \
                mock.patch.object(cli.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(text.encode()))):
            self.assertEqual(cli.cmd_ingest(None), 0)
        self.assertEqual(self.store.stats()[0], 0)

    def test_plain_image_filename_stays_text(self):
        path = self.root / "test.png"
        path.write_bytes(b"sample")
        self.assertEqual(cli._ingest_capture("text/plain", str(path).encode()), ("text", str(path)))
        self.assertEqual(file_selection("copy\n" + path.as_uri()), path.as_uri())
        self.assertFalse(file_selection(path.as_uri() + "\n" + path.as_uri()))

    def test_cli_combined_query_and_usage(self):
        e, _ = self.store.add("SELECT a FROM events;", "Workbench")
        self.store.set_snippet(e.id, "事件", "样例", "常用", 2)
        self.store.add("text")
        rc, out = self.run_cli("list", "--json", "--days", "1", "--category", "snippets",
                               "-q", "app:work type:sql 样例")
        self.assertEqual(rc, 0)
        self.assertEqual([r["title"] for r in json.loads(out)], ["事件"])
        self.assertEqual(json.loads(self.run_cli("usage")[1])["snippets"], 1)
        self.assertEqual(self.run_cli("list", "--days", "-1")[0], 1)

    def test_backup_commands_no_passphrase_in_arguments(self):
        with mock.patch.object(cli.sys.stdin, "isatty", return_value=False), \
                mock.patch.object(cli.getpass, "getpass") as ask:
            self.assertEqual(self.run_cli("backup", str(self.root / "x"))[0], 1)
            ask.assert_not_called()

    @unittest.skipUnless(HAS_GTK, "需要 GTK")
    def test_disabled_monitor_and_same_target_different_owner(self):
        submit = mock.Mock()
        monitor = ClipboardMonitor(SessionInfo("none", "", None, None), self.cfg, on_captured=submit)
        self.cfg.set("privacy.pause_until", -1)
        monitor.ingest_external("not recorded")
        self.cfg.set_many({"privacy.pause_until": 0, "privacy.skip_sensitive": True})
        monitor.ingest_external("验证码 123456")
        submit.assert_not_called()
        monitor.ingest_external("ok")
        submit.assert_called_once()
        runtime = object.__new__(Daemon)
        runtime.panel = mock.Mock()
        runtime.panel.is_visible.return_value = False
        runtime._shutting_down = False
        runtime._target_wid = 10
        runtime._clipboard_owner = 20
        runtime.x11 = mock.Mock()
        runtime.x11.active_window.return_value = 10
        runtime.x11.clipboard_owner.return_value = 21
        runtime._inject_ctrl_v = mock.Mock()
        runtime._content_changed = mock.Mock()
        runtime._inject_oneshot()
        runtime._content_changed.assert_called_once()
        runtime._inject_ctrl_v.assert_not_called()


@unittest.skipUnless(HAS_GTK and os.environ.get("DISPLAY"), "需要 X11/GTK3")
class PanelWorkflowTest(Fixture):
    def setUp(self):
        super().setUp()
        if not Gtk.init_check()[0]:
            self.skipTest("没有图形会话")
        self.got = []
        self.p = ClipvPanel(self.store, self.cfg, lambda e, paste: self.got.append((e, paste)))
        self.addCleanup(self.p.destroy)

    def pump(self, ms=100):
        loop = GLib.MainLoop()
        GLib.timeout_add(ms, loop.quit)
        loop.run()

    def show(self):
        self.p.show_at_cursor()
        self.p.get_window().focus(Gdk.CURRENT_TIME)
        self.pump(130)

    def test_search_delete_clear_and_keyboard_confirmation(self):
        entry, _ = self.store.add("文字")
        self.show()
        self.p.search.set_text("文字")
        self.p.search.select_region(0, -1)
        event = SimpleNamespace(keyval=Gdk.KEY_Delete, state=0)
        self.p._on_key_press(None, event)
        self.assertEqual(self.p.search.get_text(), "")
        self.p._on_key_press(None, event)
        self.assertEqual(self.store.stats()[0], 1)
        self.p._on_key_release(None, event)
        event.state = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
        for _ in range(8):
            self.p._on_key_press(None, event)
            self.p._on_key_release(None, event)
        self.assertIsNotNone(self.store.get(entry.id))
        self.assertEqual(self.p.footer_stack.get_visible_child_name(), "confirm")
        self.p._handle_key(Gdk.KEY_Escape, 0)
        self.assertTrue(self.p.is_visible())
        self.p._on_filter(None, "image")
        self.p._open_clear()
        self.assertIsNone(self.p._clear_trigger)

    def test_legacy_nul_prevents_truncated_paste_and_merge(self):
        e, _ = self.store.add("甲\x00后缀")
        self.show()
        self.assertIn("甲␀后缀", self.p._rows[e.id].clipv_preview_label.get_text())
        self.p.search.set_text("后缀")
        self.p._flush_search()
        self.assertEqual(self.p._current_entry_id(), e.id)
        self.p._activate_id(e.id, True)
        self.assertTrue(self.p.is_visible())
        self.p._toggle_batch()
        self.p._toggle_mark(e.id)
        self.p._merge_marked()
        self.assertFalse(self.got)
        self.assertTrue(self.p.is_visible())
        self.assertEqual(self.store.get(e.id).content, "甲\x00后缀")

    def test_clear_after_external_write_needs_new_confirmation(self):
        self.store.add("old")
        self.show()
        self.p._open_clear()
        with contextlib.closing(Store(self.store.path)) as another:
            another.add("new")
        self.p.clear_button.clicked()
        self.assertEqual(self.store.stats(), (2, 0))
        self.assertFalse(self.p._clear_trigger)

    @unittest.skipUnless(find_spec("nacl"), "需要 PyNaCl")
    def test_backup_window_roundtrip(self):
        from clipv import backup_dialog
        self.store.add("from sample")
        root = self.root.resolve()
        self.show()
        archive, restored = str(root / "history.clipvbak"), str(root / "other.db")
        for restore, choices in [(False, [archive]), (True, [archive, restored])]:
            with mock.patch.object(backup_dialog, "_choose", side_effect=choices):
                d = backup_dialog.show_backup(self.p, self.store, restore)
            self.addCleanup(d.destroy)
            fields = [c for c in d.get_content_area().get_children() if isinstance(c, Gtk.Entry)]
            for field in fields:
                self.assertFalse(field.get_visibility())
                field.set_text("test-only-phrase")
            self.assertEqual(len(fields), 1 if restore else 2)
            d.response(Gtk.ResponseType.OK)
            end = time.monotonic() + 5
            ok = d.get_widget_for_response(Gtk.ResponseType.OK)
            while ok.get_visible() and not ok.get_sensitive() and time.monotonic() < end:
                self.pump(15)
            self.assertFalse(ok.get_visible())
            self.assertTrue(all(not f.get_text() for f in fields))
            d.response(Gtk.ResponseType.CANCEL)
        with contextlib.closing(Store(restored)) as result:
            self.assertEqual(result.get(1).content, "from sample")
        self.assertEqual(self.store.stats(), (1, 0))

    def test_keyboard_scroll_and_undo_with_folding(self):
        for i in range(25):
            self.store.add(str(i))
        self.store.set_pinned(1, True)
        self.show()
        self.p.fold_button.clicked()
        self.assertFalse(any(e.pinned for e in self.p._filtered))
        self.assertTrue(Config.load().get("ui.collapse_pinned"))
        self.p._adjustment.set_value(12 * self.p._row_height + self.p._group_height)
        self.pump()
        self.assertEqual(self.p._selected, 12)
        before = self.p._current_entry_id()
        self.p._handle_key(Gdk.KEY_Delete, 0)
        self.assertIsNone(self.store.get(before))
        self.p._handle_key(Gdk.KEY_z, Gdk.ModifierType.CONTROL_MASK)
        self.assertIsNotNone(self.store.get(before))
        self.assertFalse(self.p.undo_pending)

    def test_settings_atomic_and_cancel(self):
        saved = mock.Mock()
        def settings():
            d = SettingsDialog(self.cfg, self.store, saved, mock.Mock(), mock.Mock(), mock.Mock())
            self.addCleanup(d.destroy)
            d.show_all()
            d.fields["ui.density"].set_active_id("compact")
            d.fields["privacy.skip_sensitive"].set_active(True)
            return d
        settings().response(Gtk.ResponseType.CANCEL)
        self.assertFalse(Config.load().get("privacy.skip_sensitive"))
        d = settings()
        d.fields["history.retention_days"].set_value(7)
        with mock.patch.object(d, "_confirm", return_value=False):
            d.response(Gtk.ResponseType.OK)
        self.assertEqual(Config.load().get("history.retention_days"), 0)
        d.fields["history.retention_days"].set_value(0)
        d.response(Gtk.ResponseType.OK)
        saved.assert_called_once()
        self.assertTrue(Config.load().get("privacy.skip_sensitive"))
        self.show()
        self.assertEqual(self.p._row_height, 52)

    def test_batch_order_and_no_insertion(self):
        for v in ("one", "two", "three"):
            self.store.add(v)
        self.show()
        self.p._toggle_batch()
        for eid in (2, 1, 3):
            self.p._toggle_mark(eid)
        self.p._merge_marked()
        entry, paste = self.got.pop()
        self.assertEqual((entry.id, entry.content, paste), (0, "two\none\nthree", False))
        self.assertEqual(self.store.stats()[0], 3)

    def test_batch_delete_confirm_undo_metadata(self):
        for v in ("one", "two", "three"):
            self.store.add(v)
        self.store.set_snippet(2, "片段", "备注", "分组", 12)
        self.show()
        self.p._toggle_batch()
        self.p._toggle_mark(1)
        self.p._toggle_mark(2)
        self.p._delete_marked()
        self.p._child.response(Gtk.ResponseType.CANCEL)
        self.assertEqual(self.store.stats(), (3, 1))
        self.p._delete_marked()
        self.p._child.response(Gtk.ResponseType.OK)
        self.assertEqual(self.store.stats(), (1, 0))
        self.p._undo_delete()
        self.assertEqual(self.store.stats(), (3, 1))
        self.assertEqual(self.store.get(2).group_name, "分组")

    def test_edit_copy_and_snippet_ui(self):
        self.store.add("original")
        self.show()
        self.p._snippet()
        self.p._child._title.set_text("自定义片段")
        self.p._child.response(Gtk.ResponseType.OK)
        self.p._tabs["snippets"].clicked()
        self.assertEqual(self.p._filtered[0].title, "自定义片段")
        self.p._detail()
        self.p._child._view.get_buffer().set_text("copy")
        self.p._child.response(Gtk.ResponseType.APPLY)
        self.assertEqual(self.got[0][0].content, "copy")
        self.assertEqual(self.got[0][0].id, 0)
        self.assertEqual(self.store.get(1).content, "original")

    def test_async_search_cancel_and_return(self):
        for i in range(25):
            self.store.add("a" * 2048 + f"target {i:03d}", "console")
        self.show()
        self.p.search.set_text("target 003")
        self.p._flush_search()
        self.assertTrue(self.p._search_pending)
        self.p.search.set_text("target 020 app:console")
        self.p._handle_key(Gdk.KEY_Return, Gdk.ModifierType.CONTROL_MASK)
        self.pump(350)
        self.assertEqual(len(self.got), 1)
        self.assertEqual(self.got[0][0].id, 21)
        self.assertFalse(self.got[0][1])

    def test_hide_cancels_pending_enter(self):
        for i in range(20):
            self.store.add("a" * 1000 + f"word {i}")
        self.show()
        self.p.search.set_text("word")
        self.p._handle_key(Gdk.KEY_Return, 0)
        self.p.hide_panel()
        self.pump(200)
        self.assertFalse(self.got)
