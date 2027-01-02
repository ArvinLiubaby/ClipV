"""ClipV 守护进程：剪贴板监听 + 全局热键 + 面板 + IPC 的编排层（GTK3/GLib）。"""
from __future__ import annotations

import logging
import os
import shutil
import signal
import sys
import threading
from typing import Any, Dict, List, Optional, Tuple

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

from . import __app_name__, __version__, config as cfg_mod, ipc, session as session_mod
from . import tray as tray_mod
from .clipboard import ClipboardMonitor, set_clipboard, set_clipboard_image
from .config import Config
from .images import IMAGE_KIND, gc_orphan_images
from .panel import ClipvPanel
from .paste import paste_ctrl_v
from .privacy import is_paused, pause_label, pause_until
from .store import Store, open_store
from .util import send_notification, setup_logging

log = logging.getLogger("clipv.daemon")

_QUIT_GRACE_MS = 200        # 先回响应再退出
_PASTE_FOCUS_DELAY_MS = 90  # 激活目标窗口后等待焦点切换
_FOCUS_CHECK_DELAY_MS = 120  # 面板显示后校验输入焦点的延迟
_IMAGE_GC_INTERVAL_S = 60    # 孤儿图片文件清理周期


class Daemon:
    def __init__(self, detached: bool = False):
        self.detached = detached
        self.loop = GLib.MainLoop()
        self.config: Config = Config.load()
        self.session = session_mod.detect()
        self.store: Store = open_store(self.config)
        self.x11 = None
        self._x11_source = 0
        self._config_source = 0
        self._gc_source = 0
        self._signal_sources: List[int] = []
        self._shutting_down = False
        self._target_wid: Optional[int] = None
        self._paste_source = 0
        self._focus_source = 0
        self._hotkey_warned = False
        self._hotkey_owner: Optional[str] = None  # de / self / conflict

        if self.session.is_x11:
            self._init_x11()

        self.monitor = ClipboardMonitor(
            self.session, self.config, x11=self.x11,
            on_captured=self._on_captured, on_degraded=self._on_degraded)
        self.panel = ClipvPanel(self.store, self.config,
                                on_activate=self._on_activated,
                                on_settings=self.show_settings_dialog,
                                on_pause=self.set_pause)
        self.ipc_server = ipc.IpcServer(cfg_mod.socket_path(),
                                        self._ipc_handler_thread)
        self.tray: Optional[tray_mod.TrayIcon] = None
        self._settings_dialog = None
        self._clipboard_owner = None
        self._write_serial = 0
        self._paused = is_paused(self.config)
        self._hotkey_dialog: Optional[Gtk.Dialog] = None
        self._about_dialog: Optional[Gtk.Dialog] = None

    # ------------------------------------------------------------ 初始化
    def _init_x11(self) -> None:
        try:
            from .x11util import X11, X11Unavailable
        except ImportError:
            log.warning("未安装 python-xlib，使用 GTK 剪贴板兼容模式")
            return
        try:
            self.x11 = X11()
        except X11Unavailable as exc:
            log.warning("X11 连接失败，热键/来源应用/自动粘贴降级：%s", exc)
            self.x11 = None

    def start(self) -> bool:
        if self.session.session_type == "none":
            log.error("未检测到图形会话（DISPLAY/WAYLAND_DISPLAY 均未设置）")
            print("错误：未检测到图形会话，无法启动。请运行 `clipv doctor` 查看诊断。",
                  file=sys.stderr)
            return False
        try:
            self.ipc_server.start()
        except ipc.IpcAlreadyRunning as exc:
            print(f"{exc}", file=sys.stderr)
            return False

        self._install_signals()
        self._grab_hotkey()
        if self.x11 is not None:
            self._x11_source = GLib.io_add_watch(
                self.x11.fileno(), GLib.IOCondition.IN, self._on_x11_events)
        self.monitor.start()
        self.tray = tray_mod.create_tray(
            on_show=self.show_panel, on_quit=self._schedule_quit,
            on_settings=self.show_hotkey_dialog,
            on_about=self.show_about_dialog, on_pause=self.set_pause,
            on_preferences=self.show_settings_dialog)
        if self.tray:
            self.tray.set_paused(self._paused)
        self._config_source = GLib.timeout_add_seconds(2, self._on_config_tick)
        self._gc_images_tick()  # 启动时立即清理孤儿图片
        self._gc_source = GLib.timeout_add_seconds(
            _IMAGE_GC_INTERVAL_S, self._gc_images_tick)
        log.info("%s %s 已启动（会话=%s，桌面=%s，自动粘贴=%s）",
                 __app_name__, __version__, self.session.session_type,
                 self.session.desktop or "未知",
                 self.config.get("paste.auto_paste"))
        return True

    def _grab_hotkey(self) -> None:
        hotkey = self.config.get("hotkey.toggle")
        self._hotkey_warned = False
        if self.x11 is None:
            if not self.session.is_wayland:
                return
            # Wayland：普通应用无法抢占全局热键，只能由桌面环境绑定
            # `clipv toggle`（Cinnamon/GNOME 可经 shortcut install 自动写入）
            de_bound = False
            try:
                from .cli import de_binds_toggle
                de_bound = de_binds_toggle(hotkey)
            except Exception:
                log.debug("桌面环境快捷键检测失败", exc_info=True)
            if de_bound:
                self._hotkey_owner = "de"
                log.info("桌面环境已绑定 %s → clipv toggle（Wayland）", hotkey)
            else:
                self._hotkey_owner = "de-unbound"
                log.info(
                    "Wayland 会话无法自主注册全局热键：请将 %s 绑定到 "
                    "`clipv toggle`（GNOME/Cinnamon 可运行 `clipv shortcut install`）",
                    hotkey)
            return
        from .x11util import HotkeyConflict, X11Unavailable
        # 桌面环境已把该热键绑定到 `clipv toggle`（如 shortcut install 写入
        # 的 Cinnamon 快捷键）时优先让 DE 处理；但需实测 DE 是否真正持有
        # 该热键——部分桌面在绑定变更后会注销却未能重注册（空窗），
        # 此时由守护进程接管注册，保证物理按键始终可用
        de_bound = False
        try:
            from .cli import de_binds_toggle
            de_bound = de_binds_toggle(hotkey)
        except Exception:
            log.debug("桌面环境快捷键检测失败", exc_info=True)
        if de_bound:
            available = False
            try:
                available = self.x11.hotkey_grab_available(hotkey)
            except X11Unavailable as exc:
                log.warning("热键占用探测失败：%s", exc)
            if available:
                log.info("桌面环境绑定 %s 未实际生效，由守护进程接管注册", hotkey)
            else:
                if self._hotkey_owner == "self":
                    self.x11.ungrab_hotkey()
                self._hotkey_owner = "de"
                log.info("桌面环境已绑定 %s → clipv toggle，跳过自主注册", hotkey)
                return
        try:
            self.x11.grab_hotkey(hotkey)
            self._hotkey_owner = "self"
        except HotkeyConflict:
            self._hotkey_warned = True
            self._hotkey_owner = "conflict"
            note = (f"全局快捷键 {hotkey} 已被其他程序占用。"
                    "可运行 `clipv shortcut install` 重绑，"
                    "或在桌面环境快捷键里绑定 `clipv toggle`。")
            log.warning("%s", note)
            send_notification("ClipV", note)
        except X11Unavailable as exc:
            self._hotkey_owner = None
            log.warning("注册全局快捷键失败：%s", exc)

    def set_pause(self, minutes):
        try:
            self.config.reload_if_changed()
            self.config.set("privacy.pause_until", pause_until(minutes))
        except (OSError, ValueError, cfg_mod.ConfigError) as exc:
            send_notification("ClipV", f"记录策略未保存：{exc}")
            return False
        self._sync_pause()
        return True

    def _sync_pause(self):
        paused = is_paused(self.config)
        if self._paused != paused:
            self.monitor.invalidate()
        self._paused = paused
        if self.tray:
            self.tray.set_paused(paused)
        self.panel.refresh_theme()

    def show_settings_dialog(self):
        from .settings_dialog import SettingsDialog
        from .backup_dialog import show_backup
        if self._settings_dialog is None:
            def saved():
                self._apply_config(force=True)
                self._gc_images_tick()
            dialog = SettingsDialog(self.config, self.store, saved, self.show_hotkey_dialog,
                                    lambda: show_backup(dialog, self.store),
                                    lambda: show_backup(dialog, self.store, restore=True))
            self._settings_dialog = dialog
            dialog.connect("destroy", lambda *_: setattr(self, "_settings_dialog", None))
            dialog.show_all()
        self._settings_dialog.present()
        return True

    # ------------------------------------------------------------ 快捷键设置
    def show_hotkey_dialog(self) -> bool:
        """打开快捷键设置对话框（托盘菜单 / `clipv shortcut edit` 入口）。

        对话框已打开时置顶聚焦；返回是否已成功显示。
        """
        if self._hotkey_dialog is not None:
            self._hotkey_dialog.present()
            return True
        try:
            from .hotkey_dialog import HotkeyDialog
            dialog = HotkeyDialog(self.config.get("hotkey.toggle"),
                                  on_save=self._apply_hotkey_setting,
                                  theme=self.config.get("ui.theme"))
            if self._settings_dialog is not None:
                dialog.set_transient_for(self._settings_dialog)
                dialog.set_destroy_with_parent(True)
            dialog.connect("destroy",
                           lambda *_: setattr(self, "_hotkey_dialog", None))
            self._hotkey_dialog = dialog
            dialog.show_all()
            dialog.present()
            return True
        except Exception:
            self._hotkey_dialog = None
            log.exception("打开快捷键设置对话框失败")
            return False

    def show_about_dialog(self) -> bool:
        """打开关于对话框（托盘菜单「关于 ClipV」/ `clipv about` 入口）。

        对话框已打开时置顶聚焦；返回是否已成功显示。
        """
        if self._about_dialog is not None:
            self._about_dialog.present()
            return True
        try:
            from .about_dialog import AboutDialog
            dialog = AboutDialog(theme=self.config.get("ui.theme"))
            dialog.connect("destroy",
                           lambda *_: setattr(self, "_about_dialog", None))
            self._about_dialog = dialog
            dialog.show_all()
            dialog.present()
            return True
        except Exception:
            self._about_dialog = None
            log.exception("打开关于对话框失败")
            return False

    def _apply_hotkey_setting(self, hotkey: str) -> Tuple[bool, str]:
        """应用新快捷键：写配置 → 更新桌面绑定（Cinnamon/GNOME 系）→ 立即重新注册。

        返回 (是否成功, 反馈信息)，失败信息由对话框展示。
        """
        try:
            self.config.reload_if_changed()
            if self.config.load_error:
                return False, "配置文件有误，请修复后再保存快捷键"
            previous = self.config.get("hotkey.toggle")
            normalized = self.config.set("hotkey.toggle", hotkey)
        except Exception as exc:
            return False, f"保存配置失败：{exc}"

        from .cli import (_clipv_command, _is_gnome_desktop,
                          _shortcut_install_cinnamon, _shortcut_install_gnome)
        desktop = self.session.desktop.lower()
        de_msg = None
        if ("cinnamon" in desktop or _is_gnome_desktop(desktop)) and shutil.which("gsettings"):
            try:
                install = (_shortcut_install_cinnamon if "cinnamon" in desktop
                           else _shortcut_install_gnome)
                rc = install(normalized, _clipv_command())
            except Exception:
                log.exception("写入桌面快捷键失败")
                rc = 1
            if rc != 0:
                self.config.set("hotkey.toggle", previous)
                return False, "桌面绑定失败，已恢复原配置。请检查快捷键冲突或桌面设置。"
        elif not self.session.is_x11:
            # Wayland 其他桌面：无法程序化绑定桌面热键
            de_msg = (f"已保存快捷键 {normalized}，但当前桌面无法自动绑定；"
                      "请在系统设置中把 `clipv toggle` 绑定到该组合")

        self._apply_config(force=True)   # 立即按新键重新注册/接管（不等轮询）
        if de_msg is not None:
            return False, de_msg
        if self._hotkey_owner == "conflict":
            self.config.set("hotkey.toggle", previous)
            self._apply_config(force=True)
            return False, f"{normalized} 已被占用，已恢复原配置"
        send_notification("ClipV", f"快捷键已更新：{normalized}")
        return True, normalized

    def _install_signals(self) -> None:
        def on_signal():
            # 信号在主循环中直接回调（GLib unix signal source），退出安全
            self._schedule_quit()
            return GLib.SOURCE_REMOVE
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self._signal_sources.append(
                    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, on_signal))
            except Exception:
                log.debug("注册信号处理失败：%s", sig)

    # ------------------------------------------------------------ 热键
    def _on_x11_events(self, _fd, _condition) -> bool:
        assert self.x11 is not None
        self.x11.process_events(self.toggle_panel)
        return True

    def toggle_panel(self) -> None:
        if self.panel.is_visible():
            self.panel.hide_panel()
            return
        self.show_panel()

    def _cancel_pending(self) -> None:
        self._write_serial += 1
        self._clipboard_owner = None
        if self._paste_source:
            GLib.source_remove(self._paste_source)
            self._paste_source = 0
        if self._focus_source:
            GLib.source_remove(self._focus_source)
            self._focus_source = 0

    def show_panel(self) -> None:
        self._cancel_pending()
        if self.panel.is_visible():
            self.panel.present()
            return
        # 记录目标窗口必须在面板取得焦点之前（供自动粘贴时恢复）
        if self.x11 is not None:
            try:
                self._target_wid = self.x11.active_window()
            except Exception:
                self._target_wid = None
        self.panel.show_at_cursor()
        # 兜底：present() 被 WM 焦点窃取防护拒绝时，X11 层强制聚焦
        if self.x11 is not None:
            self._focus_source = GLib.timeout_add(_FOCUS_CHECK_DELAY_MS, self._ensure_panel_focus)

    def _ensure_panel_focus(self) -> bool:
        """面板显示后校验输入焦点；仍留在原窗口时强制聚焦。"""
        self._focus_source = 0
        if self.x11 is None or not self.panel.is_visible():
            return False
        try:
            wid = self.panel.xid()
            if not wid:
                return False
            current = self.x11.active_window()
            if current != wid and current in (None, self._target_wid):
                if self.x11.force_focus(wid):
                    log.info("面板未获得焦点，已强制聚焦（wid=%s）", hex(wid))
        except Exception:
            log.debug("面板焦点校验失败", exc_info=True)
        return False

    # ------------------------------------------------------------ 剪贴板
    def _on_captured(self, content: str, source_app, source_class,
                     kind: str = "text") -> None:
        # 当桌面已报告更新时，取消尚未发出的旧粘贴（Wayland 不提供全局窗口句柄）。
        if self._paste_source:
            self._cancel_pending()
            self._content_changed()
        entry, action = self.store.add(content, source_app, source_class,
                                       kind=kind)
        log.debug("记录剪贴板（%s，kind=%s，len=%d，id=%d）",
                  action, kind, len(content), entry.id)
        if self.panel.is_visible():
            self.panel.reload()

    def _on_degraded(self, message: str) -> None:
        send_notification("ClipV", message)

    # ------------------------------------------------------------ 面板确认
    def _on_activated(self, entry, want_paste: bool) -> None:
        self._cancel_pending()
        if entry.kind == IMAGE_KIND:
            # 原图解码不阻塞 GTK；再次呼出、切换剪贴板或退出均取消旧请求。
            from .images import load_pixbuf
            serial = self._write_serial
            owner = self.x11.clipboard_owner() if self.x11 else None

            def decoded(pixbuf):
                if self._shutting_down or serial != self._write_serial:
                    return False
                if self.x11 and self.x11.clipboard_owner() != owner:
                    self._content_changed()
                    return False
                if pixbuf is None:
                    send_notification("ClipV", "图片文件已丢失或损坏，无法复制")
                    return False
                self._commit_selection(entry, want_paste, pixbuf)
                return False

            def worker():
                GLib.idle_add(decoded, load_pixbuf(entry.content))
            threading.Thread(target=worker, name="clipv-image-copy", daemon=True).start()
            return
        self._commit_selection(entry, want_paste)

    def _commit_selection(self, entry, want_paste, pixbuf=None):
        self.monitor.mark_self_write(entry.content)
        if entry.kind == IMAGE_KIND:
            self.monitor.mark_self_write_image(entry.content)
            if not set_clipboard_image(entry.content, pixbuf):
                return
        else:
            set_clipboard(entry.content)
        if self.x11 is not None:
            self._clipboard_owner = self.x11.clipboard_owner()
        if (entry.id and not self.config.load_error and self.config.db_path() == self.store.path
                and not is_paused(self.config)):
            # 已有条目只更新时间，不重新插入已被其他操作删除的记录，也不触发容量裁剪。
            self.store.promote(entry.id)

        if not want_paste or not self.config.get("paste.auto_paste"):
            log.debug("已写回剪贴板（自动粘贴关闭或仅复制）")
            return
        delay = int(self.config.get("paste.delay_ms"))
        self._paste_source = GLib.timeout_add(delay, self._do_paste_oneshot)

    def _do_paste_oneshot(self) -> bool:
        self._paste_source = 0
        if self.panel.is_visible() or self._shutting_down:
            return False
        if self.session.is_x11:
            if self.x11 is not None and not self._owner_matches():
                self._content_changed()
                return False
            # 目标消失或用户已切到第三个窗口时，绝不能向未知窗口粘贴。
            target = self._target_wid
            if (not target or self.x11 is None
                    or self.x11.active_window() not in (None, target, self.panel.xid())
                    or not self.x11.activate_window(target)):
                self._paste_cancelled()
                return False
            self._paste_source = GLib.timeout_add(_PASTE_FOCUS_DELAY_MS, self._inject_oneshot)
        else:
            self._inject_ctrl_v()
        return False

    def _inject_oneshot(self) -> bool:
        self._paste_source = 0
        if self.panel.is_visible() or self._shutting_down:
            return False
        if not self._target_wid or self.x11.active_window() != self._target_wid:
            self._paste_cancelled()
        elif not self._owner_matches():
            self._content_changed()
        else:
            self._inject_ctrl_v()
        return False

    def _owner_matches(self):
        expected = self._clipboard_owner
        return bool(expected and self.x11.clipboard_owner() == expected)

    @staticmethod
    def _content_changed():
        send_notification("ClipV", "剪贴板已变化，已取消本次粘贴")

    @staticmethod
    def _paste_cancelled() -> None:
        send_notification("ClipV", "目标窗口已变更，内容已复制，请手动粘贴")

    def _inject_ctrl_v(self) -> None:
        if self.session.is_wayland:
            # 外部工具可能等待合成器；GTK 必须继续为目标窗口提供选区数据。
            def worker():
                result = paste_ctrl_v(self.session)
                GLib.idle_add(self._paste_finished, result)
            threading.Thread(target=worker, name="clipv-wayland-paste", daemon=True).start()
            return
        self._paste_finished(paste_ctrl_v(self.session, self.x11))

    def _paste_finished(self, result) -> None:
        if self._shutting_down:
            return
        if result.ok:
            log.debug("已发送粘贴按键（%s，目标应用是否接受由桌面决定）", result.method)
        else:
            log.warning("自动粘贴不可用：%s", result.detail)
            send_notification(
                "ClipV", "已复制到剪贴板；自动粘贴不可用，请手动 Ctrl+V")

    # ------------------------------------------------------------ IPC
    def _ipc_handler_thread(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """IPC 服务线程的请求经 idle 回调切到主线程执行。"""
        box: Dict[str, Any] = {}
        event = threading.Event()
        GLib.idle_add(self._process_ipc_request, request, box, event)
        if not event.wait(timeout=8.0):
            return {"ok": False, "error": "请求处理超时"}
        return box.get("response", {"ok": False, "error": "无响应"})

    def _process_ipc_request(self, request, box, event) -> bool:
        try:
            box["response"] = self._dispatch(request)
        except Exception as exc:
            log.exception("处理请求失败：%s", request.get("cmd"))
            box["response"] = {"ok": False, "error": str(exc)}
        finally:
            event.set()
        return False

    def _dispatch(self, request: Dict[str, Any]) -> Dict[str, Any]:
        cmd = request.get("cmd", "")
        if cmd == "ping":
            return {"ok": True, "data": {"pid": os.getpid(),
                                         "version": __version__}}
        if cmd == "settings":
            return {"ok": self.show_settings_dialog()}
        if cmd == "pause":
            minutes = request.get("minutes")
            if type(minutes) is not int or not -1 <= minutes <= 1440:
                return {"ok": False, "error": "无效的暂停时长"}
            if not self.set_pause(minutes):
                return {"ok": False, "error": "未能保存记录策略"}
            return {"ok": True, "data": pause_label(self.config)}
        if cmd == "toggle":
            self.toggle_panel()
            return {"ok": True}
        if cmd == "show":
            self.show_panel()
            return {"ok": True}
        if cmd == "hide":
            self.panel.hide_panel()
            return {"ok": True}
        if cmd == "hotkey-dialog":
            return ({"ok": True} if self.show_hotkey_dialog()
                    else {"ok": False, "error": "打开快捷键设置对话框失败"})
        if cmd == "about-dialog":
            return ({"ok": True} if self.show_about_dialog()
                    else {"ok": False, "error": "打开关于对话框失败"})
        if cmd == "status":
            total, pinned = self.store.stats()
            return {"ok": True, "data": {
                "pid": os.getpid(),
                "version": __version__,
                "session": self.session.session_type,
                "desktop": self.session.desktop,
                "watch_running": self.monitor.watch_running,
                "paused": is_paused(self.config), "recording": pause_label(self.config),
                "db_path": self.store.path,
                "panel_visible": self.panel.is_visible(),
                "total": total, "pinned": pinned,
                "hotkey": self.config.get("hotkey.toggle"),
                "hotkey_conflict": self._hotkey_warned,
                "hotkey_owner": self._hotkey_owner,
                "auto_paste": self.config.get("paste.auto_paste"),
                "tray": self.tray.backend if self.tray is not None else "none",
            }}
        if cmd == "add":
            content = request.get("content", "")
            kind = request.get("kind") or "text"
            if kind not in ("text", "image"):
                return {"ok": False, "error": f"未知条目类型：{kind}"}
            if not isinstance(content, str) or "\x00" in content:
                return {"ok": False, "error": "无效的剪贴板内容"}
            if not all(isinstance(request.get(k), (str, type(None)))
                       for k in ("source_app", "source_class")):
                return {"ok": False, "error": "无效的来源信息"}
            if kind == IMAGE_KIND and not os.path.isfile(content):
                return {"ok": False, "error": "图片文件不存在"}
            if self.config.load_error or self.config.db_path() != self.store.path:
                return {"ok": False, "error": "配置有误或数据目录已更改，请检查配置并重启"}
            if request.get("source_app") == "cli":
                from .privacy import is_sensitive
                if self._paused or (self.config.get("privacy.skip_sensitive") and is_sensitive(content)):
                    return {"ok": False, "error": "当前采集策略已阻止写入"}
            self.monitor.ingest_external(
                content, source_app=request.get("source_app"),
                source_class=request.get("source_class"), kind=kind)
            return {"ok": True}
        if cmd == "clear":
            if self.config.load_error or self.config.db_path() != self.store.path:
                return {"ok": False, "error": "数据库配置待确认，请先检查配置并重启"}
            if not isinstance(request.get("all", False), bool):
                return {"ok": False, "error": "清空范围必须为布尔值"}
            self.panel.forget_undo()
            if request.get("all"):
                removed = self.store.clear_all()
            else:
                removed = self.store.clear_unpinned()
            if self.panel.is_visible():
                self.panel.reload()
            self._gc_images_tick()  # 清理被清空条目的图片文件
            return {"ok": True, "data": {"removed": removed}}
        if cmd == "list":
            entries = self.store.list(query=request.get("query"))
            return {"ok": True, "data": [
                {"id": e.id, "kind": e.kind, "content": e.content,
                 "pinned": e.pinned, "captured_at": e.captured_at,
                 "source_app": e.source_app}
                for e in entries]}
        if cmd == "reload":
            self._apply_config(force=True)
            return {"ok": True}
        if cmd == "quit":
            GLib.timeout_add(_QUIT_GRACE_MS, self._quit_oneshot)
            return {"ok": True}
        return {"ok": False, "error": f"未知命令：{cmd}"}

    def _quit_oneshot(self) -> bool:
        self._schedule_quit()
        return False

    def _on_config_tick(self) -> bool:
        self._apply_config()
        if self._paused != is_paused(self.config):
            self._sync_pause()
        return True

    def _gc_images_tick(self) -> bool:
        """周期清理不再被历史条目引用的图片文件。"""
        try:
            if self.config.load_error or self.config.db_path() != self.store.path:
                return True
            if self.store.maintain(self.config.get("history.retention_days"),
                                   self.config.get("history.image_quota_mb")) and self.panel.is_visible():
                self.panel.reload()
            if not self.panel.undo_pending:
                gc_orphan_images(self.store, grace_seconds=30)
        except Exception:
            log.debug("图片清理失败", exc_info=True)
        return True

    def _apply_config(self, force: bool = False) -> None:
        last_error = self.config.load_error
        changed = self.config.reload_if_changed() or force
        if self.config.load_error and self.config.load_error != last_error:
            log.warning("配置有误，采集已暂停：%s", self.config.load_error)
            self.monitor.invalidate()
            send_notification("ClipV", "配置有误，已暂停采集，请通过 clipv config edit 修复")
        if not changed:
            return
        if self.store.path != self.config.db_path():
            send_notification("ClipV", "存储位置已变更，请重启切换；已暂停采集和清理")
            self.monitor.invalidate()
        self.store.max_items = self.config.get("history.max_items")
        self._sync_pause()
        if self.panel.is_visible():
            self.panel.reload()
        self._grab_hotkey()
        log.info("配置已重新加载")

    # ------------------------------------------------------------ 退出
    def _schedule_quit(self) -> None:
        self.shutdown()

    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        log.info("正在退出…")
        try:
            if self._config_source:
                GLib.source_remove(self._config_source)
                self._config_source = 0
            if self._x11_source:
                GLib.source_remove(self._x11_source)
                self._x11_source = 0
            if self._gc_source:
                GLib.source_remove(self._gc_source)
                self._gc_source = 0
            self._cancel_pending()
            for dialog in (self._settings_dialog, self._hotkey_dialog, self._about_dialog):
                if dialog:
                    dialog.destroy()
            self.monitor.stop()
            self.panel.destroy()
            if self.tray is not None:
                self.tray.destroy()
                self.tray = None
            self.ipc_server.stop()
            if self.x11 is not None:
                self.x11.close()
            self.store.close()
        finally:
            self.loop.quit()


def run_daemon(detached: bool = False, verbose: bool = False) -> int:
    """守护进程入口（`clipv daemon`）。

    后台化（--detached）由 cli.cmd_daemon 以“重新 exec 一个全新解释器
    进程”完成（fork 之后继续初始化 GTK 在部分环境会死锁），
    进入本函数时进程已是独立后台进程。
    """
    try:  # M_ARENA_MAX：限制 glibc 线程 arena 数量，抑制图片解码碎片滞留
        import ctypes
        ctypes.CDLL("libc.so.6").mallopt(-8, 2)
    except Exception:
        pass
    setup_logging(log_file=cfg_mod.log_path(), verbose=verbose,
                  to_stderr=not detached)
    ok, _argv = Gtk.init_check()
    if not ok:
        print("错误：无法初始化 GTK（无图形会话？）。"
              "请运行 `clipv doctor` 查看诊断。", file=sys.stderr)
        return 1
    daemon = Daemon(detached=detached)
    if not daemon.start():
        return 1
    try:
        daemon.loop.run()
    except KeyboardInterrupt:
        pass
    return 0
