"""冒烟测试：面板交互（进程内）+ 守护进程全链路（真实子进程）。

运行环境要求：系统已安装 GTK3/PyGObject（python3-gi、gir1.2-gtk-3.0）
且存在可用的图形会话（DISPLAY），否则测试自动跳过。
"""
from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

# 必须在导入 clipv 之前重定向环境（测试隔离，不污染用户目录）
_TMP = tempfile.mkdtemp(prefix="clipv-smoke-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
os.environ["XDG_CONFIG_HOME"] = os.path.join(_TMP, "config")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMP, "data")
os.environ["XDG_STATE_HOME"] = os.path.join(_TMP, "state")
os.environ["XDG_RUNTIME_DIR"] = os.path.join(_TMP, "run")
os.makedirs(os.environ["XDG_RUNTIME_DIR"], mode=0o700, exist_ok=True)

try:
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, Gtk

    from clipv import ipc
    from clipv.config import Config, socket_path
    from clipv.panel import ClipvPanel
    from clipv.store import Store

    _HAS_GTK = True
except (ImportError, ValueError):  # 未安装 GTK3/PyGObject 时跳过
    _HAS_GTK = False

_PKG_ROOT = str(Path(__file__).resolve().parents[1])
_HAS_DISPLAY = bool(os.environ.get("DISPLAY"))


def _pump(seconds: float = 0.2) -> None:
    """抽干 GTK 主循环待处理事件，并推进时间使防抖定时器到期。"""
    end = time.time() + seconds
    while time.time() < end:
        while Gtk.events_pending():
            Gtk.main_iteration()
        time.sleep(0.01)


