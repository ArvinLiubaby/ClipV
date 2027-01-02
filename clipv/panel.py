"""ClipV 历史面板。搜索和选择基于完整结果，GTK 控件只覆盖视口附近的行。"""
from __future__ import annotations

import logging
import queue
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import List, Optional

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from . import config as cfg_mod
from .appearance import (apply_theme, brand, icon_button, palette_for, resolve_theme,
                         styled, symbol)
from .images import load_pixbuf, png_size
from .preview import ImagePreview, _hex_rgb, _rounded_rect
from .store import Entry, PREVIEW_CHARS, Store
from .content import LABELS, classify, matches, query_terms
from .privacy import is_paused, pause_label
from .panel_actions import PanelActions
from .util import preview_line, relative_time

log = logging.getLogger("clipv.panel")
PANEL_WIDTH, PANEL_HEIGHT = 680, 760
MARGIN, RADIUS = 12, 18
ITEM_HEIGHT, GROUP_HEIGHT = 64, 30
WINDOW_ROWS = 32
THUMB_SIZE, THUMB_CACHE_LIMIT = 88, 32
SEARCH_DEBOUNCE_MS = 90
_FOCUS_LOSS_CHECK_MS = 120
_FILTERS = (("all", "全部"), ("text", "文本"), ("link", "链接"),
            ("image", "图片"), ("pinned", "已固定"), ("snippets", "片段"))
_THEMES = {"auto": ("display-brightness", "跟随系统"),
           "dark": ("weather-clear-night", "深色"),
           "light": ("weather-clear", "浅色")}
_ICONS = {"sql": "utilities-terminal", "json": "text-x-script", "path": "folder",
          "color": "applications-graphics", "link": "insert-link", "text": "text-x-generic"}

try:
    import ctypes
    _LIBC = ctypes.CDLL("libc.so.6")
except OSError:
    _LIBC = None


def _is_wayland_backend() -> bool:
    display = Gdk.Display.get_default()
    return display is not None and "wayland" in type(display).__name__.lower()


def _category(entry: Entry) -> str:
    if entry.kind == "image":
        return "image"
    return entry.category or classify(entry.content)


def _matches(text: str, needle: str):
    """生成原字符串中的匹配区间。casefold 可能改变字符数，如 Straße → strasse。"""
    if not needle:
        return
    folded = text.casefold()
    start = folded.find(needle)
    if start < 0:
        return
    positions = None
    if len(text) != len(folded):
        # 索引映射仅用于很短的展示文本。读取长正文的首个命中时不分配等长列表。
        if len(text) > PREVIEW_CHARS:
            offset = 0
            for index, char in enumerate(text):
                offset += len(char.casefold())
                if offset > start:
                    yield index, index + len(needle)
                    return
        positions = [i for i, char in enumerate(text) for _ in char.casefold()]
    last = 0
    while start >= 0:
        end = start + len(needle)
        a, b = (start, end) if positions is None else (positions[start], positions[end - 1] + 1)
        if a >= last:
            yield a, b
            last = b
        start = folded.find(needle, end)


@dataclass
class RowData:
    entry: Entry
    preview: str
    category: str
    query: Optional[str]


