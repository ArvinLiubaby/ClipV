"""备份和恢复到新库。密码只在本地使用，不经命令行、配置或 IPC。"""
from __future__ import annotations

import os
import threading

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib

from . import backup
from .appearance import styled, dialog_area


def _choose(parent, title, action, name=None):
    chooser = Gtk.FileChooserNative.new(title, parent, action, "选择", "取消")
    chooser.set_local_only(True)
    if name:
        chooser.set_current_name(name)
    try:
        if chooser.run() == Gtk.ResponseType.ACCEPT:
            return chooser.get_filename()
    finally:
        chooser.destroy()
    return None


def _password(label):
    entry = Gtk.Entry()
    entry.set_placeholder_text(label)
    entry.get_accessible().set_name(label)
    entry.set_visibility(False)
    entry.set_input_purpose(Gtk.InputPurpose.PASSWORD)
    entry.set_activates_default(True)
    return entry


def show_backup(parent, store, restore=False):
    if getattr(parent, "_backup_busy", False):
        return
    source = store.path
    if restore:
        source = _choose(parent, "打开 ClipV 备份", Gtk.FileChooserAction.OPEN)
        if not source:
            return
    target = _choose(parent, "选择新的数据库文件" if restore else "保存加密备份",
                     Gtk.FileChooserAction.SAVE, "restored.db" if restore else "ClipV.clipvbak")
    if not target:
        return
    title = "恢复到新库" if restore else "加密备份"
    dialog = Gtk.Dialog(title=title, transient_for=parent, destroy_with_parent=True)
    mode = "dark" if parent.get_style_context().has_class("cv-root-dark") else "light"
    area = dialog_area(dialog, mode)
    area.add(styled(Gtk.Label(label=title, xalign=0), "heading"))
    description = ("先校验备份，再写入新的数据库。不会覆盖当前历史或自动切换数据库。"
                   if restore else "包含历史、固定片段和图片，不含系统设置。请妥善保管口令，遗失后无法恢复。")
    note = styled(Gtk.Label(label=description, xalign=0), "caption")
    note.set_line_wrap(True)
    note.set_max_width_chars(32)
    area.add(note)
    password = _password("备份口令（至少 8 个字符）")
    again = _password("再次输入口令")
    area.add(password)
    if not restore:
        area.add(again)
    msg = styled(Gtk.Label(xalign=0), "status")
    msg.set_max_width_chars(32)
    msg.set_line_wrap(True)
    area.add(msg)
    cancel = dialog.add_button("取消", Gtk.ResponseType.CANCEL)
    ok = styled(dialog.add_button(title, Gtk.ResponseType.OK), "primary")
    dialog.set_default_response(Gtk.ResponseType.OK)
    busy = False
    destroyed = False

    def done(result, error):
        nonlocal busy
        if destroyed:
            return False
        busy = False
        cancel.set_sensitive(True)
        if error:
            msg.get_style_context().add_class("cv-error")
            msg.set_text(error)
            ok.set_sensitive(True)
            password.set_sensitive(True)
            again.set_sensitive(True)
            password.grab_focus()
        else:
            password.hide()
            again.hide()
            ok.hide()
            cancel.set_label("完成")
            msg.set_text((f"已恢复 {result} 条。当前库未切换。请先退出 ClipV，再将 storage.path 设为新库绝对路径后启动。"
                          if restore else f"加密备份完成，共 {result} 条。") + "\n" + target)
            from gi.repository import Pango
            msg.set_line_wrap_mode(Pango.WrapMode.CHAR)
            msg.set_selectable(True)
        return False

    def respond(_dialog, response):
        nonlocal busy
        if busy:
            return
        if not ok.get_visible() or response != Gtk.ResponseType.OK:
            dialog.destroy()
            return
        secret = password.get_text()
        if os.path.lexists(target) or (restore and any(os.path.lexists(target + x) for x in ("-wal", "-shm"))):
            msg.set_text("目标已存在。请取消后选择一个新文件。")
            return
        if len(secret) < 8 or (not restore and secret != again.get_text()):
            msg.set_text("口令至少 8 个字符，且两次输入必须一致。")
            return
        busy = True
        for entry in (password, again):
            entry.set_text("")
            entry.set_sensitive(False)
        cancel.set_sensitive(False)
        ok.set_sensitive(False)
        msg.get_style_context().remove_class("cv-error")
        msg.set_text("正在校验并恢复…" if restore else "正在加密，请稍候…")

        def run():
            try:
                operation = backup.restore_backup if restore else backup.create_backup
                count = operation(source, target, secret)
            except backup.BackupError as exc:
                GLib.idle_add(done, 0, str(exc))
            except Exception:
                GLib.idle_add(done, 0, "操作失败，请检查可用空间、目录权限及依赖。")
            else:
                GLib.idle_add(done, count, "")
        threading.Thread(target=run, name="clipv-local-backup", daemon=False).start()

    def cleanup(*_):
        nonlocal destroyed
        destroyed = True
        parent._backup_busy = False
    parent._backup_busy = True
    dialog.connect("response", respond)
    dialog.connect("delete-event", lambda *_: busy)
    dialog.connect("destroy", cleanup)
    dialog.show_all()
    dialog.present()
    password.grab_focus()
    return dialog
