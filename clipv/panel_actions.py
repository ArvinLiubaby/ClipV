"""面板的辅助操作：临时编辑、常用片段、多选、删除恢复与筛选菜单。"""
from __future__ import annotations

import sqlite3
import time

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

from .appearance import styled
from .privacy import is_paused
from .store import Entry

UNDO_SECONDS = 10
MAX_BATCH = 100
MAX_COMBINED_BYTES = 10 * 1024 * 1024


class PanelActions:
    def _menu_for(self, button, entries):
        self._disarm()
        if self._menu:
            self._menu.popdown()
        menu = self._menu = Gtk.Menu()
        for label, action in entries:
            if not label:
                menu.append(Gtk.SeparatorMenuItem())
                continue
            item = Gtk.MenuItem(label=label)
            if action is not None:
                item.connect("activate", lambda _, fn=action: fn())
            else:
                item.set_sensitive(False)
            menu.append(item)
        menu.connect("hide", lambda *_: setattr(self, "_menu", None))
        menu.show_all()
        from gi.repository import Gdk
        menu.popup_at_widget(button, Gdk.Gravity.SOUTH_EAST, Gdk.Gravity.NORTH_EAST, None)

    def _pause_menu(self, button):
        if is_paused(self.config):
            self._on_pause(0)
            return
        choices = [(f"暂停 {v} 分钟", lambda v=v: self._on_pause(v)) for v in (5, 15, 60)]
        choices.append(("暂停至手动恢复", lambda: self._on_pause(-1)))
        self._menu_for(button, choices)

    def _more_menu(self, button):
        current = self._current_entry_id()
        allowed = current is not None and not self._search_pending
        options = [("查看与编辑    F2", self._detail if allowed else None),
                   ("常用片段    Ctrl+S", self._snippet if allowed else None),
                   ("批量选择    Ctrl+B", self._toggle_batch if allowed else None),
                   ("撤销删除    Ctrl+Z", self._undo_delete if self.undo_pending else None),
                   (None, None)]
        for days, name in ((0, "不限时间"), (1, "近 24 小时"), (7, "近 7 天"), (30, "近 30 天")):
            options.append((name + ("  · 当前" if self._days == days else ""),
                            lambda d=days: self._set_days(d)))
        can_clear = (self._filter == "all" and not self._days and not self._batch
                     and not self.search.get_text().strip() and self._has_unpinned)
        options.extend([(None, None), ("清空全部非固定记录…", self._open_clear if can_clear else None)])
        if self._narrow:
            options.insert(0, ("切换外观", self._cycle_theme))
        self._menu_for(button, options)

    def _set_days(self, days):
        self._days = days
        self._reset_batch()
        self._cancel_search()
        self._disarm()
        self._rendered = None
        self._update_placeholder()
        self._rebuild_filtered()
        self.search.grab_focus()

    def _open_clear(self):
        # “更多”菜单始终是全局操作，两次进入菜单不能替代明确的确认。
        self._disarm()
        self._request_clear("button")
        self.search.grab_focus()

    def _show_child(self, dialog):
        self._disarm()
        self._preview.hide()
        self._child = dialog
        dialog.set_destroy_with_parent(True)
        dialog.connect("destroy", self._child_closed)
        dialog.show_all()
        dialog.present()

    def _child_closed(self, *_):
        self._child = None
        GLib.idle_add(self._return_focus)

    def _return_focus(self):
        if not self._destroyed and self.is_visible() and not self._child:
            self.present()
            self.search.grab_focus()
        return False

    def _selected_full(self, entry_id=None):
        self._flush_search()
        if self._search_pending or self._child:
            return None
        entry_id = self._current_entry_id() if entry_id is None else entry_id
        if entry_id is None or entry_id not in self._rows:
            return None
        entry = self.store.get(entry_id)
        if entry is None:
            self.reload()
            self._show_toast("记录已不存在", error=True)
        return entry

    def _detail(self, entry_id=None):
        from .detail_dialog import DetailDialog
        entry = self._selected_full(entry_id)
        if entry is None:
            return

        def use(text, paste):
            if text is None or text == entry.content:
                self._activate_id(entry.id, paste)
            elif text.strip() and "\x00" not in text:
                self._use_temporary(text, paste)
            else:
                self._show_toast("不能复制空白或二进制内容", error=True)
        self._show_child(DetailDialog(self, entry, self.theme, use, query=self._query))

    def _snippet(self, entry_id=None):
        from .detail_dialog import SnippetDialog
        entry = self._selected_full(entry_id)
        if entry is None:
            return

        def save(title, note, group, rank):
            try:
                saved = self.store.set_snippet(entry.id, title, note, group, rank)
            except (ValueError, sqlite3.Error):
                self._show_toast("无法保存片段，请检查内容长度或数据库", error=True)
                return
            self.reload()
            if saved:
                self._show_toast("已保存为常用片段" if title else "已取消片段，仍保留固定")
            else:
                self._show_toast("记录已不存在", error=True)
        self._show_child(SnippetDialog(self, entry, self.theme, save))

    def _use_temporary(self, text, paste):
        if "\x00" in text:
            self._show_toast("不能合并含空字符的记录，请用 F2 单独查看", error=True)
            return
        if len(text.encode()) > MAX_COMBINED_BYTES:
            self._show_toast("本次内容超过 10 MiB，请缩小范围", error=True)
            return
        temp = Entry(0, "text", text, False, time.time(), None, None)
        self.hide_panel()
        if self._on_activate:
            self._on_activate(temp, paste)

    def _build_batch_bar(self):
        box = Gtk.Box(spacing=4)
        self._batch_label = styled(Gtk.Label(label="已选 0", xalign=0), "batch")
        box.pack_start(self._batch_label, True, True, 0)
        for title, fn, style in (("合并复制", self._merge_marked, "choice"),
                                 ("删除", self._delete_marked, "danger"),
                                 ("退出", self._toggle_batch, "action")):
            btn = styled(styled(Gtk.Button(label=title), style), "mini")
            btn.set_can_focus(False)
            btn.connect("clicked", lambda _, f=fn: f())
            box.add(btn)
        return box

    def _reset_batch(self):
        self._batch = False
        self._marked.clear()
        self._refresh_batch()

    def _toggle_batch(self):
        self._flush_search()
        if self._search_pending:
            return
        self._reset_footer()
        self._batch = not self._batch
        self._marked.clear()
        self._refresh_batch()
        self.search.grab_focus()

    def _refresh_batch(self):
        self._batch_label.set_text(f"已选 {len(self._marked)}")
        self.footer_tools.set_visible(not self._batch)
        if not self._footer_source and not self._clear_trigger:
            self.footer_stack.set_visible_child_name("batch" if self._batch else "hint")
        ctx = self.batch_button.get_style_context()
        (ctx.add_class if self._batch else ctx.remove_class)("cv-batch-active")
        for entry_id, row in self._rows.items():
            self._mark_row(entry_id, row)

    def _mark_row(self, entry_id, row):
        number = self._marked.get(entry_id)
        row.clipv_actions.set_visible(not self._batch)
        row.clipv_check.set_visible(self._batch)
        row.clipv_check.set_text(str(number) if number else "—")
        ctx = row.get_style_context()
        (ctx.add_class if number else ctx.remove_class)("cv-marked")

    def _toggle_mark(self, entry_id):
        if entry_id is None or entry_id not in self._rows or self._search_pending:
            return
        if entry_id in self._marked:
            self._marked.pop(entry_id)
            self._marked = {eid: i for i, eid in enumerate(self._marked, 1)}
        elif len(self._marked) < MAX_BATCH:
            self._marked[entry_id] = len(self._marked) + 1
        else:
            self._show_toast(f"每批最多 {MAX_BATCH} 条", error=True)
            return
        self._reset_footer()
        self._refresh_batch()

    def _merge_marked(self):
        if not self._marked:
            self._show_toast("先点选需要合并的文本", error=True)
            return
        parts = []
        size = 0
        for eid in self._marked:
            entry = self.store.get(eid)
            if entry is None or entry.kind != "text":
                self._show_toast("仅支持合并有效文本，请移除图片或失效项", error=True)
                return
            size += len(entry.content.encode()) + int(bool(parts))
            if size > MAX_COMBINED_BYTES:
                self._show_toast("合并内容超过 10 MiB", error=True)
                return
            parts.append(entry.content)
        self._use_temporary("\n".join(parts), False)

    def _delete_marked(self):
        if not self._marked:
            self._show_toast("请先选择记录", error=True)
            return
        chosen = tuple(self._marked)
        pins = sum(e.pinned for e in self._filtered if e.id in self._marked)
        ask = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.WARNING,
                                text=f"删除所选 {len(chosen)} 条记录？")
        ask.format_secondary_text(f"其中包括 {pins} 条固定记录。可在 {UNDO_SECONDS} 秒内撤销。")
        ask.add_button("取消", Gtk.ResponseType.CANCEL)
        styled(ask.add_button("删除所选", Gtk.ResponseType.OK), "danger")
        ask.set_default_response(Gtk.ResponseType.CANCEL)
        ask.connect("response", lambda dlg, r: self._batch_confirmed(dlg, r, chosen))
        self._show_child(ask)

    def _batch_confirmed(self, dialog, response, ids):
        dialog.destroy()
        if response == Gtk.ResponseType.OK and tuple(self._marked) == ids:
            self._delete_ids(ids)

    @property
    def undo_pending(self):
        return bool(self._undo)

    def forget_undo(self):
        if self._undo_timer:
            GLib.source_remove(self._undo_timer)
        self._undo_timer = 0
        self._undo = []
        return False

    def _delete_ids(self, ids):
        if self._search_pending or not ids:
            return
        # 撤销副本仅在内存中保存；大批量先查字节数，不把整个历史读到内存。
        keys = tuple(dict.fromkeys(ids))
        size = self.store.conn.execute(
            "SELECT sum(length(CAST(content AS BLOB))) FROM entries WHERE id IN ("
            + ",".join("?" for _ in keys) + ")", keys).fetchone()[0] or 0
        if size > 32 * 1024 * 1024:
            self._show_toast("本批超过 32 MiB，请减少数量后再删除", error=True)
            return
        index = self._selected
        removed = self.store.delete_many(keys)
        if not removed:
            self.reload()
            return
        self.forget_undo()
        self._undo = removed
        self._undo_timer = GLib.timeout_add(UNDO_SECONDS * 1000, self.forget_undo)
        self._reset_batch()
        self.reload()
        if self._filtered and not self._search_pending:
            self._select(index)
        self._show_toast(f"已删除 {len(removed)} 条  ·  Ctrl+Z 撤销", duration=UNDO_SECONDS * 1000)

    def _undo_delete(self):
        if not self._undo:
            self._show_toast("没有可撤销的删除")
            return
        count = self.store.restore_entries(self._undo)
        skipped = len(self._undo) - count
        self.forget_undo()
        self.reload(preserve_selection=False)
        self._show_toast(f"已恢复 {count} 条" + (f"，跳过 {skipped} 条重复内容" if skipped else ""))
