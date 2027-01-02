"""剪贴板监听与写回（GTK3）。

- X11 等原生会话：Gtk.Clipboard 的 "owner-change" 信号仅作触发器（非阻塞），
  实际读取在常驻工作线程中经独立 X 连接完成（x11clip.ClipboardReader，
  带超时 + INCR），源应用挂起不再冻结守护进程；图片 PNG 原始字节直存
  （免重编码），编码/转码全部在后台线程。读取器不可用时回退 GTK 同步路径；
- Wayland：优先 `wl-paste --watch`（需合成器支持 data-control），
  选区变化时由子进程 `clipv _ingest` 采集（文本与图片，按 CLIPBOARD_TYPE
  判定，sensitive 状态跳过）并经 IPC 回传；不可用时降级并上报。
"""
from __future__ import annotations

import hashlib
import logging
import os
import queue
import signal
import sys
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # noqa: E402

from . import config as cfg_mod
from .images import (IMAGE_KIND, is_image_path, load_pixbuf, save_image_file,
                     save_pixbuf_as_png, save_png_bytes, uri_to_path)
from .session import SessionInfo
from .store import content_hash
from .privacy import file_selection, is_paused, is_sensitive
from .wlclip import is_sensitive_mime
from .util import truncate_text

if TYPE_CHECKING:
    from .x11clip import ClipboardReader

log = logging.getLogger("clipv.clipboard")

_SELF_WRITE_WINDOW = 3.0   # 自身写回剪贴板的抑制窗口（秒）
_WATCH_RETRY_MIN = 5.0     # wl-paste 崩溃后的最小重试间隔

# 非 PNG 的图片目标（按偏好排序；PNG 目标单独走原始字节直存路径）
_IMAGE_TARGET_PREF = ("image/jpeg", "image/webp", "image/bmp",
                      "image/tiff", "image/gif", "image/x-bmp")
_TEXT_TARGETS = ("text/uri-list", "x-special/gnome-copied-files", "UTF8_STRING", "text/plain;charset=utf-8",
                 "text/plain", "TEXT", "STRING")
_LATIN1_TARGETS = ("TEXT", "STRING")


@dataclass
class _Capture:
    kind: str        # "text" | "image"（IMAGE_KIND）
    content: str     # 文本内容，或图片仓库中的 PNG 路径