class ClipvPanel(PanelActions, Gtk.Window):
    """无边框面板。on_activate 接收完整条目和是否自动粘贴的意图。"""

    def __init__(self, store: Store, config: cfg_mod.Config, on_activate=None,
                 on_settings=None, on_pause=None):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self._on_pause = on_pause
        self._child = None
        self._batch = False
        self._marked = {}
        self._undo = []
        self._undo_timer = 0
        self._days = 0
        self._collapsed = config.get("ui.collapse_pinned")
        self._dense = config.get("ui.density") == "compact"
        self._narrow = False
        self._search_serial = 0
        self._search_busy = False
        self._search_next = None
        self._search_pending = False
        self._search_intent = None
        self._clear_revision = None
        self._delete_down = False
        self._preedit = False
        self.store, self.config = store, config
        self._on_activate, self._on_settings = on_activate, on_settings
        self._wayland = _is_wayland_backend()
        self._destroyed = False
        self._menu = None
        self._footer_source = self._search_debounce = self._focus_source = 0
        self._clear_confirm_until = self._shown_at = 0.0
        self._clear_trigger = None
        self._revision = None
        self._all_short = True
        self._has_unpinned = False
        self._entries: List[Entry] = []
        self._filtered: List[Entry] = []
        self._query = ""
        self._filter = "all"
        self._rendered = None
        self._window_start = self._selected = self._group_height = 0
        self._row_height = ITEM_HEIGHT
        self._rendering = False
        self._rows = {}
        self._preview = ImagePreview()
        self._preview.set_enabled(not self._wayland)
        self._thumb_cache = OrderedDict()
        self._thumb_pending = set()
        self._thumb_queue = queue.Queue()
        self._thumb_worker = None
        self._wanted = frozenset()
        self.set_title("ClipV")
        styled(self, "panel")
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.set_default_size(PANEL_WIDTH, PANEL_HEIGHT)
        self.set_app_paintable(True)
        screen = self.get_screen()
        visual = screen.get_rgba_visual() if screen else None
        if visual is not None:
            self.set_visual(visual)
        self.connect("draw", self._on_draw)
        self.connect("focus-out-event", self._on_focus_out)
        self.connect("key-press-event", self._on_key_press)
        self.connect("key-release-event", self._on_key_release)
        self.connect("delete-event", self._on_delete_event)
        self.connect("destroy", self._dispose)
        self._build_ui()
        self.refresh_theme()
        settings = Gtk.Settings.get_default()
        self._theme_watches = [settings.connect("notify::" + key, self._system_theme_changed)
                               for key in ("gtk-theme-name", "gtk-application-prefer-dark-theme")]

    # ------------------------------------------------------------ 布局
    def _build_ui(self) -> None:
        self.card = card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=9)
        card.set_margin_top(MARGIN + 11)
        card.set_margin_bottom(MARGIN + 9)
        card.set_margin_start(MARGIN + 16)
        card.set_margin_end(MARGIN + 16)
        self.add(card)
        header = Gtk.Box(spacing=6)
        header.add(brand(32))
        header.add(styled(Gtk.Label(label="ClipV"), "brand"))
        self.caption = styled(Gtk.Label(label="剪贴板历史"), "caption")
        header.add(self.caption)
        header.pack_end(icon_button("window-close", "关闭面板  Esc", self.hide_panel,
                                    "danger"), False, False, 0)
        if self._on_settings:
            header.pack_end(icon_button("preferences-system", "设置与数据管理  Ctrl+,", self._settings),
                            False, False, 0)
        self.theme_button = icon_button("display-brightness", "切换主题", self._cycle_theme)
        header.pack_end(self.theme_button, False, False, 0)
        self.pause_button = icon_button("media-playback-pause", "暂停记录", self._pause_menu, "pause")
        if self._on_pause:
            header.pack_end(self.pause_button, False, False, 0)
        self.batch_button = icon_button("view-list", "批量选择  Ctrl+B", lambda *_: self._toggle_batch())
        header.pack_end(self.batch_button, False, False, 0)
        card.pack_start(header, False, False, 0)

        self.search = styled(Gtk.SearchEntry(), "search")
        # GTK3 聚焦后会隐藏原生 placeholder；面板一打开就聚焦，另设不拦截输入的提示。
        search_area = Gtk.Overlay()
        search_area.add(self.search)
        self.placeholder = styled(Gtk.Label(label="搜索剪贴板历史…"), "placeholder")
        self.placeholder.set_halign(Gtk.Align.START)
        self.placeholder.set_margin_start(42)
        search_area.add_overlay(self.placeholder)
        search_area.set_overlay_pass_through(self.placeholder, True)
        self.search.connect("preedit-changed", self._on_preedit)
        self.search.set_tooltip_text("多个词用空格分隔，如 app:firefox type:link 文档；F2 查看全文")
        self.search.get_accessible().set_name("搜索剪贴板历史")
        self._search_changed_handler = self.search.connect("changed", self._on_search_changed)
        self.search.connect("key-press-event", self._on_key_press)
        card.pack_start(search_area, False, False, 0)
        filters = Gtk.Box(spacing=4)
        self._tabs = {}
        self._tab_handlers = {}
        for i, (key, title) in enumerate(_FILTERS, 1):
            tab = styled(Gtk.ToggleButton(label=title), "filter")
            tab.set_can_focus(False)
            tab.set_tooltip_text(f"{title}  Alt+{i}")
            tab.set_active(key == self._filter)
            self._tab_handlers[key] = tab.connect("clicked", self._on_filter, key)
            self._tabs[key] = tab
            filters.add(tab)
        self.count_label = styled(Gtk.Label(), "count")
        self.count_label.set_valign(Gtk.Align.CENTER)
        self.count_label.set_margin_end(3)
        filters.pack_end(self.count_label, False, False, 0)
        card.pack_start(filters, False, False, 0)

        self.stack = Gtk.Stack()
        self.stack.set_homogeneous(False)
        card.pack_start(self.stack, True, True, 0)
        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroll.set_overlay_scrolling(True)
        self._adjustment = self.scroll.get_vadjustment()
        self._adjustment.connect("value-changed", self._on_list_scroll)
        # 上下占位保留整份结果的滚动尺寸。长列表只创建可见区域及前后缓冲行。
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._above, self._below = Gtk.Box(), Gtk.Box()
        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.listbox.set_activate_on_single_click(True)
        self.listbox.connect("row-activated", self._on_row_activated)
        self.listbox.connect("row-selected", self._on_row_selected)
        self.listbox.connect("button-press-event", self._on_list_button)
        for child in (self._above, self.listbox, self._below):
            column.pack_start(child, False, False, 0)
        self.scroll.add(column)
        self.stack.add_named(self.scroll, "list")
        self._header = self._build_group_header()
        empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        empty.set_halign(Gtk.Align.CENTER)
        empty.set_valign(Gtk.Align.CENTER)
        self.empty_icon = styled(symbol("edit-paste", 28), "empty-icon")
        self.empty_icon.set_size_request(62, 62)
        self.empty_icon.set_halign(Gtk.Align.CENTER)
        self.empty_icon.set_margin_bottom(9)
        self.empty_label = styled(Gtk.Label(), "heading")
        self.empty_detail = styled(Gtk.Label(), "caption")
        self.empty_detail.set_line_wrap(True)
        self.empty_detail.set_max_width_chars(28)
        self.empty_detail.set_justify(Gtk.Justification.CENTER)
        self.reset_button = styled(Gtk.Button(label="查看全部"), "reset")
        self.reset_button.set_margin_top(8)
        self.reset_button.set_halign(Gtk.Align.CENTER)
        self.reset_button.connect("clicked", self._reset_filters)
        for child in (self.empty_icon, self.empty_label, self.empty_detail, self.reset_button):
            empty.add(child)
        self.stack.add_named(empty, "empty")
        card.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)
        card.pack_start(self._build_footer(), False, False, 0)
        card.show_all()

    def _build_footer(self):
        footer = Gtk.Box(spacing=6)
        self.hint_box = Gtk.Box(spacing=14)
        self._hints = []
        for keys, action in (("↑↓", "选择"), ("Enter", "粘贴"), ("Ctrl+Enter", "仅复制"),
                             ("Ctrl+P", "固定"), ("Esc", "关闭")):
            item = Gtk.Box(spacing=5)
            item.set_valign(Gtk.Align.CENTER)
            item.add(styled(Gtk.Label(label=keys), "key"))
            label = styled(Gtk.Label(label=action), "hint")
            item.add(label)
            if keys == "Enter":
                self._enter_hint = label
            self.hint_box.add(item)
            self._hints.append(item)
        self.hint_label = styled(Gtk.Label(xalign=0), "status")
        self.hint_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.footer_stack = Gtk.Stack(homogeneous=False)
        self.footer_stack.add_named(self.hint_box, "hint")
        self.footer_stack.add_named(self.hint_label, "toast")
        self.footer_stack.add_named(self._build_batch_bar(), "batch")
        confirm = Gtk.Box(spacing=4)
        self.confirm_label = styled(Gtk.Label(xalign=0, wrap=True), "status")
        self.confirm_label.get_style_context().add_class("cv-error")
        self.confirm_label.set_max_width_chars(22)
        confirm.pack_start(self.confirm_label, True, True, 0)
        cancel = styled(Gtk.Button(label="取消"), "mini")
        cancel.connect("clicked", lambda *_: self._disarm())
        self.clear_button = styled(styled(Gtk.Button(label="确认清空"), "danger"), "mini")
        self.clear_button.connect("clicked", lambda *_: self._request_clear("button"))
        confirm.add(cancel)
        confirm.add(self.clear_button)
        self.footer_stack.add_named(confirm, "confirm")
        footer.pack_start(self.footer_stack, True, True, 0)
        self.footer_tools = Gtk.Box(spacing=4)
        self.view_button = icon_button("view-fullscreen", "查看与编辑  F2", lambda *_: self._detail())
        self.more_button = icon_button("view-more", "时间、片段、批量与清空", self._more_menu)
        self.footer_tools.add(self.view_button)
        self.footer_tools.add(self.more_button)
        footer.pack_end(self.footer_tools, False, False, 0)
        return footer

    def _build_group_header(self):
        row = Gtk.ListBoxRow()
        row.set_selectable(False)
        row.set_activatable(False)
        row.set_can_focus(False)
        row.set_size_request(-1, GROUP_HEIGHT)
        box = Gtk.Box(spacing=8)
        box.set_margin_start(10)
        box.set_margin_end(10)
        box.add(styled(symbol("starred", 13), "group-icon"))
        self.fold_button = styled(Gtk.Button(label="已固定"), "fold")
        self.fold_button.set_can_focus(False)
        self.fold_button.connect("clicked", self._toggle_fold)
        box.add(self.fold_button)
        self._pinned_count = styled(Gtk.Label(), "section-count")
        box.add(self._pinned_count)
        line = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        line.set_valign(Gtk.Align.CENTER)
        box.pack_start(line, True, True, 0)
        row.add(box)
        row.show_all()
        return row

    def _system_theme_changed(self, *_args):
        if self.config.get("ui.theme") == "auto":
            self.refresh_theme()

    def _cycle_theme(self, *_args):
        modes = list(_THEMES)
        mode = modes[(modes.index(self.config.get("ui.theme")) + 1) % len(modes)]
        try:
            self.config.reload_if_changed()
            if self.config.load_error:
                raise cfg_mod.ConfigError(self.config.load_error)
            self.config.set("ui.theme", mode)
        except (OSError, cfg_mod.ConfigError):
            self._show_toast("无法保存主题，请检查配置文件", error=True)
            return
        self.refresh_theme()
        self._show_toast("外观：" + _THEMES[mode][1])
        self.search.grab_focus()

    def refresh_theme(self):
        dense = self.config.get("ui.density") == "compact"
        ctx = self.get_style_context()
        (ctx.add_class if dense else ctx.remove_class)("cv-dense")
        self.card.set_spacing(6 if dense else 9)
        self._row_height = 52 if dense else ITEM_HEIGHT
        if self._dense != dense:
            self._dense = dense
            self._drop_rows()
        paused = is_paused(self.config)
        self.caption.set_text(pause_label(self.config) if paused else "剪贴板历史")
        ctx = self.caption.get_style_context()
        (ctx.add_class if paused else ctx.remove_class)("cv-paused")
        if self._on_pause:
            self.pause_button.set_image(symbol("media-playback-start" if paused else "media-playback-pause"))
            self.pause_button.set_tooltip_text("恢复记录" if paused else "暂停记录…")
            ctx = self.pause_button.get_style_context()
            (ctx.add_class if paused else ctx.remove_class)("cv-paused")
        self._collapsed = self.config.get("ui.collapse_pinned")
        mode = self.config.get("ui.theme")
        current = resolve_theme(mode)
        if current != getattr(self, "theme", None):
            self.theme = current
            self.palette_ = palette_for(current)
            self._preview.set_colors(self.palette_.card_bg, self.palette_.border)
            apply_theme(self, current)
            for row in self._rows.values():
                row.clipv_data.query = None
            self._rendered = None
            if self.get_visible():
                self._render(self._window_start)
        icon, title = _THEMES[mode]
        self.theme_button.set_image(symbol(icon))
        self.theme_button.set_tooltip_text(f"当前：{title}，点击切换外观")
        self._enter_hint.set_text("粘贴" if self.config.get("paste.auto_paste") else "复制")

    def _on_draw(self, widget, cr):
        w, h = widget.get_allocated_width(), widget.get_allocated_height()
        if min(w, h) <= 2 * MARGIN:
            return False
        cr.save()
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        cr.translate(MARGIN, MARGIN)
        w, h = w - 2 * MARGIN, h - 2 * MARGIN
        for d in range(1, MARGIN, 2):
            cr.set_source_rgba(0, 0, 0, 0.105 * (1 - d / MARGIN) ** 2)
            _rounded_rect(cr, -d, 2 - d, w + d * 2, h + d * 2, RADIUS + d)
            cr.fill()
        grad = cairo.LinearGradient(0, 0, w * 0.17, 210)
        grad.add_color_stop_rgb(0, *_hex_rgb(self.palette_.card_top))
        grad.add_color_stop_rgb(1, *_hex_rgb(self.palette_.card_bg))
        cr.set_source(grad)
        _rounded_rect(cr, 0, 0, w, h, RADIUS)
        cr.fill_preserve()
        cr.set_line_width(1)
        cr.set_source_rgb(*_hex_rgb(self.palette_.border))
        cr.stroke()
        cr.restore()
        return False

    # ------------------------------------------------------------ 筛选和预览
    def _set_filter(self, key):
        self._filter = key
        for kind, button in self._tabs.items():
            with button.handler_block(self._tab_handlers[kind]):
                button.set_active(key == kind)

    def _on_filter(self, _button, key):
        self._reset_batch()
        self._set_filter(key)
        self._cancel_search()
        self._disarm()
        self._rebuild_filtered()
        self.search.grab_focus()

    def _toggle_fold(self, *_):
        if self._filter != "all" or self._query:
            self._on_filter(None, "pinned")
            return
        self._collapsed = not self._collapsed
        try:
            self.config.reload_if_changed()
            self.config.set("ui.collapse_pinned", self._collapsed)
        except (cfg_mod.ConfigError, OSError):
            self._show_toast("折叠状态仅本次生效", error=True)
        self._reset_batch()
        self._cancel_search()
        self._disarm()
        self._rebuild_filtered()
        self.search.grab_focus()

    def _on_preedit(self, entry, preedit):
        self._preedit = bool(preedit)
        self.placeholder.set_visible(not preedit and not entry.get_text())

    def _reset_filters(self, *_args):
        self._days = 0
        self._update_placeholder()
        self._reset_batch()
        self._cancel_search()
        with self.search.handler_block(self._search_changed_handler):
            self.search.set_text("")
        self.placeholder.show()
        self._set_filter("all")
        self._disarm()
        self.reload(preserve_selection=False)
        self.search.grab_focus()

    def _on_search_changed(self, _entry):
        self.placeholder.set_visible(not self.search.get_text() and not self._preedit)
        self._reset_batch()
        self._disarm()
        self._cancel_search()
        self._search_debounce = GLib.timeout_add(SEARCH_DEBOUNCE_MS, self._search_tick)

    def _search_tick(self):
        self._search_debounce = 0
        self._rebuild_filtered()
        return False

    def _cancel_search(self):
        self._search_serial += 1
        if self._search_pending:
            self._rendered = None
        self._search_pending = False
        self._search_intent = None
        self._search_next = None
        if not self._destroyed:
            self.listbox.set_sensitive(True)
        if self._search_debounce:
            GLib.source_remove(self._search_debounce)
            self._search_debounce = 0

    def _flush_search(self):
        if self._search_debounce:
            self._cancel_search()
            self._rebuild_filtered()

    def reload(self, preserve_selection: bool = True):
        self._cancel_search()
        revision = self.store.revision()
        if revision != self._revision:
            self._disarm()
            self._entries = self.store.list_previews()
            if self._batch:
                self._reset_batch()
            self._revision = revision
            self._rendered = None
            self._all_short = all(e.kind == "image" or len(e.content) < PREVIEW_CHARS
                                  for e in self._entries)
            self._has_unpinned = any(not e.pinned for e in self._entries)
        self._rebuild_filtered(self._current_entry_id() if preserve_selection else None)

    def _rebuild_filtered(self, preserve_id: Optional[int] = None):
        self._preview.hide()
        self._query = self.search.get_text().strip().casefold()
        signature = (self._revision, self._query, self._filter, self._days, self._collapsed)
        if signature == self._rendered and not self._days:
            self._place_selection(preserve_id)
            return
        since = time.time() - self._days * 86400 if self._days else 0
        if self._query and (not self._all_short or len(self._entries) > 1500):
            if self.store.path != ":memory:" and len(self._entries) >= 16:
                self._search_pending = True
                self.listbox.set_sensitive(False)
                self.count_label.set_text("查找中…")
                job = (self._search_serial, signature, since, preserve_id)
                if self._search_busy:
                    self._search_next = job
                else:
                    self._run_search(job)
                return
            items = self.store.search_previews(self._query, self._filter, since)
        else:
            items = self._entries
            if self._query:
                items = [e for e in items if matches(e, self._query)]
            if since:
                items = [e for e in items if e.captured_at >= since]
            if self._filter == "pinned":
                items = [e for e in items if e.pinned]
            elif self._filter == "snippets":
                items = sorted((e for e in items if e.title),
                               key=lambda e: (e.group_name, e.rank, -e.captured_at, -e.id))
            elif self._filter == "text":
                items = [e for e in items if _category(e) not in ("link", "image")]
            elif self._filter != "all":
                items = [e for e in items if _category(e) == self._filter]
        self._apply_results(items, signature, preserve_id)

    def _run_search(self, job):
        from .store import search_file
        serial, signature, since, _ = job
        self._search_busy = True
        path = self.store.real_path

        def worker():
            def cancelled():
                return self._destroyed or self._search_serial != serial
            try:
                result = search_file(path, signature[1], signature[2], since, cancelled)
            except (sqlite3.Error, ValueError, OSError):
                result = None
            if not self._destroyed:
                GLib.idle_add(self._finish_search, job, result)
        threading.Thread(target=worker, name="clipv-search", daemon=True).start()

    def _finish_search(self, job, result):
        self._search_busy = False
        if self._destroyed:
            return False
        serial, signature, _, preserve_id = job
        if self._search_next:
            nxt, self._search_next = self._search_next, None
            self._run_search(nxt)
        elif serial == self._search_serial and self.is_visible():
            if self.store.revision() != self._revision:
                self.reload(preserve_selection=False)
                return False
            self._search_pending = False
            self.listbox.set_sensitive(True)
            intent, self._search_intent = self._search_intent, None
            if result is None:
                self._apply_results([], signature, None)
                self._rendered = None
                self._show_toast("查询失败，请修改关键词后重试", error=True)
            else:
                self._apply_results(result, signature, preserve_id)
                if intent is not None and self.is_active() and not self._child and not self._menu:
                    self._activate_id(self._current_entry_id(), intent)
        return False

    def _apply_results(self, items, signature, preserve_id):
        self._rendered = signature
        pin_count = sum(e.pinned for e in items)
        foldable = self._filter == "all" and not self._query and pin_count < len(items)
        folded = foldable and self._collapsed
        self._filtered = items[pin_count:] if folded else items
        self._group_height = GROUP_HEIGHT if pin_count and self._filter not in ("snippets", "pinned") else 0
        self.fold_button.set_label(("展开固定" if folded else "收起固定") if foldable else "已固定")
        self.fold_button.set_tooltip_text("切换固定分组" if foldable else "查看固定记录")
        self._pinned_count.set_text(str(pin_count))
        summary = f"{len(items)} 条" if self._filter == "all" and not self._query and not self._days else f"{len(items)} / {len(self._entries)} 条"
        self.count_label.set_text(summary)
        self.more_button.set_image(symbol("view-filter" if self._days else "view-more"))
        self.more_button.set_tooltip_text(f"近 {self._days} 天 · 单击调整" if self._days else "时间、片段、批量与清空")
        self.view_button.set_sensitive(bool(items))
        self.clear_button.set_sensitive(self._has_unpinned)
        self.stack.set_visible_child_name("list" if items else "empty")
        if not items:
            self._update_empty()
        self._place_selection(preserve_id)

    def _place_selection(self, preserve_id):
        selected = next((i for i, e in enumerate(self._filtered) if e.id == preserve_id), 0) \
            if preserve_id is not None else 0
        self._selected = selected
        if not self._filtered:
            self._window_start = 0
        start = self._window_start if preserve_id is not None else 0
        if not start <= selected < start + WINDOW_ROWS:
            start = selected - WINDOW_ROWS // 2
        self._render(start)
        if preserve_id is None:
            self._adjustment.set_value(0)
        elif self._filtered:
            self._reveal(selected)

    def _update_empty(self):
        if not self._entries:
            icon, title, detail = "edit-paste", "还没有历史记录", "复制文字或图片后，就能在这里找到。"
        elif self._query:
            icon, title, detail = "edit-find", "没有匹配的记录", "试试更短的关键词，或切换到全部记录。"
        elif self._days:
            icon, title, detail = "edit-find", "本时间段没有记录", "调整时间范围，或切换到全部记录。"
        elif self._filter == "snippets":
            icon, title, detail = "bookmark-new", "还没有常用片段", "选中记录，按 Ctrl+S 设置名称和分组。"
        elif self._filter == "pinned":
            icon, title, detail = "non-starred", "还没有固定记录", "选中一条记录，按 Ctrl+P 即可固定。"
        else:
            kind = dict(_FILTERS)[self._filter]
            icon, title, detail = "edit-paste", f"还没有{kind}记录", f"复制{kind}后可在这里快速找到。"
        self.empty_icon.set_from_icon_name(icon + "-symbolic", Gtk.IconSize.DIALOG)
        self.empty_icon.set_pixel_size(28)
        self.empty_label.set_text(title)
        self.empty_detail.set_text(detail)
        self.reset_button.set_visible(bool(self._entries))

    def _drop_rows(self):
        for row in self._rows.values():
            row.destroy()
        self._rows.clear()
        self._rendered = None

    def _render(self, start: int):
        total = len(self._filtered)
        start = max(0, min(start, total - WINDOW_ROWS))
        self._window_start = start
        visible = self._filtered[start:start + WINDOW_ROWS]
        self._wanted = frozenset(e.content for e in visible if e.kind == "image")
        self._rendering = True
        try:
            self._above.set_visible(start > 0)
            self._below.set_visible(start + len(visible) < total)
            self._above.set_size_request(-1, start * self._row_height + self._group_height)
            self._below.set_size_request(-1, (total - start - len(visible)) * self._row_height)
            wanted_ids = {e.id for e in visible}
            for eid in self._rows.keys() - wanted_ids:
                self._rows.pop(eid).destroy()
            header = bool(self._group_height and start == 0)
            if header and not self._header.get_parent():
                self.listbox.insert(self._header, 0)
            if not header and self._header.get_parent():
                self.listbox.remove(self._header)
            for offset, entry in enumerate(visible):
                row = self._rows.get(entry.id)
                if row is not None and row.clipv_data.entry != entry:
                    row.destroy()
                    row = None
                if row is None:
                    row = self._rows[entry.id] = self._build_row(entry)
                data = row.clipv_data
                if data.query != self._query:
                    data.query = self._query
                    data.preview = self._line(entry)
                    row.clipv_preview_label.set_markup(self._preview_markup(data.preview, self._query))
                meta = self._meta_text(entry, data.category)
                if row.clipv_meta_label.get_text() != meta:
                    row.clipv_meta_label.set_text(meta)
                row.clipv_index = start + offset
                self._mark_row(entry.id, row)
                first_recent = (not entry.pinned and row.clipv_index > 0
                                and self._filtered[row.clipv_index - 1].pinned)
                ctx = row.get_style_context()
                (ctx.add_class if first_recent else ctx.remove_class)("cv-recent")
                index = offset + int(header)
                if row.get_parent() and row.get_index() != index:
                    self.listbox.remove(row)
                if not row.get_parent():
                    self.listbox.insert(row, index)
            if visible:
                selected = self._filtered[self._selected].id
                self.listbox.select_row(self._rows.get(selected))
        finally:
            self._rendering = False

    def _line(self, entry):
        if entry.kind == "image":
            size = png_size(entry.content)
            return f"[图片]  {size[0]}×{size[1]}" if size else "[图片]  文件不可用"
        text = (entry.hit_text or entry.content).replace("\x00", "␀")
        line = preview_line(text)
        terms = [q for field, q in query_terms(self._query) if not field]
        if not terms:
            return f"{entry.title[:100]}  ·  {line}" if entry.title else line
        needle = self._query if self._query in text.casefold() else next(
            (q for q in terms if q in text.casefold()), terms[0])
        if entry.title and needle in entry.title.casefold():
            return f"{entry.title}  ·  {line}"
        if needle in line[:32].casefold():
            return line
        # 小库同步模式仅回读短预览未包含的匹配。大库由只读查询线程计算命中片段。
        if (not entry.hit_text and needle not in text.casefold() and len(text) == PREVIEW_CHARS
                and (len(self._entries) < 16 or self.store.path == ":memory:")):
            full = self.store.get(entry.id)
            if full is not None:
                text = full.content
        match = next(_matches(text, needle), None)
        if match is None:
            return line
        start = max(0, match[0] - (5 if self._narrow else 12))
        return ("…" if start else "") + preview_line(text[start:start + 240])

    def _preview_markup(self, text: str, query: str) -> str:
        esc = GLib.markup_escape_text
        parts, cursor = [], 0
        spans = {span for field, q in list(query_terms(query))[:16] if not field
                 for span in _matches(text, q)}
        for start, end in sorted(spans):
            if start < cursor:
                continue
            parts.append(esc(text[cursor:start]))
            parts.append(f'<span foreground="{self.palette_.accent}" weight="bold" '
                         f'underline="single">{esc(text[start:end])}</span>')
            cursor = end
        parts.append(esc(text[cursor:]))
        return "".join(parts)

    @staticmethod
    def _meta_text(entry: Entry, category: str) -> str:
        parts = [] if category == "image" else [LABELS.get(category, "文本")]
        if entry.title:
            parts.insert(0, entry.group_name or "常用片段")
            if category == "image":
                parts.insert(0, entry.title)
        if entry.source_app:
            parts.append(entry.source_app)
        parts.append(relative_time(entry.captured_at))
        return "  ·  ".join(parts)

    def _build_row(self, entry):
        row = Gtk.ListBoxRow()
        row.set_can_focus(False)
        row.set_size_request(-1, self._row_height)
        category = _category(entry)
        row.clipv_data = RowData(entry, "", category, None)
        cell = styled(Gtk.Box(spacing=8 if self._narrow else 11), "cell")
        row.add(cell)
        side = 36 if self._dense or self._narrow else 44
        if category == "image":
            cell.add(self._thumbnail(row, entry.content))
        else:
            icon = styled(symbol(_ICONS.get(category, "text-x-generic"), 18),
                          category if category in ("text", "link") else "code")
            icon.set_size_request(side, side)
            icon.set_valign(Gtk.Align.CENTER)
            cell.add(icon)
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1 if self._dense else 2)
        info.set_valign(Gtk.Align.CENTER)
        row.clipv_preview_label = styled(Gtk.Label(xalign=0), "preview")
        row.clipv_meta_label = styled(Gtk.Label(xalign=0), "meta")
        for label in (row.clipv_preview_label, row.clipv_meta_label):
            label.set_ellipsize(Pango.EllipsizeMode.END)
            label.set_single_line_mode(True)
            info.add(label)
        if category in ("sql", "json", "path", "color"):
            styled(row.clipv_preview_label, "code-label")
        if category != "image":
            tip = (entry.hit_text or entry.content).replace("\x00", "␀")
            if len(entry.content) == PREVIEW_CHARS or len(tip) > 360:
                tip = tip[:360] + "…\nF2 查看完整记录"
            info.set_tooltip_text(tip)
        cell.pack_start(info, True, True, 0)
        row.clipv_check = styled(Gtk.Label(), "count")
        row.clipv_check.set_valign(Gtk.Align.CENTER)
        cell.add(row.clipv_check)
        actions = row.clipv_actions = Gtk.Box(spacing=1)
        actions.set_valign(Gtk.Align.CENTER)
        row.clipv_copy = icon_button("edit-copy", "仅复制  Ctrl+Enter",
                                     lambda *_: self._activate_id(entry.id, False))
        pin = icon_button("starred" if entry.pinned else "non-starred",
                          ("取消固定" if entry.pinned else "固定") + "  Ctrl+P",
                          lambda *_: self._toggle_pin(entry.id), "pinned" if entry.pinned else "pin")
        row.clipv_delete = icon_button("user-trash", "删除  Delete",
                                       lambda *_: self._delete_entry(entry.id), "danger")
        if entry.title:
            pin.set_tooltip_text("编辑常用片段  Ctrl+S")
        row.clipv_view = icon_button("view-fullscreen", "查看或编辑副本  F2",
                                     lambda *_: self._detail(entry.id))
        for button in ((pin,) if self._narrow else
                       (row.clipv_view, row.clipv_copy, pin, row.clipv_delete)):
            actions.add(button)
        cell.pack_end(actions, False, False, 0)
        row.connect("state-flags-changed", self._row_state)
        row.show_all()
        self._row_state(row)
        return row

    @staticmethod
    def _row_state(row, *_):
        # 信号参数是之前的状态；必须读取控件当前状态，否则会在鼠标移出时显示。
        active = bool(row.get_state_flags() & (Gtk.StateFlags.PRELIGHT | Gtk.StateFlags.SELECTED))
        for button in (row.clipv_copy, row.clipv_delete, row.clipv_view):
            button.set_opacity(1 if active else 0)
            button.set_sensitive(active)

    # ------------------------------------------------------------ 缩略图
    def _thumbnail(self, row, path):
        box = styled(Gtk.EventBox(), "photo")
        box.set_valign(Gtk.Align.CENTER)
        side = 36 if self._dense or self._narrow else 44
        box.set_size_request(side, side)
        image = row.clipv_thumb_image = symbol("image-x-generic", 20)
        box.add(image)
        if self._wayland:
            box.set_has_tooltip(True)
            box.connect("query-tooltip", self._native_preview, path)
        else:
            box.connect("enter-notify-event", lambda *_: self._preview.schedule(path))
            box.connect("leave-notify-event", lambda *_: self._preview.hide())
        if path in self._thumb_cache:
            self._thumb_cache.move_to_end(path)
            image.set_from_pixbuf(self._thumb_cache[path])
        elif path not in self._thumb_pending:
            if self._thumb_worker is None:
                self._thumb_worker = threading.Thread(target=self._thumb_loop,
                                                      name="clipv-thumbnails", daemon=True)
                self._thumb_worker.start()
            self._thumb_pending.add(path)
            self._thumb_queue.put(path)
        return box

    def _native_preview(self, _widget, _x, _y, _keyboard, tooltip, path):
        pixbuf = self._preview.get_tooltip_async(path, _widget)
        if pixbuf is None:
            return False
        tooltip.set_icon(pixbuf)
        return True

    def _thumb_loop(self):
        while not self._destroyed:
            path = self._thumb_queue.get()
            if path is None:
                return
            pixbuf = None
            if path in self._wanted:
                pixbuf = load_pixbuf(path, max_edge=THUMB_SIZE)
                if pixbuf is not None:
                    w, h = pixbuf.get_width(), pixbuf.get_height()
                    scale = min(1, 36 / w, 36 / h)
                    if scale < 1:
                        from gi.repository import GdkPixbuf
                        pixbuf = pixbuf.scale_simple(max(1, round(w * scale)), max(1, round(h * scale)),
                                                      GdkPixbuf.InterpType.BILINEAR)
            if not self._destroyed:
                GLib.idle_add(self._thumb_ready, path, pixbuf)

    def _thumb_ready(self, path, pixbuf):
        self._thumb_pending.discard(path)
        if self._destroyed or path not in self._wanted:
            return False
        if pixbuf is not None:
            self._thumb_cache[path] = pixbuf
            if len(self._thumb_cache) > THUMB_CACHE_LIMIT:
                self._thumb_cache.popitem(last=False)
            for row in self._rows.values():
                data = row.clipv_data
                if data.category == "image" and data.entry.content == path:
                    row.clipv_thumb_image.set_from_pixbuf(pixbuf)
        return False

    # ------------------------------------------------------------ 显示、定位与生命周期
    def is_visible(self):
        return self.get_visible()

    def xid(self):
        win = self.get_window()
        if self._wayland or not win:
            return None
        try:
            gi.require_version("GdkX11", "3.0")
            from gi.repository import GdkX11
            return int(GdkX11.X11Window.get_xid(win))
        except (ImportError, ValueError, TypeError):
            return None

    def _update_placeholder(self):
        time_scope = f"近 {self._days} 天  ·  " if self._days else ""
        hint = "搜索历史…" if self._narrow else "搜索内容、来源或片段…"
        self.placeholder.set_text(time_scope + hint)

    def show_at_cursor(self):
        self._delete_down = False
        self._preedit = False
        self.refresh_theme()
        self._position_at_cursor()
        self._reset_filters()
        self._update_placeholder()
        self._shown_at = time.monotonic()
        self.show()
        self.present()
        self.search.grab_focus()

    def _position_at_cursor(self):
        display = self.get_display()
        if self._wayland:
            monitor = display.get_primary_monitor() or display.get_monitor(0)
        else:
            seat = display.get_default_seat()
            pointer = seat.get_pointer() if seat else None
            if not pointer:
                return
            _, x, y = pointer.get_position()
            monitor = display.get_monitor_at_point(x, y)
        if not monitor:
            return
        geo = monitor.get_workarea()
        width = min(self.config.get("ui.width") or (580 if self._dense else PANEL_WIDTH), geo.width)
        height = min(self.config.get("ui.height") or (650 if self._dense else PANEL_HEIGHT), geo.height)
        if self._narrow != (width < 500):
            self._narrow = width < 500
            self._drop_rows()
        self.card.set_margin_start(MARGIN + (10 if self._narrow else 16))
        self.card.set_margin_end(MARGIN + (10 if self._narrow else 16))
        self.caption.set_visible(width >= 448)
        self.count_label.set_visible(width >= 510)
        self.theme_button.set_visible(width >= 385)
        self.batch_button.set_visible(width >= 410)
        for button in self._tabs.values():
            ctx = button.get_style_context()
            (ctx.add_class if width < 525 else ctx.remove_class)("cv-compact")
        auto = self.config.get("paste.auto_paste")
        for item, visible in zip(self._hints, (True, True, auto and width >= 625,
                                                width >= 520, width >= 415)):
            item.set_visible(visible)
        self.set_default_size(width, height)
        self.resize(width, height)
        if not self._wayland:
            self.move(geo.x + (geo.width - width) // 2, geo.y + (geo.height - height) // 2)

    def _settings(self, *_args):
        self.hide_panel()
        if self._on_settings:
            self._on_settings()

    def _on_delete_event(self, *_args):
        self.hide_panel()
        return True

    def _cancel_sources(self):
        self._cancel_search()
        for source in (self._focus_source, self._footer_source):
            if source:
                GLib.source_remove(source)
        self._focus_source = self._footer_source = 0

    def _dispose(self, *_args):
        self._destroyed = True
        self.forget_undo()
        self._cancel_sources()
        self._preview.dispose()
        self._thumb_queue.put(None)
        self._thumb_cache.clear()
        self._rows.clear()
        settings = Gtk.Settings.get_default()
        for handler in self._theme_watches:
            settings.disconnect(handler)

    def hide_panel(self, *_args):
        if self._child:
            self._child.destroy()
        if self._menu:
            self._menu.popdown()
        self._cancel_sources()
        self._reset_batch()
        self._reset_footer()
        self._preview.hide()
        self.hide()
        if _LIBC is not None and hasattr(_LIBC, "malloc_trim"):
            _LIBC.malloc_trim(0)

    def _on_focus_out(self, *_args):
        self._disarm()
        self._search_intent = None
        if not self.get_visible() or self._menu or self._child or self._focus_source or Gtk.grab_get_current():
            return False
        # 短暂 grab 与窗口首次映射不算失焦，过宽限期后再核实。
        delay = max(_FOCUS_LOSS_CHECK_MS, int(300 - (time.monotonic() - self._shown_at) * 1000))
        self._focus_source = GLib.timeout_add(delay, self._confirm_focus_loss)
        return False

    def _confirm_focus_loss(self):
        self._focus_source = 0
        if (self.get_visible() and not self.is_active() and not self._menu
                and not self._child and not Gtk.grab_get_current()):
            self.hide_panel()
        return False

    # ------------------------------------------------------------ 键盘和滚动
    def _on_key_release(self, _widget, event):
        if event.keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
            self._delete_down = False
        return False

    def _on_key_press(self, _widget, event):
        if self._preedit:
            return False
        if event.keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
            # 只按一次清空热键永远不能直接清空。即使键盘模拟重复释放，也需单独确认。
            mask = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
            if (event.state & mask) == mask:
                if not self._clear_trigger:
                    self._request_clear("button")
                return True
            if self._clear_trigger:
                self._disarm()
                return True
            if self._delete_down:
                return True
            self._delete_down = True
            if self.search.get_text() and not (event.state & mask):
                if self.search.get_selection_bounds():
                    self.search.delete_selection()
                else:
                    pos = self.search.get_position()
                    self.search.delete_text(pos, pos + 1)
                return True
        return self._handle_key(event.keyval, event.state)

    def _handle_key(self, keyval: int, state) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if keyval == Gdk.KEY_Escape:
            if self._clear_trigger:
                self._disarm()
            elif self._batch:
                self._reset_batch()
            else:
                self.hide_panel()
            return True
        if self._clear_trigger and keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            if ctrl and shift:
                self._request_clear("button")
            else:
                self._disarm()
            return True
        if keyval == Gdk.KEY_F2:
            self._detail()
            return True
        if ctrl and keyval == Gdk.KEY_comma and self._on_settings:
            self._settings()
            return True
        if ctrl and keyval in (Gdk.KEY_s, Gdk.KEY_S):
            self._snippet()
            return True
        if ctrl and keyval in (Gdk.KEY_b, Gdk.KEY_B):
            self._toggle_batch()
            return True
        if ctrl and keyval in (Gdk.KEY_z, Gdk.KEY_Z) and self.undo_pending:
            self._undo_delete()
            return True
        if self._batch and keyval == Gdk.KEY_space:
            self._toggle_mark(self._current_entry_id())
            return True
        if ctrl and keyval in (Gdk.KEY_f, Gdk.KEY_F):
            self.search.grab_focus()
            self.search.select_region(0, -1)
            return True
        if state & Gdk.ModifierType.MOD1_MASK and Gdk.KEY_1 <= keyval <= Gdk.KEY_6:
            self._on_filter(None, _FILTERS[keyval - Gdk.KEY_1][0])
            return True
        if ctrl and shift and keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
            if not self._clear_trigger:
                self._request_clear("button")
            return True
        if keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete) and (ctrl or shift or self.search.get_text()):
            return False
        if self.search.get_text() and keyval in (Gdk.KEY_Home, Gdk.KEY_End):
            return False
        movement = {
            Gdk.KEY_Down: 1, Gdk.KEY_KP_Down: 1, Gdk.KEY_Up: -1, Gdk.KEY_KP_Up: -1,
            Gdk.KEY_Home: None, Gdk.KEY_KP_Home: None,
            Gdk.KEY_End: None, Gdk.KEY_KP_End: None,
        }
        page = max(1, int(self._adjustment.get_page_size() // self._row_height))
        movement.update({Gdk.KEY_Page_Down: page, Gdk.KEY_KP_Page_Down: page,
                         Gdk.KEY_Page_Up: -page, Gdk.KEY_KP_Page_Up: -page})
        if keyval in movement:
            self._flush_search()
            self._disarm()
            self._search_intent = None
            if self._search_pending:
                return True
            if movement[keyval] is not None:
                self._select(self._selected + movement[keyval])
            else:
                self._select(0 if keyval in (Gdk.KEY_Home, Gdk.KEY_KP_Home) else len(self._filtered) - 1)
        elif keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_ISO_Enter):
            self._flush_search()
            if self._search_pending:
                self._search_intent = not ctrl
            elif self._batch:
                self._merge_marked()
            else:
                self._activate_id(self._current_entry_id(), not ctrl)
        elif keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
            self._flush_search()
            if self._batch:
                self._delete_marked()
            else:
                self._delete_entry(self._current_entry_id())
        elif ctrl and keyval in (Gdk.KEY_p, Gdk.KEY_P):
            self._flush_search()
            self._toggle_pin(self._current_entry_id())
        else:
            return False
        return True

    def _current_entry_id(self):
        if 0 <= self._selected < len(self._filtered):
            return self._filtered[self._selected].id
        return None

    def _select(self, index):
        if not self._filtered:
            return
        self._selected = min(max(0, index), len(self._filtered) - 1)
        eid = self._current_entry_id()
        if eid not in self._rows:
            self._render(self._selected - WINDOW_ROWS // 2)
        self.listbox.select_row(self._rows[eid])
        self._reveal(self._selected)

    def _reveal(self, index):
        adj = self._adjustment
        top = self._group_height + self._row_height * index
        if top < adj.get_value() or index == 0:
            adj.set_value(0 if index == 0 else top)
        elif adj.get_page_size() and top + self._row_height > adj.get_value() + adj.get_page_size():
            adj.set_value(top + self._row_height - adj.get_page_size())

    def _on_row_selected(self, _listbox, row):
        if not self._rendering and row is not None and row.get_selectable():
            self._selected = row.clipv_index

    def _on_list_scroll(self, adj):
        self._preview.hide()
        if self._destroyed or self._rendering or not self._filtered or not adj.get_page_size():
            return
        offset = adj.get_value() - self._group_height
        first = min(len(self._filtered) - 1, max(0, int(-(-offset // self._row_height))))
        last = min(len(self._filtered) - 1,
                   max(first, int((offset + adj.get_page_size()) // self._row_height) - 1))
        # 即使尚未换出 32 行缓冲区，也不能将屏外记录作为键盘操作目标。
        self._selected = min(max(first, self._selected), last)
        start = self._window_start
        if (start and first < start + 3) or (start + WINDOW_ROWS < len(self._filtered)
                                              and last >= start + WINDOW_ROWS - 3):
            start = max(0, min(first - 3, len(self._filtered) - WINDOW_ROWS))
            self._render(start)
        else:
            row = self._rows.get(self._current_entry_id())
            if row and row != self.listbox.get_selected_row():
                self.listbox.select_row(row)

    # ------------------------------------------------------------ 操作
    def _on_row_activated(self, _listbox, row):
        if row.get_selectable():
            if self._batch:
                self._toggle_mark(row.clipv_data.entry.id)
            else:
                self._activate_id(row.clipv_data.entry.id, True)

    def _activate_id(self, entry_id, want_paste):
        if entry_id is None or not self.is_visible():
            return
        self._flush_search()
        if self._search_pending or entry_id not in self._rows:
            return
        entry = self.store.get(entry_id)
        if entry is None:
            self.reload()
            self._show_toast("记录已不存在", error=True)
            return
        if entry.kind == "text" and "\x00" in entry.content:
            # GTK 的 set_text(..., -1) 会在首个 NUL 截断；由详情明确确认可见副本。
            self._show_toast("含空字符，请按 F2 查看并复制可见文本", error=True)
            return
        self.hide_panel()
        if self._on_activate:
            self._on_activate(entry, want_paste)

    def _on_list_button(self, _widget, event):
        if event.button != 3:
            return False
        row = self.listbox.get_row_at_y(int(event.y))
        if not row or not row.get_selectable():
            return False
        self.listbox.select_row(row)
        entry = row.clipv_data.entry
        self._menu = Gtk.Menu()
        items = [("查看与编辑    F2", self._detail),
                 ("仅复制到剪贴板    Ctrl+Enter", lambda eid: self._activate_id(eid, False)),
                 ("编辑片段" if entry.title else "存为片段    Ctrl+S", self._snippet)]
        if not entry.title:
            items.append(("取消固定" if entry.pinned else "固定", self._toggle_pin))
        items.append(("删除", self._delete_entry))
        for title, handler in items:
            item = Gtk.MenuItem(label=title)
            item.connect("activate", lambda _item, fn: fn(entry.id), handler)
            self._menu.append(item)
        self._menu.connect("hide", lambda *_: setattr(self, "_menu", None))
        self._menu.show_all()
        self._menu.popup_at_pointer(event)
        return True

    def _toggle_pin(self, entry_id):
        entry = self._selected_full(entry_id)
        if entry is None:
            return
        if entry.title:
            self._snippet(entry.id)
            return
        before = len(self._entries)
        self.store.set_pinned(entry.id, not entry.pinned)
        self.reload()
        toast = "已取消固定，移至最近" if entry.pinned else "已固定"
        if len(self._entries) < before:
            toast += f" · 超出容量已淘汰 {before - len(self._entries)} 条"
        self._show_toast(toast)
        self.search.grab_focus()

    def _delete_entry(self, entry_id):
        self._flush_search()
        if entry_id is not None and entry_id in self._rows and not self._search_pending:
            self._delete_ids([entry_id])
        self.search.grab_focus()

    def _request_clear(self, trigger="key"):
        if self._batch or self._search_pending:
            return
        if self.config.load_error:
            self._show_toast("请先修复配置再清空", error=True)
            return
        if self._filter != "all" or self.search.get_text().strip() or self._days:
            self._show_toast("请先切到全部并清除筛选", error=True)
            return
        if not self._has_unpinned:
            self._show_toast("没有可清空的非固定记录")
            return
        now = time.monotonic()
        if now < self._clear_confirm_until and self._clear_trigger == trigger:
            removed = self.store.clear_unpinned(expected_revision=self._clear_revision)
            if removed < 0:
                self.reload()
                self._show_toast("记录已更新，请重新确认", error=True)
                return
            self.forget_undo()
            self.reload(preserve_selection=False)
            self._show_toast(f"已清空 {removed} 条非固定记录")
            return
        self._reset_footer()
        self._clear_revision = self.store.revision()
        total, pinned = self.store.stats()
        self.confirm_label.set_text(f"清空全部 {total - pinned} 条非固定记录？保留 {pinned} 条固定。")
        self.confirm_label.set_tooltip_text("Ctrl+Shift+Enter 确认，Esc 取消。此操作不能撤销。")
        self._clear_trigger = trigger
        self._clear_confirm_until = now + 6
        self.footer_tools.hide()
        self.footer_stack.set_visible_child_name("confirm")
        self._footer_source = GLib.timeout_add(6000, self._toast_expired)
        self.clear_button.get_style_context().add_class("cv-armed")

    def _disarm(self):
        if self._clear_trigger:
            self._reset_footer()

    def _show_toast(self, text: str, error=False, duration=1800):
        self._reset_footer()
        if error:
            self.hint_label.get_style_context().add_class("cv-error")
        self.hint_label.set_text(text)
        self.footer_stack.set_visible_child_name("toast")
        self._footer_source = GLib.timeout_add(duration, self._toast_expired)

    def _toast_expired(self):
        self._footer_source = 0
        self._reset_footer()
        return False

    def _reset_footer(self):
        if self._footer_source:
            GLib.source_remove(self._footer_source)
            self._footer_source = 0
        self._clear_confirm_until = 0
        self._clear_trigger = None
        self.clear_button.get_style_context().remove_class("cv-armed")
        self.hint_label.get_style_context().remove_class("cv-error")
        self.hint_label.set_text("")
        self.footer_tools.set_visible(not self._batch)
        self.footer_stack.set_visible_child_name("batch" if self._batch else "hint")