@unittest.skipUnless(_HAS_GTK and _HAS_DISPLAY, "需要 GTK3 与图形会话（DISPLAY）")
class PanelSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ok, _argv = Gtk.init_check()
        if not ok:
            raise unittest.SkipTest("GTK 初始化失败：无法连接显示服务器")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = Config.load(os.path.join(self.tmp.name, "config.json"))
        self.store = Store(path=os.path.join(self.tmp.name, "history.db"),
                           max_items=50)
        self.got = []
        self.panel = ClipvPanel(
            self.store, self.config,
            on_activate=lambda e, wp: self.got.append((e.content, wp)))

    def tearDown(self):
        self.panel.destroy()
        self.store.close()
        self.tmp.cleanup()

    def _press(self, keyval, state=0):
        handled = self.panel._handle_key(keyval, state)
        _pump()
        return handled

    def _show(self):
        self.panel.show_at_cursor()
        _pump()

    def _row_count(self):
        return len(self.panel.listbox.get_children())

    def test_show_filter_activate(self):
        self.store.add("hello world")
        self.store.add("第二条：测试搜索")
        self._show()
        self.assertTrue(self.panel.is_visible())
        self.assertEqual(self._row_count(), 2)

        # 实时过滤（F-41）
        self.panel.search.set_text("hello")
        _pump()
        self.assertEqual(self._row_count(), 1)
        self.panel.search.set_text("")
        _pump()
        self.assertEqual(self._row_count(), 2)

        # Enter 确认 → 隐藏面板并回调 on_activate（F-23/F-26）
        self.assertTrue(self._press(Gdk.KEY_Return))
        self.assertEqual(len(self.got), 1)
        self.assertEqual(self.got[0][0], "第二条：测试搜索")  # 最新条目默认选中
        self.assertTrue(self.got[0][1])
        self.assertFalse(self.panel.is_visible())

    def test_navigation_and_pin_delete(self):
        self.store.add("A")
        self.store.add("B")   # 最新
        self._show()

        self._press(Gdk.KEY_Down)
        self.assertEqual(self.panel.listbox.get_selected_row().get_index(), 1)
        self._press(Gdk.KEY_Up)
        self.assertEqual(self.panel.listbox.get_selected_row().get_index(), 0)

        # Ctrl+P 固定（F-13）
        eid = self.panel._current_entry_id()
        self._press(Gdk.KEY_p, Gdk.ModifierType.CONTROL_MASK)
        self.assertTrue(self.store.get(eid).pinned)
        # Delete 删除（F-15）
        self._press(Gdk.KEY_Delete)
        self.assertIsNone(self.store.get(eid))
        self.assertEqual(self._row_count(), 1)

    def test_clear_requires_second_press(self):
        self.store.add("x")
        self.store.add("y")
        self._show()
        mods = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
        self._press(Gdk.KEY_Delete, mods)      # 第一次：进入确认态
        self.assertEqual(self._row_count(), 2)
        self._press(Gdk.KEY_Delete, mods)      # 自动重复不可直接清空
        self.assertEqual(self._row_count(), 2)
        self._press(Gdk.KEY_Return, mods)
        self.assertEqual(self._row_count(), 0)

    def test_escape_closes(self):
        self._show()
        self._press(Gdk.KEY_Escape)
        self.assertFalse(self.panel.is_visible())

    def test_image_entry_rendering_and_search(self):
        try:
            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import GdkPixbuf
        except (ImportError, ValueError):
            self.skipTest("需要 GdkPixbuf")
        from clipv.images import save_pixbuf_as_png

        pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 12, 9)
        pixbuf.fill(0xFF0000FF)
        path = save_pixbuf_as_png(pixbuf)
        self.assertTrue(path)
        self.store.add("普通文本")
        self.store.add(path, kind="image")  # 最新置顶
        self._show()
        self.assertEqual(self._row_count(), 2)

        # 图片行：预览为 [图片] 宽×高，且行内渲染缩略图
        row = self.panel.listbox.get_row_at_index(0)
        data = row.clipv_data
        self.assertEqual(data.entry.kind, "image")
        self.assertIn("[图片]", data.preview)
        self.assertIn("12×9", data.preview)

        def has_image(widget):
            if isinstance(widget, Gtk.Image):
                return True
            if isinstance(widget, Gtk.Container):
                return any(has_image(c) for c in widget.get_children())
            return False

        self.assertTrue(has_image(row))

        # 搜索"图片"命中图片条目；搜索文本命中普通条目
        self.panel.search.set_text("图片")
        _pump()
        self.assertEqual(self._row_count(), 1)
        self.panel.search.set_text("普通")
        _pump()
        self.assertEqual(self._row_count(), 1)
        self.assertEqual(self.panel.listbox.get_row_at_index(0).clipv_data.entry.kind,
                         "text")

    def test_ctrl_enter_copy_only(self):
        self.store.add("copy-only")
        self._show()
        self.assertTrue(self._press(Gdk.KEY_Return,
                                    Gdk.ModifierType.CONTROL_MASK))
        self.assertEqual(self.got, [("copy-only", False)])
        self.assertFalse(self.panel.is_visible())

    def test_home_end_navigation(self):
        for ch in "ABC":
            self.store.add(ch)
        self._show()
        self._press(Gdk.KEY_End)
        row = self.panel.listbox.get_selected_row()
        self.assertEqual(row.clipv_data.entry.content, "A")
        self._press(Gdk.KEY_Home)
        row = self.panel.listbox.get_selected_row()
        self.assertEqual(row.clipv_data.entry.content, "C")

    def test_pinned_group_header_and_navigation(self):
        self.store.add("normal-1")
        entry, _ = self.store.add("pinned-1")
        self.store.set_pinned(entry.id, True)
        self.store.add("normal-2")
        self._show()
        rows = self.panel.listbox.get_children()
        self.assertEqual(len(rows), 4)   # 组头 + 3 条目
        header = rows[0]
        self.assertFalse(header.get_selectable())
        self.assertFalse(header.get_activatable())
        # 初始选中跳过组头，落在第一个条目
        sel = self.panel.listbox.get_selected_row()
        self.assertEqual(sel.clipv_data.entry.content, "pinned-1")
        # ↑↓ 导航不落在组头上
        self._press(Gdk.KEY_Down)
        sel = self.panel.listbox.get_selected_row()
        self.assertEqual(sel.clipv_data.entry.content, "normal-2")
        self._press(Gdk.KEY_Up)
        sel = self.panel.listbox.get_selected_row()
        self.assertEqual(sel.clipv_data.entry.content, "pinned-1")

    def test_activate_returns_full_content(self):
        long_text = "x" * 2000 + "TAIL"
        self.store.add(long_text)
        self._show()
        # 列表仅持有截断预览，回贴必须取回全文
        row = self.panel.listbox.get_row_at_index(0)
        self.assertLess(len(row.clipv_data.entry.content), len(long_text))
        self._press(Gdk.KEY_Return)
        self.assertEqual(self.got, [(long_text, True)])

    def test_filters_combine_with_search_and_reset(self):
        self.store.add("普通文字 ClipV")
        link, _ = self.store.add("https://example.org/ClipV")
        self.store.set_pinned(link.id, True)
        self.store.add("/missing/thumbnail.png", kind="image")
        self._show()
        self.panel._tabs["link"].clicked()
        self.assertEqual(self.panel._current_entry_id(), link.id)
        self.assertEqual(self.panel.count_label.get_text(), "1 / 3 条")
        self.panel.search.set_text("clipv")
        self.panel._handle_key(Gdk.KEY_2, Gdk.ModifierType.MOD1_MASK)
        self.assertEqual(self._row_count(), 1)
        self.assertEqual(self.panel._filtered[0].content, "普通文字 ClipV")
        self.panel._tabs["image"].clicked()
        self.assertEqual(self.panel.stack.get_visible_child_name(), "empty")
        self.panel.reset_button.clicked()
        self.assertEqual(self.panel.search.get_text(), "")
        self.assertEqual(self.panel._filter, "all")
        self.assertEqual(self.panel.count_label.get_text(), "3 条")
        self.panel._tabs["pinned"].clicked()
        self.assertEqual([e.id for e in self.panel._filtered], [link.id])
        self.assertEqual(sum(b.get_active() for b in self.panel._tabs.values()), 1)

    def test_confirm_before_debounce_uses_fresh_match_and_complete_value(self):
        target = ("测试 " * 800) + "Straße <end> & done"
        self.store.add(target)
        self.store.add("newer but irrelevant")
        self._show()
        self.panel.search.set_text("STRASSE")
        self.panel._handle_key(Gdk.KEY_Return, 0)
        self.assertEqual(self.got, [(target, True)])
        self.assertEqual(self.panel._search_debounce, 0)
        row = self.panel.listbox.get_selected_row()
        self.assertIn("Straße <end> & done", row.clipv_preview_label.get_text())
        self.assertIn("&lt;end&gt;", row.clipv_preview_label.get_label())

    def test_empty_query_result_never_deletes_previous_selection(self):
        self.store.add("keep me")
        self._show()
        self.panel.search.set_text("not found")
        self.panel._handle_key(Gdk.KEY_Delete, 0)
        self.panel._handle_key(Gdk.KEY_Return, 0)
        self.assertEqual(self.store.stats(), (1, 0))
        self.assertFalse(self.got)
        self.assertTrue(self.panel.is_visible())

    def test_new_clear_confirmation_after_hide_or_filter_change(self):
        self.store.add("keep")
        self._show()
        self.panel.clear_button.clicked()
        self.panel.hide_panel()
        self.panel.show_at_cursor()
        self.panel.clear_button.clicked()
        self.assertEqual(self.store.stats()[0], 1)
        self.panel._tabs["text"].clicked()
        self.panel.clear_button.clicked()
        self.panel._request_clear("button")
        self.assertEqual(self.store.stats()[0], 1)
        self.panel._tabs["all"].clicked()
        self.panel._open_clear()
        self.assertEqual(self.store.stats()[0], 1)
        self.panel.clear_button.clicked()
        self.assertEqual(self.store.stats()[0], 0)

    def test_windowed_list_navigation_pinning_and_external_writes(self):
        from clipv.panel import WINDOW_ROWS
        self.store.max_items = 1100
        for i in range(1000):
            self.store.add(f"entry {i}")
        self._show()
        self.assertLessEqual(self._row_count(), WINDOW_ROWS)
        self.panel._handle_key(Gdk.KEY_End, 0)
        _pump(0.07)
        row = self.panel.listbox.get_selected_row()
        self.assertEqual(row.clipv_data.entry.content, "entry 0")
        self.assertLess(row.translate_coordinates(self.panel, 0, 0)[1], 780)
        self.panel._handle_key(Gdk.KEY_p, Gdk.ModifierType.CONTROL_MASK)
        self.assertEqual(self.panel._selected, 0)
        self.assertEqual(self.panel.listbox.get_selected_row().clipv_data.entry.content, "entry 0")
        self.panel._adjustment.set_value(self.panel._row_height * 500)
        _pump(0.06)
        self.assertTrue(470 < self.panel._window_start <= 500)
        self.assertLessEqual(self._row_count(), WINDOW_ROWS + 1)
        self.panel._handle_key(Gdk.KEY_Home, 0)
        self.assertEqual(self.panel._selected, 0)
        self.assertEqual(self.panel._adjustment.get_value(), 0)
        self.panel.hide_panel()
        other = Store(self.store.path, max_items=1100)
        try:
            other.add("other process")
        finally:
            other.close()
        self.panel.show_at_cursor()
        self.assertEqual(self.panel._filtered[1].content, "other process")

    def test_theme_action_persists_and_copy_button_does_not_paste(self):
        self.store.add("copy only")
        self._show()
        self.panel.theme_button.clicked()
        self.assertEqual(self.panel.theme, "dark")
        self.assertEqual(Config.load(self.config.path).get("ui.theme"), "dark")
        self.panel.theme_button.clicked()
        self.assertEqual(self.panel.theme, "light")
        row = self.panel.listbox.get_selected_row()
        row.clipv_copy.clicked()
        self.assertEqual(self.got, [("copy only", False)])
        self.assertFalse(self.panel.is_visible())

    def test_destroy_cancels_worker_and_timeouts(self):
        self.store.add("/missing/example.png", kind="image")
        self._show()
        self.panel._show_toast("test")
        self.panel.search.set_text("query")
        worker = self.panel._thumb_worker
        self.panel.destroy()
        worker.join(timeout=1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.panel._search_debounce, 0)
        self.assertEqual(self.panel._footer_source, 0)

    def test_transient_focus_out_keeps_panel(self):
        try:
            gi.require_version("GdkX11", "3.0")
            from gi.repository import GdkX11
            is_x11 = isinstance(Gdk.Display.get_default(), GdkX11.X11Display)
        except (ImportError, ValueError):
            is_x11 = False
        if not is_x11:
            self.skipTest("焦点断言需要 X11 会话")
        self.store.add("x")
        self._show()
        _pump(0.4)   # 越过显示后的失活宽限期
        # 测试进程的 present() 可能被 WM 焦点窃取防护拒绝，先强制取得焦点
        self.panel.get_window().focus(Gdk.CURRENT_TIME)
        _pump(0.2)
        self.assertTrue(self.panel.is_active())
        # 临时 focus-out（键盘 grab 等）：grab 释放后焦点恢复，不应隐藏
        ev_out = Gdk.Event.new(Gdk.EventType.FOCUS_CHANGE)
        ev_in = Gdk.Event.new(Gdk.EventType.FOCUS_CHANGE)
        self.panel.emit("focus-out-event", ev_out)
        self.panel.emit("focus-in-event", ev_in)
        _pump()
        self.assertTrue(self.panel.is_visible())
        # 真实失焦：其他窗口取得焦点后才隐藏（F-29）
        other = Gtk.Window()
        other.show_all()
        _pump(0.2)
        other.get_window().focus(Gdk.CURRENT_TIME)
        _pump(0.3)
        self.assertFalse(self.panel.is_active())
        self.panel.emit("focus-out-event",
                        Gdk.Event.new(Gdk.EventType.FOCUS_CHANGE))
        _pump()
        self.assertFalse(self.panel.is_visible())
        other.destroy()


