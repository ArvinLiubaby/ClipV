"""详情和片段对话框：仅使用临时图片与回调替身，不访问剪贴板。"""
from __future__ import annotations

import os
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

try:
    from clipv import detail_dialog as detail
    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk
    _HAS_GTK = True
except (ImportError, ValueError):
    _HAS_GTK = False


def _wait_for(condition):
    loop = GLib.MainLoop()

    def check():
        if condition():
            loop.quit()
            return False
        return True

    check_id = GLib.timeout_add(10, check)
    timeout_id = GLib.timeout_add_seconds(4, loop.quit)
    loop.run()
    if not condition():
        GLib.source_remove(check_id)
        raise AssertionError("等待 GTK 更新超时")
    GLib.source_remove(timeout_id)


@unittest.skipUnless(_HAS_GTK and os.environ.get("DISPLAY"), "需要 GTK3 和 DISPLAY")
class DetailTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not Gtk.init_check()[0]:
            raise unittest.SkipTest("GTK 初始化失败")

    def _open(self, content, query="", kind="text"):
        self.callback = mock.Mock()
        self.entry = SimpleNamespace(kind=kind, content=content)
        dialog = detail.DetailDialog(None, self.entry, "dark", self.callback, query)
        self.addCleanup(dialog.destroy)
        dialog.show_all()
        return dialog

    def test_original_format_highlight_and_edit_copy(self):
        sql = "SELECT id\n  FROM t\n" + "\n" * 80 + "  WHERE name = 'Straße';"
        dialog = self._open(sql, "type:sql STRASSE app:tool")
        self.assertTrue(dialog._view.get_monospace())
        self.assertEqual(detail._text(dialog._view), sql)
        buf = dialog._view.get_buffer()
        hit = buf.get_iter_at_mark(buf.get_insert())
        self.assertTrue(hit.has_tag(dialog._hit))
        self.assertEqual(hit.get_offset(), sql.index("Straße"))
        _wait_for(lambda: dialog._scroll.get_vadjustment().get_value() > 0)
        buf.set_text("  altered\ntext")
        self.assertIn("2 行", dialog._stats.get_text())
        dialog.response(Gtk.ResponseType.APPLY)
        self.callback.assert_called_once_with("  altered\ntext", False)
        self.assertEqual(self.entry.content, sql)

    def test_bad_conversion_keeps_editor_and_valid_conversion_pastes(self):
        dialog = self._open("{invalid}")
        dialog._convert(None, "json_pretty")
        self.assertIn("JSON", dialog._status.get_text())
        self.assertEqual(detail._text(dialog._view), "{invalid}")
        dialog._view.get_buffer().set_text('{"a":1}')
        dialog._convert(None, "json_pretty")
        dialog.response(Gtk.ResponseType.OK)
        self.callback.assert_called_once_with('{\n  "a": 1\n}', True)
        self.assertEqual(self.entry.content, "{invalid}")

    def test_legacy_nul_only_copies_explicit_visible_representation(self):
        dialog = self._open("甲\x00乙\x00")
        self.assertFalse(dialog._view.get_editable())
        self.assertEqual(detail._text(dialog._view), "甲␀乙␀")
        self.assertIn("␀", dialog._status.get_text())
        self.assertIn("可见", dialog._copy.get_label())
        dialog.response(Gtk.ResponseType.APPLY)
        self.callback.assert_called_once_with("甲␀乙␀", False)
        self.assertEqual(self.entry.content, "甲\x00乙\x00")

    def test_oversize_excerpt_and_full_copy(self):
        original = "ß" * 100 + "甲" * 100 + "needle"
        with mock.patch.object(detail, "_MAX_CHARS", 48):
            dialog = self._open(original, "needle")
            self.assertFalse(dialog._view.get_editable())
            self.assertIn("分段只读", dialog._status.get_text())
            self.assertIn("needle", detail._text(dialog._view))
            self.assertFalse(dialog._next.get_sensitive())
            dialog._prev.clicked()
            self.assertNotIn("needle", detail._text(dialog._view))
            dialog.response(Gtk.ResponseType.APPLY)
        self.callback.assert_called_once_with(original, False)

    def test_long_single_line_pages_cover_original_and_locate_split_hit(self):
        original = "甲" * 14 + "needle" + "乙" * 33
        with mock.patch.object(detail, "_MAX_LINE", 16):
            dialog = self._open(original, "needle")
            self.assertIn("needle", detail._text(dialog._view))
            self.assertTrue(dialog._prev.get_sensitive())
            dialog._prev.clicked()
            self.assertFalse(dialog._prev.get_sensitive())
            parts = [detail._text(dialog._view)]
            while dialog._next.get_sensitive():
                dialog._next.clicked()
                parts.append(detail._text(dialog._view))
            self.assertEqual("".join(parts), original)
            self.assertTrue(all(len(part) <= 16 for part in parts))
            dialog.response(Gtk.ResponseType.OK)
        self.callback.assert_called_once_with(original, True)

    def test_enter_edits_and_ctrl_enter_copies_without_pasting(self):
        dialog = self._open("副本")
        event = SimpleNamespace(keyval=Gdk.KEY_Return, state=0)
        self.assertFalse(dialog._copy_key(dialog, event))
        self.callback.assert_not_called()
        dialog._view.get_buffer().set_text("副本\n第二行")
        event.state = Gdk.ModifierType.CONTROL_MASK
        self.assertTrue(dialog._copy_key(dialog, event))
        self.assertTrue(dialog._closed)
        self.callback.assert_called_once_with("副本\n第二行", False)

    def test_capture_warning_and_escape(self):
        dialog = self._open("开头\n…[内容过长已截断]")
        self.assertIn("截断", dialog._status.get_text())
        self.assertTrue(detail._escape(dialog, SimpleNamespace(keyval=Gdk.KEY_Escape)))
        self.assertTrue(dialog._closed)
        self.callback.assert_not_called()

    def test_image_fit_actual_zoom_and_use_original(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "test.png")
            pix = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 1400, 700)
            pix.fill(0x147785FF)
            pix.savev(path, "png", [], [])
            dialog = self._open(path, kind="image")
            _wait_for(lambda: dialog._copy.get_sensitive())
            self.assertIn("1400 × 700", dialog._stats.get_text())
            self.assertLess(dialog._image.get_pixbuf().get_width(), 1400)
            dialog._zoom_to(1.0)
            _wait_for(lambda: not dialog._loading)
            self.assertEqual(dialog._image.get_pixbuf().get_width(), 1400)
            dialog._zoom_to(1.25)
            dialog._zoom_to(0.5)
            _wait_for(lambda: not dialog._loading)
            self.assertEqual(dialog._image.get_pixbuf().get_width(), 700)
            dialog.response(Gtk.ResponseType.OK)
            self.callback.assert_called_once_with(None, True)

    def test_image_error_and_close_before_decode(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "missing.png")
            dialog = self._open(path, kind="image")
            _wait_for(lambda: "丢失" in dialog._status.get_text())
            self.assertFalse(dialog._paste.get_sensitive())
            dialog.destroy()
            release = threading.Event()
            entered = threading.Event()

            def blocked(_path):
                entered.set()
                release.wait(3)
                return None

            with mock.patch.object(detail, "png_size", blocked):
                dialog = self._open(path, kind="image")
                _wait_for(entered.is_set)
                self.assertTrue(dialog._loading)
                dialog.destroy()
                release.set()
                _wait_for(lambda: not dialog._loading)
            self.callback.assert_not_called()

    def test_snippet_rejects_out_of_range_order(self):
        callback = mock.Mock()
        entry = SimpleNamespace(title="名称", rank=2**63 - 1)
        dialog = detail.SnippetDialog(None, entry, "dark", callback)
        self.addCleanup(dialog.destroy)
        self.assertEqual(dialog._rank.get_text(), str(entry.rank))
        for invalid in ("abc", "-+1", "1.5", str(2**63)):
            dialog._rank.set_text(invalid)
            dialog.response(Gtk.ResponseType.OK)
            callback.assert_not_called()
        dialog._rank.set_text(str(-2**63))
        dialog.response(Gtk.ResponseType.OK)
        callback.assert_called_once_with("名称", "", "", -2**63)

    def test_snippet_save_clear_and_cancel(self):
        entry = SimpleNamespace(title="名称", note="第一行\n第二行", group_name="默认", rank=7)
        for response, title, expected in (
                (Gtk.ResponseType.OK, " 新名称 ", ("新名称", entry.note, "个人", 3)),
                (Gtk.ResponseType.OK, "  ", ("", "", "", 0)),
                (Gtk.ResponseType.CANCEL, "新名称", None)):
            callback = mock.Mock()
            dialog = detail.SnippetDialog(None, entry, "light", callback)
            self.addCleanup(dialog.destroy)
            dialog.show_all()
            self.assertEqual(dialog._title.get_text(), "名称")
            self.assertEqual(dialog._rank.get_text(), "7")
            dialog._group.set_text("个人")
            dialog._title.set_text(title)
            dialog._rank.set_text("3")
            dialog.response(response)
            if expected is None:
                callback.assert_not_called()
            else:
                callback.assert_called_once_with(*expected)
            self.assertEqual(entry.title, "名称")