class ClipboardMonitor:
    """剪贴板变化监听器。on_captured(content, source_app, source_class)。"""

    def __init__(self, session: SessionInfo, config: cfg_mod.Config,
                 x11=None, on_captured=None, on_degraded=None):
        self.session = session
        self.config = config
        self._db_path = config.db_path()
        self.x11 = x11
        self._on_captured = on_captured
        self._on_degraded = on_degraded
        self._suppress_hash: str = ""
        self._suppress_at: float = 0.0
        self._clipboard: Optional[Gtk.Clipboard] = None
        self._owner_handler = 0
        self._debounce_source = 0
        self._source = (None, None)
        self._watch_pid = 0
        self._watch_retry = _WATCH_RETRY_MIN
        self._watch_fail_count = 0
        self._watch_restart_source = 0
        self._stopping = False
        self._degraded_emitted = False
        # 异步选区读取（X11）：常驻工作线程 + 只保留最新一次触发
        self._reader: Optional[ClipboardReader] = None
        self._worker: Optional[threading.Thread] = None
        self._queue: "queue.Queue" = queue.Queue()
        self._read_gen = 0
        self._read_warned = False
        # 图片自写回抑制：原始字节直存条目的路径回写后会被 GDK 重编码成
        # 不同字节（路径不同），改用像素指纹判定（仅抑制窗口内生效）
        self._suppress_image_path: str = ""
        self._suppress_image_at: float = 0.0

    # ------------------------------------------------------------ 生命周期
    @property
    def watch_running(self) -> bool:
        return bool(self._watch_pid if self.session.is_wayland else self._owner_handler)

    def start(self) -> None:
        if self.session.is_wayland:
            self._start_wayland_watch()
        else:
            self._clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            self._owner_handler = self._clipboard.connect(
                "owner-change", self._on_owner_change)
            try:
                from .x11clip import ClipboardReader
                self._reader = ClipboardReader()
            except Exception as exc:
                self._reader = None
                log.warning("X11 异步选区读取不可用，回退 GTK 同步路径：%s",
                            exc)
            if self._reader is not None:
                self._worker = threading.Thread(
                    target=self._read_worker_loop, name="clipv-clip-read",
                    daemon=True)
                self._worker.start()
                log.info("剪贴板监听已启动（owner-change → 异步选区读取）")
            else:
                log.info("剪贴板监听已启动（GTK owner-change，同步读取）")

    def stop(self) -> None:
        self._stopping = True
        self._remove_debounce()
        if self._watch_restart_source:
            GLib.source_remove(self._watch_restart_source)
            self._watch_restart_source = 0
        if self._watch_pid:
            try:
                os.kill(self._watch_pid, signal.SIGTERM)
            except OSError:
                pass
            self._watch_pid = 0
        if self._worker is not None:
            self._queue.put(None)   # 唤醒工作线程退出并关闭其 X 连接
            self._worker = None
        elif self._reader is not None:
            self._reader.close()
            self._reader = None
        if self._clipboard is not None:
            try:
                if self._owner_handler:
                    self._clipboard.disconnect(self._owner_handler)
            except Exception:
                pass
            self._owner_handler = 0
            self._clipboard = None

    # ------------------------------------------------------------ 自身写回
    def mark_self_write(self, content: str) -> None:
        """在写回剪贴板前调用，避免把自身的写入记录为一次复制。"""
        self._suppress_hash = content_hash(content)
        self._suppress_at = time.monotonic()

    def mark_self_write_image(self, path: str) -> None:
        """图片回写后在抑制窗口内按像素指纹屏蔽自身写入的重新捕获。"""
        self._suppress_image_path = path
        self._suppress_image_at = time.monotonic()

    def is_self_write(self, content: str) -> bool:
        if not self._suppress_hash:
            return False
        if time.monotonic() - self._suppress_at > _SELF_WRITE_WINDOW:
            self._suppress_hash = ""
            return False
        if content_hash(content) == self._suppress_hash:
            self._suppress_hash = ""
            return True
        return False

    def invalidate(self):
        self._remove_debounce()
        self._read_gen += 1

    def _blocked(self):
        return (self._stopping or bool(self.config.load_error) or is_paused(self.config)
                or self.config.db_path() != self._db_path)

    # ------------------------------------------------------------ X11 触发
    def _on_owner_change(self, _clipboard, _event) -> None:
        self.invalidate()
        if self._blocked():
            return
        self._source = (None, None)
        if self.x11 is not None:
            try:
                self._source = self.x11.window_info(self.x11.active_window())
            except Exception:
                log.debug("获取来源窗口失败", exc_info=True)
        if self._ignored(*self._source):
            return
        ms = max(60, int(self.config.get("daemon.poll_interval_ms")))
        self._debounce_source = GLib.timeout_add(ms, self._on_change_debounce)

    def _remove_debounce(self) -> None:
        if self._debounce_source:
            GLib.source_remove(self._debounce_source)
            self._debounce_source = 0

    def _on_change_debounce(self) -> bool:
        """防抖到期（主线程）：提交异步读取，或走 GTK 同步回退路径。"""
        self._debounce_source = 0
        if self._stopping:
            return False
        if self._reader is not None and self._worker is not None:
            self._queue.put((self._read_gen, *self._source))
        else:
            self._read_clipboard()   # 回退：GTK 同步路径
        return False

    # ------------------------------------------------------------ 异步读取（工作线程）
    def _read_worker_loop(self) -> None:
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break
                gen, source_app, source_class = item
                # 只处理最新一次触发（丢弃排队中的过期请求）
                while True:
                    try:
                        nxt = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is None:
                        return
                    gen, source_app, source_class = nxt
                if self._stopping:
                    break
                if gen != self._read_gen or self._blocked():
                    continue
                try:
                    capture = self._capture_from_reader(
                        self._reader, lambda: gen != self._read_gen or self._blocked())
                except Exception:
                    if not self._read_warned:
                        self._read_warned = True
                        log.warning("剪贴板读取失败（同类错误后续仅 debug）",
                                    exc_info=True)
                    else:
                        log.debug("剪贴板读取失败", exc_info=True)
                    capture = None
                if capture is not None:
                    if capture.kind == IMAGE_KIND:
                        capture = self._suppress_image_self_write(capture)
                if capture is not None:
                    GLib.idle_add(self._apply_capture, gen, capture,
                                  source_app, source_class)
        finally:
            if self._reader is not None:
                self._reader.close()

    def _apply_capture(self, gen: int, capture: _Capture,
                       source_app, source_class) -> bool:
        if self._stopping or gen != self._read_gen:
            return False   # 已有更新的剪贴板变化在排队
        self._consider_capture(capture.content, query_source=False,
                               source_app=source_app,
                               source_class=source_class, kind=capture.kind)
        return False

    @staticmethod
    def _decode_image_bytes(raw: bytes):
        """在工作线程解码任意图片格式字节流（GdkPixbuf 线程安全）。"""
        try:
            loader = GdkPixbuf.PixbufLoader()
            loader.write(raw)
            loader.close()
            return loader.get_pixbuf()
        except Exception:
            return None

    @staticmethod
    def _image_fingerprint(path: str):
        """工作线程：图片像素指纹（尺寸+通道+像素哈希，不含行填充字节）。"""
        try:
            pixbuf = load_pixbuf(path)
        except Exception:
            pixbuf = None
        if pixbuf is None:
            return None
        w, h = pixbuf.get_width(), pixbuf.get_height()
        n = pixbuf.get_n_channels()
        stride = pixbuf.get_rowstride()
        data = pixbuf.get_pixels()
        row_len = w * n
        hsh = hashlib.sha256()
        if stride == row_len:
            hsh.update(data)
        else:
            for y in range(h):
                hsh.update(data[y * stride:y * stride + row_len])
        return w, h, n, hsh.hexdigest()

    def _suppress_image_self_write(self, capture: _Capture) -> Optional[_Capture]:
        """工作线程：抑制窗口内，像素与刚写回的图片一致则丢弃本次捕获。

        原始字节直存的条目回写后经 GDK 重编码，字节/路径必然变化，
        因此按像素指纹而非路径哈希判定自写回。
        """
        path = self._suppress_image_path
        if not path:
            return capture
        if time.monotonic() - self._suppress_image_at > _SELF_WRITE_WINDOW:
            self._suppress_image_path = ""
            return capture
        if capture.content == path:
            self._suppress_image_path = ""
            return None
        fp_new = ClipboardMonitor._image_fingerprint(capture.content)
        fp_old = ClipboardMonitor._image_fingerprint(path)
        if fp_new is not None and fp_new == fp_old:
            self._suppress_image_path = ""
            log.debug("忽略自身写回的图片（像素指纹一致）")
            return None
        return capture

    @staticmethod
    def _capture_from_reader(reader, cancelled=lambda: False) -> Optional[_Capture]:
        """工作线程：按既有语义从选区读取并生成待记录条目。

        图像优先：优先 image/png 原始字节直存（免重编码）；其余图片
        目标解码后转 PNG；文本为兜底，其中「图片文件路径」转存为图片。
        """
        targets = reader.targets()
        if not targets:
            return None
        target_set = set(targets)
        if cancelled() or any(is_sensitive_mime(t) for t in targets):
            return None
        if "image/png" in target_set:
            raw = reader.fetch("image/png")
            if raw and not cancelled():
                path = save_png_bytes(raw)
                if path:
                    return _Capture(IMAGE_KIND, path)
        other = next((t for t in _IMAGE_TARGET_PREF if t in target_set), None)
        if other is None:
            other = next((t for t in targets
                          if t.startswith("image/")
                          and t not in ("image/png", "image/svg+xml")), None)
        if other is not None:
            raw = reader.fetch(other)
            if raw:
                pixbuf = ClipboardMonitor._decode_image_bytes(raw)
                if pixbuf is not None and not cancelled():
                    path = save_pixbuf_as_png(pixbuf)
                    if path:
                        return _Capture(IMAGE_KIND, path)
        content = ClipboardMonitor._read_text_from_reader(reader, target_set)
        if content and not cancelled():
            uri = file_selection(content)
            path = uri_to_path(uri) if uri else None
            if path and is_image_path(path):
                saved = save_image_file(path)
                if saved:
                    return _Capture(IMAGE_KIND, saved)
            return _Capture("text", content)
        return None

    @staticmethod
    def _read_text_from_reader(reader, target_set) -> Optional[str]:
        for name in _TEXT_TARGETS:
            if name not in target_set:
                continue
            raw = reader.fetch(name)
            if not raw:
                continue
            encoding = "latin-1" if name in _LATIN1_TARGETS else "utf-8"
            return raw.decode(encoding, errors="replace")
        return None

    # ------------------------------------------------------------ GTK 同步回退路径
    def _read_clipboard(self) -> bool:
        self._debounce_source = 0
        clipboard = self._clipboard
        if clipboard is None or self._blocked():
            return False
        try:
            success, targets = clipboard.wait_for_targets()
            if not success or any(is_sensitive_mime(atom.name()) for atom in targets):
                return False
            # 图像数据优先（截图工具/浏览器复制图片时常同时携带文本）
            if clipboard.wait_is_image_available():
                pixbuf = clipboard.wait_for_image()
                if pixbuf is not None:
                    path = save_pixbuf_as_png(pixbuf)
                    if path:
                        self._consider_capture(path, query_source=True,
                                               kind=IMAGE_KIND)
                        return False
            content = clipboard.wait_for_text()
        except Exception as exc:  # 剪贴板读取偶发失败（源应用退出等）
            log.debug("读取剪贴板失败：%s", exc)
            return False
        if content:
            if self._capture_image_file(content):
                return False
            self._consider_capture(content, query_source=True)
        return False

    def _capture_image_file(self, content: str) -> bool:
        """剪贴板文本为单个图片文件路径/URI 时，转存为图片条目。"""
        uri = file_selection(content)
        path = uri_to_path(uri) if uri else None
        if self._blocked() or not path or not is_image_path(path):
            return False
        saved = save_image_file(path)
        if not saved:
            return False
        self._consider_capture(saved, query_source=True, kind=IMAGE_KIND)
        return True

    # ------------------------------------------------------------ Wayland
    def _start_wayland_watch(self) -> None:
        wl_paste = self.session.tool_path("wl-paste")
        if not wl_paste or not self.session.wl_data_control:
            reason = ("未安装 wl-clipboard（wl-paste）" if not wl_paste
                      else "后台读取探测失败，请检查 Wayland 连接和 data-control 支持")
            self._report_degraded(reason)
            return
        pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        existing = os.environ.get("PYTHONPATH", "")
        envp = [f"{k}={v}" for k, v in os.environ.items() if k != "PYTHONPATH"]
        envp.append("PYTHONPATH="
                    + pkg_root + (os.pathsep + existing if existing else ""))
        argv = [wl_paste, "--watch", sys.executable, "-m", "clipv", "_ingest"]
        try:
            pid = GLib.spawn_async(
                argv, envp=envp,
                flags=GLib.SpawnFlags.DO_NOT_REAP_CHILD
                | GLib.SpawnFlags.SEARCH_PATH)[0]
        except GLib.Error as exc:
            self._report_degraded(f"启动 wl-paste 监听失败：{exc.message}")
            return
        self._watch_pid = pid
        GLib.child_watch_add(GLib.PRIORITY_DEFAULT, pid, self._on_watch_exit)
        log.info("Wayland 剪贴板监听已启动（wl-paste --watch，文本+图片，pid=%d）",
                 pid)

    def _on_watch_exit(self, pid: int, status: int) -> None:
        if self._stopping or pid != self._watch_pid:
            return
        self._watch_pid = 0
        code = os.waitstatus_to_exitcode(status)
        log.warning("wl-paste 监听进程退出（code=%s），%s 秒后重试",
                    code, int(self._watch_retry))
        self._watch_fail_count += 1
        if self._watch_fail_count <= 3 and code != 0:
            self._report_degraded("wl-paste 监听异常退出，剪贴板监听可能不可用")
        self._watch_restart_source = GLib.timeout_add_seconds(
            int(self._watch_retry), self._restart_watch)
        self._watch_retry = min(self._watch_retry * 2, 60.0)

    def _restart_watch(self) -> bool:
        self._watch_restart_source = 0
        if not self._stopping:
            self._start_wayland_watch()
        return False

    def _report_degraded(self, reason: str) -> None:
        message = f"剪贴板监听已降级：{reason}"
        log.warning("%s", message)
        if not self._degraded_emitted:
            self._degraded_emitted = True
            if self._on_degraded is not None:
                self._on_degraded(message)

    # ------------------------------------------------------------ 公共入口
    def _ignored(self, app, app_class) -> bool:
        source = f"{app or ''} {app_class or ''}".lower()
        return any(pattern and pattern in source for pattern in self.config.get("ignore.apps"))

    def _consider_capture(self, content: str, query_source: bool,
                          source_app: Optional[str] = None,
                          source_class: Optional[str] = None,
                          kind: str = "text") -> None:
        """外部内容（GTK 信号、_ingest 或 IPC add）统一去噪后上报。"""
        if not isinstance(content, str) or "\x00" in content or self._blocked():
            return
        if (kind != IMAGE_KIND and self.config.get("privacy.skip_sensitive")
                and is_sensitive(content)):
            return
        if not content.strip():
            return  # 纯空白无记录价值
        if self.is_self_write(content):
            log.debug("忽略自身写回内容（len=%d）", len(content))
            return
        if kind == IMAGE_KIND:
            if not os.path.isfile(content):
                log.debug("图片文件不存在，跳过记录：%s", content)
                return
            # Wayland ingest 等非工作线程路径：图片回写后 GDK 会重编码，
            # 按像素指纹抑制自身写回产生的重复条目（抑制窗口内才执行）
            if self._suppress_image_path and (self.session.is_wayland or query_source):
                if self._suppress_image_self_write(
                        _Capture(IMAGE_KIND, content)) is None:
                    return
        else:
            max_bytes = int(self.config.get("history.max_item_kb")) * 1024
            content = truncate_text(content, max_bytes)

        if query_source:
            source_app, source_class = self._source
        if self._ignored(source_app, source_class):
            return
        if self._on_captured is not None:
            self._on_captured(content, source_app, source_class, kind)

    def ingest_external(self, content: str, source_app: Optional[str] = None,
                        source_class: Optional[str] = None,
                        kind: str = "text") -> None:
        """由 `clipv _ingest` / `clipv add` 等外部入口触发。"""
        self._consider_capture(content, query_source=False,
                               source_app=source_app, source_class=source_class,
                               kind=kind)


def set_clipboard(content: str) -> None:
    """写回文本到系统剪贴板（调用前需先 mark_self_write）。"""
    clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    clipboard.set_text(content, -1)
    clipboard.store()


def set_clipboard_image(path: str, pixbuf=None) -> bool:
    """写回图片到系统剪贴板（调用前需先 mark_self_write）。

    返回是否成功；图片文件缺失/损坏时返回 False。
    """
    if pixbuf is None:
        pixbuf = load_pixbuf(path)
    if pixbuf is None:
        return False
    clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    clipboard.set_image(pixbuf)
    clipboard.store()
    return True