@unittest.skipUnless(_HAS_GTK, "需要 GTK3")
class PasteTargetTest(unittest.TestCase):
    def setUp(self):
        from unittest.mock import Mock
        from clipv.daemon import Daemon
        self.d = object.__new__(Daemon)
        self.d._shutting_down = False
        self.d.panel = Mock()
        self.d.panel.is_visible.return_value = False
        self.d.session = Mock(is_x11=True)
        self.d._target_wid = 7
        self.d._clipboard_owner = 12
        self.d.x11 = Mock()
        self.d.x11.clipboard_owner.return_value = 12
        self.d._inject_ctrl_v = Mock()
        self.d._paste_cancelled = Mock()

    def test_changed_target_does_not_receive_input(self):
        self.d.x11.active_window.return_value = 9
        self.d._do_paste_oneshot()
        self.d.x11.activate_window.assert_not_called()
        self.d._inject_oneshot()
        self.d._inject_ctrl_v.assert_not_called()
        self.assertEqual(self.d._paste_cancelled.call_count, 2)

    def test_reopening_panel_cancels_old_paste(self):
        self.d.panel.is_visible.return_value = True
        self.d._inject_oneshot()
        self.d._inject_ctrl_v.assert_not_called()
        self.d.panel.is_visible.return_value = False
        self.d.x11.active_window.return_value = 7
        self.d._inject_oneshot()
        self.d._inject_ctrl_v.assert_called_once()


