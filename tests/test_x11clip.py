"""X11 异步选区读取（x11clip）与工作线程抓取逻辑测试。

- CaptureLogicTest：用内存替身验证「PNG 直存/其他图片解码/文本/图片文件」语义；
- X11ReaderTest：真实 X 会话下，子进程持有测试选区（独立选区名，不碰用户
  CLIPBOARD），验证文本/图片/INCR 大文本/挂起拥有者超时/无拥有者快速返回。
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

# 必须在导入 clipv 之前重定向环境（图片仓库指向隔离的临时目录）
_TMP = tempfile.mkdtemp(prefix="clipv-x11clip-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
os.environ["XDG_CONFIG_HOME"] = os.path.join(_TMP, "config")
os.environ["XDG_DATA_HOME"] = os.path.join(_TMP, "data")
os.environ["XDG_STATE_HOME"] = os.path.join(_TMP, "state")

try:
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf, Gtk

    from clipv import x11clip
    from clipv.clipboard import ClipboardMonitor
    from clipv.images import images_dir, save_png_bytes

    _HAS_GTK = True
except (ImportError, ValueError):
    _HAS_GTK = False

_HAS_DISPLAY = bool(os.environ.get("DISPLAY"))
_TEST_SEL = "CLIPV_TEST_SEL"

_OWNER_SCRIPT = r'''
import sys, gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gtk, Gdk, GdkPixbuf, GLib

sel_name, mode, arg = sys.argv[1], sys.argv[2], sys.argv[3]
ok, _ = Gtk.init_check()
cb = Gtk.Clipboard.get_for_display(
    Gdk.Display.get_default(), Gdk.Atom.intern(sel_name, False))
if mode == "text":
    with open(arg, "r", encoding="utf-8") as fh:
        cb.set_text(fh.read(), -1)
elif mode == "image":
    cb.set_image(GdkPixbuf.Pixbuf.new_from_file(arg))
GLib.timeout_add(15000, Gtk.main_quit)
Gtk.main()
'''

_HANG_SCRIPT = r'''
import sys, time
from Xlib import X, display
d = display.Display()
s = d.screen()
w = s.root.create_window(0, 0, 1, 1, 0, s.root_depth, X.InputOutput,
                         s.root_visual)
w.set_selection_owner(d.intern_atom(sys.argv[1]), X.CurrentTime)
d.flush()
time.sleep(10)
'''


def _pixbuf(w=14, h=10, color=0x3366CCFF):
    pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, w, h)
    pb.fill(color)
    return pb


def _bytes_of(buf) -> bytes:
    try:
        return bytes(buf)
    except TypeError:   # GBytes
        return bytes(buf.get_data())


def _png_bytes(pb) -> bytes:
    ok, buf = pb.save_to_bufferv("png", [], [])
    return _bytes_of(buf)


class FakeReader:
    """内存替身：模拟目标列表与数据。"""

    def __init__(self, targets, data):
        self._targets = list(targets)
        self._data = dict(data)
        self.fetched = []

    def targets(self):
        return list(self._targets)

    def fetch(self, name):
        self.fetched.append(name)
        return self._data.get(name)


@unittest.skipUnless(_HAS_GTK, "需要 GTK3")
class CaptureLogicTest(unittest.TestCase):
    def test_png_direct_stored_without_reencode(self):
        raw = _png_bytes(_pixbuf())
        reader = FakeReader(["TARGETS", "image/png"], {"image/png": raw})
        cap = ClipboardMonitor._capture_from_reader(reader)
        self.assertEqual(cap.kind, "image")
        self.assertTrue(cap.content.startswith(images_dir()))
        with open(cap.content, "rb") as fh:
            self.assertEqual(fh.read(), raw)   # 原始字节直存，未重编码
        self.assertEqual(reader.fetched, ["image/png"])  # 命中即止，不读文本

    def test_png_invalid_falls_back_to_text(self):
        reader = FakeReader(
            ["image/png", "UTF8_STRING"],
            {"image/png": b"not-a-png",
             "UTF8_STRING": "回退文本".encode("utf-8")})
        cap = ClipboardMonitor._capture_from_reader(reader)
        self.assertEqual((cap.kind, cap.content), ("text", "回退文本"))

    def test_jpeg_target_decoded_to_png(self):
        # JPEG 没有透明通道，使用真实 RGB 输入，兼容严格校验格式的编码器。
        rgb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 20, 12)
        rgb.fill(0xCC3333FF)
        ok, buf = rgb.save_to_bufferv("jpeg", [], [])
        self.assertTrue(ok)
        reader = FakeReader(["TARGETS", "image/jpeg"],
                            {"image/jpeg": _bytes_of(buf)})
        cap = ClipboardMonitor._capture_from_reader(reader)
        self.assertEqual(cap.kind, "image")
        self.assertTrue(cap.content.endswith(".png"))

    def test_text_file_uri_becomes_image(self):
        src = os.path.join(_TMP, "src.png")
        _pixbuf().savev(src, "png", [], [])
        reader = FakeReader(["TARGETS", "UTF8_STRING"],
                            {"UTF8_STRING": ("file://" + src).encode()})
        cap = ClipboardMonitor._capture_from_reader(reader)
        self.assertEqual(cap.kind, "image")
        self.assertNotEqual(cap.content, src)   # 已转存至图片仓库

    def test_plain_text_capture(self):
        reader = FakeReader(["TARGETS", "UTF8_STRING", "STRING"],
                            {"UTF8_STRING": "你好 ClipV".encode("utf-8")})
        cap = ClipboardMonitor._capture_from_reader(reader)
        self.assertEqual((cap.kind, cap.content), ("text", "你好 ClipV"))

    def test_string_target_latin1(self):
        reader = FakeReader(["TARGETS", "STRING"], {"STRING": b"caf\xe9"})
        cap = ClipboardMonitor._capture_from_reader(reader)
        self.assertEqual(cap.content, "café")

    def test_sensitive_hint_rejected_before_read(self):
        reader = FakeReader(["x-kde-passwordManagerHint", "UTF8_STRING"],
                            {"UTF8_STRING": b"ignored"})
        self.assertIsNone(ClipboardMonitor._capture_from_reader(reader))
        self.assertEqual(reader.fetched, [])

    def test_interrupted_incr_does_not_return_partial_image(self):
        from unittest.mock import Mock
        from types import SimpleNamespace
        reader = object.__new__(x11clip.ClipboardReader)
        reader.chunk_timeout = 1
        reader.total_timeout = 2
        reader.max_bytes = 100
        reader._display = Mock()
        reader._win = Mock()
        reader._win.get_full_property.return_value = SimpleNamespace(value=b"partial")
        reader._wait_property_new = Mock(side_effect=[True, False])
        self.assertIsNone(reader._read_incr(1))
        reader._wait_property_new = Mock(return_value=True)
        reader.max_bytes = 3
        self.assertIsNone(reader._read_incr(1))

    def test_no_targets_or_empty(self):
        self.assertIsNone(
            ClipboardMonitor._capture_from_reader(FakeReader([], {})))
        self.assertIsNone(ClipboardMonitor._capture_from_reader(
            FakeReader(["TARGETS"], {})))

    def test_save_png_bytes_validation_and_dedupe(self):
        self.assertIsNone(save_png_bytes(b""))
        self.assertIsNone(save_png_bytes(b"GIF89a-not-png"))
        raw = _png_bytes(_pixbuf(6, 4))
        p1 = save_png_bytes(raw)
        p2 = save_png_bytes(raw)
        self.assertTrue(p1)
        self.assertEqual(p1, p2)   # 内容哈希去重
        with open(p1, "rb") as fh:
            self.assertEqual(fh.read(), raw)

    # ---------------- 图片自写回抑制（像素指纹） ----------------
    @staticmethod
    def _make_monitor():
        from clipv.config import Config
        from clipv.session import SessionInfo
        cfg = Config.load(os.path.join(_TMP, "cfg-suppress.json"))
        return ClipboardMonitor(SessionInfo("none", "", None, None), cfg)

    def test_image_self_write_suppressed_by_pixel_fingerprint(self):
        from clipv.clipboard import _Capture
        from clipv.images import save_pixbuf_as_png
        pb = _pixbuf(24, 16, 0xABCDEFFF)
        # 原始 PNG（不同压缩参数）与 GDK 重编码：字节/路径不同、像素相同
        ok, buf = pb.save_to_bufferv("png", ["compression"], ["0"])
        p1 = save_png_bytes(_bytes_of(buf))
        p2 = save_pixbuf_as_png(pb)
        self.assertTrue(p1 and p2)
        self.assertNotEqual(p1, p2)
        m = self._make_monitor()
        m.mark_self_write_image(p1)
        self.assertIsNone(m._suppress_image_self_write(_Capture("image", p2)))
        # 不同像素的图片不被误抑制
        m.mark_self_write_image(p1)
        p3 = save_pixbuf_as_png(_pixbuf(24, 16, 0x123456FF))
        cap = _Capture("image", p3)
        self.assertIs(m._suppress_image_self_write(cap), cap)

    def test_image_self_write_expired_window(self):
        from clipv.clipboard import _Capture
        from clipv.images import save_pixbuf_as_png
        pb = _pixbuf(10, 8)
        p1 = save_png_bytes(_png_bytes(pb))
        p2 = save_pixbuf_as_png(pb)
        m = self._make_monitor()
        m.mark_self_write_image(p1)
        m._suppress_image_at -= 10.0   # 窗口过期后不再抑制
        cap = _Capture("image", p2)
        self.assertIs(m._suppress_image_self_write(cap), cap)


@unittest.skipUnless(_HAS_GTK and _HAS_DISPLAY, "需要 GTK3 与图形会话（DISPLAY）")
class X11ReaderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ok, _ = Gtk.init_check()
        if not ok:
            raise unittest.SkipTest("GTK 初始化失败：无法连接显示服务器")
        cls.owner_script = os.path.join(_TMP, "owner.py")
        cls.hang_script = os.path.join(_TMP, "hang.py")
        with open(cls.owner_script, "w", encoding="utf-8") as fh:
            fh.write(_OWNER_SCRIPT)
        with open(cls.hang_script, "w", encoding="utf-8") as fh:
            fh.write(_HANG_SCRIPT)
        try:
            cls.reader = x11clip.ClipboardReader(
                selection=_TEST_SEL, targets_timeout=0.6, data_timeout=1.5,
                chunk_timeout=1.5, total_timeout=20)
        except Exception as exc:
            raise unittest.SkipTest(f"无法连接 X 服务器：{exc}")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.reader.close()
        except Exception:
            pass

    def _spawn(self, argv):
        proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)

        def _stop():
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        self.addCleanup(_stop)
        return proc

    def _spawn_owner(self, mode, arg):
        self._spawn([sys.executable, self.owner_script, _TEST_SEL,
                     mode, arg])
        deadline = time.time() + 10
        while time.time() < deadline:
            if self.reader.targets():
                return
            time.sleep(0.1)
        self.fail("测试选区 owner 未就绪")

    def test_1_hung_owner_times_out(self):
        self._spawn([sys.executable, self.hang_script, _TEST_SEL])
        time.sleep(0.6)   # 等其占住选区
        t0 = time.time()
        self.assertEqual(self.reader.targets(), [])
        dt = time.time() - t0
        self.assertGreaterEqual(dt, 0.5)   # 确实等待了超时
        self.assertLess(dt, 3.0)           # 超时后立即返回，不永久阻塞

    def test_2_text_roundtrip(self):
        path = os.path.join(_TMP, "text.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("异步选区读取 ✓")
        self._spawn_owner("text", path)
        cap = ClipboardMonitor._capture_from_reader(self.reader)
        self.assertEqual((cap.kind, cap.content), ("text", "异步选区读取 ✓"))

    def test_3_image_roundtrip(self):
        src = os.path.join(_TMP, "img.png")
        _pixbuf(30, 20, 0x22AA55FF).savev(src, "png", [], [])
        self._spawn_owner("image", src)
        cap = ClipboardMonitor._capture_from_reader(self.reader)
        self.assertEqual(cap.kind, "image")
        self.assertTrue(os.path.exists(cap.content))

    def test_4_large_text_incr(self):
        # 超过服务器最大请求长度 → GTK owner 走 INCR 分块传输
        units = self.reader._display.display.info.max_request_length
        size = units * 4 + 200 * 1024
        big = ("0123456789abcdef" * 6 + "\n") * (size // 100)
        path = os.path.join(_TMP, "big.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(big)
        self._spawn_owner("text", path)
        raw = self.reader.fetch("UTF8_STRING")
        self.assertIsNotNone(raw)
        self.assertEqual(raw.decode("utf-8"), big)

    def test_5_no_owner_returns_fast(self):
        t0 = time.time()
        self.assertEqual(self.reader.targets(), [])
        self.assertLess(time.time() - t0, 0.5)


if __name__ == "__main__":
    unittest.main()