@unittest.skipUnless(_HAS_GTK and _HAS_DISPLAY, "需要 GTK3 与图形会话（DISPLAY）")
class DaemonE2ETest(unittest.TestCase):
    """通过真实子进程验证：ping/add/list/toggle/quit 全链路。"""

    def _daemon_env(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = _PKG_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def test_full_lifecycle(self):
        log_path = os.path.join(_TMP, "daemon-e2e.log")
        log_file = open(log_path, "wb")
        proc = subprocess.Popen(
            [sys.executable, "-m", "clipv", "daemon"],
            env=self._daemon_env(), stdin=subprocess.DEVNULL,
            stdout=log_file, stderr=log_file)
        try:
            sock = socket_path()
            ready = False
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    if ipc.call({"cmd": "ping"}, path=sock, timeout=1).get("ok"):
                        ready = True
                        break
                except ipc.IpcError:
                    time.sleep(0.15)
            self.assertTrue(ready, self._dump_log(log_path))

            # add → list
            self.assertTrue(ipc.call(
                {"cmd": "add", "content": "冒烟测试-条目"}, path=sock)["ok"])
            data = ipc.call({"cmd": "list"}, path=sock)["data"]
            self.assertTrue(any(e["content"] == "冒烟测试-条目" for e in data))

            # toggle → 面板可见；再 toggle → 隐藏
            ipc.call({"cmd": "toggle"}, path=sock)
            status = ipc.call({"cmd": "status"}, path=sock)["data"]
            self.assertTrue(status["panel_visible"])
            ipc.call({"cmd": "toggle"}, path=sock)
            status = ipc.call({"cmd": "status"}, path=sock)["data"]
            self.assertFalse(status["panel_visible"])

            # clear
            removed = ipc.call({"cmd": "clear"}, path=sock)["data"]["removed"]
            self.assertGreaterEqual(removed, 1)

            # quit → 进程退出码 0
            ipc.call({"cmd": "quit"}, path=sock)
            proc.wait(timeout=10)
            self.assertEqual(proc.returncode, 0, self._dump_log(log_path))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            log_file.close()

    def _dump_log(self, path: str) -> str:
        try:
            with open(path, "rb") as fh:
                return "\n守护进程日志：\n" + fh.read().decode("utf-8", "replace")[-3000:]
        except OSError:
            return "(无日志)"


if __name__ == "__main__":
    unittest.main()
