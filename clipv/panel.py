"""历史面板：GTK3 无边框置顶悬浮窗 + 搜索 + 列表（键盘/鼠标/高亮/主题）。

实现要点：
- Gtk.Window（UTILITY 类型、无装饰、置顶、跳过任务栏）+ RGBA 视觉，
  阴影与圆角卡片由窗口 draw 信号手绘（cairo）；
- 搜索框为 Gtk.SearchEntry，列表为 Gtk.ListBox（行内为普通 GTK 部件）；
- 主题深/浅色由 CSS Provider 实现，色板与旧版保持一致；
- 每次显示前显式 set 位置，规避 muffin 窗口重映射上移缺陷。
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass
from typing import List, Optional, Tuple

import cairo

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango  # noqa: E402

from . import config as cfg_mod
from . import preview as preview_mod
from .images import load_pixbuf, png_size
from .store import Entry, Store
from .util import preview_line, relative_time

log = logging.getLogger("clipv.panel")

PANEL_WIDTH = 690   # 460 × 1.5（可视面积放大）
PANEL_HEIGHT = 780  # 520 × 1.5
ITEM_HEIGHT = 64
THUMB_SIZE = 176     # 图片行缩略图长边（约为文本行高的 3 倍，一眼可辨内容）
IMAGE_ROW_HEIGHT = THUMB_SIZE + 14   # 缩略图 + 行内上下留白（7+7）
MARGIN = 14          # 窗口四周阴影留白
RADIUS = 12          # 卡片圆角
THUMB_CACHE_LIMIT = 32       # 缩略图 LRU 缓存上限
SEARCH_DEBOUNCE_MS = 90      # 搜索输入防抖
_FOCUS_LOSS_CHECK_MS = 120   # focus-out 后复核真实焦点的延迟

_HINT_ITEMS = (("↑↓", "选择"), ("Enter", "粘贴"), ("Ctrl+P", "固定"),
               ("Del", "删除"), ("Esc", "关闭"))
_CONFIRM_HINT = "再次按 Ctrl+Shift+Delete 确认清空非固定记录…"
_GROUP_PINNED = "已固定"

# 面板隐藏后把空闲堆归还 OS（glibc 默认不归还，反复重建列表会推高 RSS）
try:
    import ctypes
    _LIBC = ctypes.CDLL("libc.so.6")
except Exception:  # 非 glibc 环境
    _LIBC = None


# ================================================================ 主题

@dataclass(frozen=True)
class Palette:
    card_top: str
    card_bg: str
    border: str
    text: str
    muted: str
    hover: str
    selected_bg: str
    accent: str
    accent_soft: str
    accent_line: str
    input_bg: str
    divider: str
    danger: str
    danger_soft: str

# 参考图取色：近黑蓝绿底（纵向渐变）+ 深灰蓝面板 + 翠绿强调 + 珊瑚红危险色
_DARK = Palette(
    card_top="#101b25", card_bg="#080d14", border="#263142", text="#eef4f4",
    muted="#8b94a6", hover="#151d2b", selected_bg="#123329",
    accent="#30d078", accent_soft="rgba(48, 208, 120, 0.16)",
    accent_line="rgba(48, 208, 120, 0.42)",
    input_bg="#1c2433", divider="#1a2333", danger="#f06860",
    danger_soft="rgba(240, 104, 96, 0.16)")
_LIGHT = Palette(
    card_top="#fbfdfc", card_bg="#f3f7f5", border="#d5e0db", text="#14201b",
    muted="#5f7069", hover="#e9f1ed", selected_bg="#d7f2e3",
    accent="#12a150", accent_soft="rgba(18, 161, 80, 0.16)",
    accent_line="rgba(18, 161, 80, 0.38)",
    input_bg="#ffffff", divider="#dbe5e0", danger="#d64545",
    danger_soft="rgba(214, 69, 69, 0.14)")


def resolve_theme(setting: str) -> str:
    """auto 时跟随系统（GTK prefer-dark 标志 / 主题名含 dark）。"""
    if setting in ("dark", "light"):
        return setting
    try:
        settings = Gtk.Settings.get_default()
        if settings is not None:
            if settings.get_property("gtk-application-prefer-dark-theme"):
                return "dark"
            name = str(settings.get_property("gtk-theme-name") or "")
            if "dark" in name.lower():
                return "dark"
            if name:
                return "light"
    except Exception:  # 无显示环境等
        pass
    return "light"


def palette_for(theme: str) -> Palette:
    return _DARK if theme == "dark" else _LIGHT


def _hex_rgb(value: str) -> Tuple[float, float, float]:
    v = value.lstrip("#")[:6]
    return (int(v[0:2], 16) / 255.0, int(v[2:4], 16) / 255.0,
            int(v[4:6], 16) / 255.0)


def _is_wayland_backend() -> bool:
    """当前 Gdk 显示后端是否 Wayland（Wayland 下窗口不能由应用自定位）。"""
    try:
        display = Gdk.Display.get_default()
        return display is not None and "wayland" in type(display).__name__.lower()
    except Exception:
        return False


def _rounded_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -1.5707963267948966, 0)
    cr.arc(x + w - r, y + h - r, r, 0, 1.5707963267948966)
    cr.arc(x + r, y + h - r, r, 1.5707963267948966, 3.141592653589793)
    cr.arc(x + r, y + r, r, 3.141592653589793, 4.71238898038469)
    cr.close_path()


# ================================================================ 行数据

@dataclass
class RowData:
    entry: Entry
    preview: str
    last_pinned: bool = False


# ================================================================ 面板

class ClipvPanel(Gtk.Window):
    """历史面板。on_activate(entry, want_paste) 由守护进程接手后续写回/粘贴。"""

    def __init__(self, store: Store, config: cfg_mod.Config, on_activate=None):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.store = store
        self.config = config
        self._on_activate = on_activate
        self.theme = resolve_theme(config.get("ui.theme"))
        self.palette_ = palette_for(self.theme)
        self._shown_at = 0.0
        self._menu_open = False
        self._menu: Optional[Gtk.Menu] = None
        self._clear_confirm_until = 0.0
        self._footer_source = 0
        self._entries: List[Entry] = []
        self._provider: Optional[Gtk.CssProvider] = None
        self._thumb_cache: dict = {}
        self._thumb_order: List[str] = []
        self._thumb_pending: set = set()
        self._thumb_failed: set = set()
        # 单常驻工作线程串行解码：复用同一 malloc arena，
        # 避免每图一线程留下多个碎片化 arena（RSS 只涨不跌）
        self._thumb_queue: queue.Queue = queue.Queue()
        threading.Thread(target=self._thumb_worker_loop, daemon=True).start()
        self._search_debounce = 0
        self._search_changed_handler = 0
        self._destroyed = False
        self._wayland = _is_wayland_backend()
        self._preview = preview_mod.ImagePreview()
        self._preview.set_colors(self.palette_.card_bg, self.palette_.border)
        # Wayland 下浮窗（xdg_popup）无法自定位、可能干扰焦点，禁用悬停预览
        self._preview.set_enabled(not self._wayland)
        self.connect("destroy", lambda *_: setattr(self, "_destroyed", True))

        self.set_title("ClipV")
        self.get_style_context().add_class("clipv-window")
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.set_default_size(PANEL_WIDTH, PANEL_HEIGHT)
        self.set_app_paintable(True)
        screen = self.get_screen()
        if screen is not None:
            visual = screen.get_rgba_visual()
            if visual is not None:
                self.set_visual(visual)
        self.connect("draw", self._on_draw)
        self.connect("focus-out-event", self._on_focus_out)
        self.connect("key-press-event", self._on_key_press)
        self.connect("delete-event", self._on_delete_event)

        self._build_ui()
        self._apply_theme()

    # ------------------------------------------------------------ UI 搭建
    def _build_ui(self) -> None:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.add(outer)
        self._outer = outer

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.set_margin_top(MARGIN + 12)
        card.set_margin_bottom(MARGIN + 8)
        card.set_margin_start(MARGIN + 12)
        card.set_margin_end(MARGIN + 12)
        outer.pack_start(card, True, True, 0)

        self.search = Gtk.SearchEntry()
        self.search.set_placeholder_text("搜索剪贴板历史…")
        self.search.get_style_context().add_class("clipv-search")
        self._search_changed_handler = self.search.connect(
            "changed", self._on_search_changed)
        self.search.connect("key-press-event", self._on_entry_key)
        card.pack_start(self.search, False, False, 0)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.NONE)
        card.pack_start(self.stack, True, True, 0)

        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroll.get_style_context().add_class("clipv-scroll")
        self.listbox = Gtk.ListBox()
        self.listbox.set_name("clipv-list")
        self.listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.listbox.set_activate_on_single_click(True)
        self.listbox.connect("button-press-event", self._on_list_button)
        self.listbox.connect("row-activated", self._on_row_activated)
        self.scroll.add(self.listbox)
        # 滚动时隐藏悬停预览（缩略图位置变化，避免预览滞留）
        self.scroll.get_vadjustment().connect("value-changed",
                                              self._on_list_scroll)
        self.stack.add_named(self.scroll, "list")

        self.empty_label = Gtk.Label(label="")
        self.empty_label.get_style_context().add_class("clipv-empty")
        self.empty_label.set_valign(Gtk.Align.CENTER)
        self.empty_label.set_justify(Gtk.Justification.CENTER)
        self.stack.add_named(self.empty_label, "empty")

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        footer.set_margin_start(2)
        footer.set_margin_end(2)
        # 空闲态：按键帽 + 操作名；toast 态：文字反馈（同一位置用 Stack 切换）
        self.hint_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.hint_box.set_valign(Gtk.Align.CENTER)
        for keys, action in _HINT_ITEMS:
            item = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            kbd = Gtk.Label(label=keys)
            kbd.set_valign(Gtk.Align.CENTER)
            kbd.get_style_context().add_class("clipv-kbd")
            act = Gtk.Label(label=action)
            act.get_style_context().add_class("clipv-hint-item")
            item.pack_start(kbd, False, False, 0)
            item.pack_start(act, False, False, 0)
            self.hint_box.pack_start(item, False, False, 0)
        self.hint_label = Gtk.Label(label="")
        self.hint_label.set_xalign(0)
        self.hint_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.hint_label.get_style_context().add_class("clipv-hint")
        self.footer_stack = Gtk.Stack()
        self.footer_stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self.footer_stack.set_valign(Gtk.Align.CENTER)
        self.footer_stack.add_named(self.hint_box, "hint")
        self.footer_stack.add_named(self.hint_label, "toast")
        # 角标徽章：翠绿柔光胶囊（圆点 + 计数）
        self.count_badge = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                                   spacing=6)
        self.count_badge.set_valign(Gtk.Align.CENTER)
        self.count_badge.get_style_context().add_class("clipv-count")
        self.count_dot = Gtk.Box()
        self.count_dot.set_size_request(6, 6)
        self.count_dot.set_valign(Gtk.Align.CENTER)
        self.count_dot.get_style_context().add_class("clipv-count-dot")
        self.count_label = Gtk.Label(label="")
        self.count_label.get_style_context().add_class("clipv-count-text")
        self.count_badge.pack_start(self.count_dot, False, False, 0)
        self.count_badge.pack_start(self.count_label, False, False, 0)
        footer.pack_start(self.footer_stack, True, True, 0)
        footer.pack_end(self.count_badge, False, False, 0)
        card.pack_start(footer, False, False, 0)

        # 只显示子部件（窗口本身保持隐藏，show_at_cursor 时才显示）
        outer.show_all()

    # ------------------------------------------------------------ 主题
    def _css(self) -> str:
        p = self.palette_
        return f"""
        window.clipv-window {{ background: transparent; }}
        entry.clipv-search {{
            background: {p.input_bg};
            color: {p.text};
            border: 1px solid {p.border};
            border-radius: 10px;
            padding: 9px 12px;
            box-shadow: none;
            caret-color: {p.accent};
        }}
        entry.clipv-search:focus {{ border-color: {p.accent}; }}
        entry.clipv-search selection {{
            background-color: {p.accent_soft};
            color: {p.text};
        }}
        entry.clipv-search image {{ color: {p.muted}; }}
        #clipv-list {{ background: transparent; }}
        #clipv-list row {{
            margin: 2px 8px;
            padding: 0;
            border-radius: 10px;
            border-width: 1px 1px 1px 3px;
            border-style: solid;
            border-color: transparent;
        }}
        #clipv-list row:hover {{ background: {p.hover}; }}
        #clipv-list row:selected {{
            background: {p.selected_bg};
            border-color: {p.accent_soft};
            border-left-color: {p.accent};
        }}
        #clipv-list row.clipv-divider {{ border-bottom-color: {p.divider}; }}
        .clipv-thumb {{ background: transparent; }}
        label.clipv-preview {{ color: {p.text}; }}
        label.clipv-meta {{ color: {p.muted}; font-size: 11px; }}
        label.clipv-kbd {{
            background: {p.input_bg};
            color: {p.text};
            border: 1px solid {p.border};
            border-bottom-width: 2px;
            border-radius: 5px;
            padding: 0 6px;
            font-size: 11px;
            font-weight: 600;
        }}
        label.clipv-hint-item {{ color: {p.muted}; font-size: 13px; }}
        label.clipv-hint {{ color: {p.muted}; font-size: 15px; }}
        label.clipv-hint.clipv-toast {{ color: {p.accent}; }}
        label.clipv-hint.clipv-danger {{ color: {p.danger}; }}
        box.clipv-count {{
            background: {p.accent_soft};
            border: 1px solid {p.accent_line};
            border-radius: 999px;
            padding: 2px 9px 2px 8px;
        }}
        box.clipv-count-dot {{
            background: {p.accent};
            border-radius: 999px;
            min-width: 6px;
            min-height: 6px;
        }}
        label.clipv-count-text {{
            color: {p.accent};
            font-size: 12px;
            font-weight: 600;
        }}
        label.clipv-empty {{ color: {p.muted}; font-size: 13px; }}
        box.clipv-group-bar {{
            background: {p.accent};
            border-radius: 2px;
        }}
        label.clipv-group {{
            color: {p.muted};
            font-size: 11px;
            font-weight: bold;
        }}
        button.clipv-pin, button.clipv-del {{
            background: transparent;
            border: none;
            box-shadow: none;
            min-width: 24px;
            min-height: 24px;
            padding: 0;
            margin: 0;
            border-radius: 8px;
            color: {p.muted};
        }}
        button.clipv-pin:hover {{ color: {p.text}; background: {p.hover}; }}
        button.clipv-pin.clipv-pinned {{ color: {p.accent}; background: {p.accent_soft}; }}
        button.clipv-del {{ transition: opacity 120ms ease; }}
        button.clipv-del:hover {{ color: {p.danger}; background: {p.danger_soft}; }}
        .clipv-scroll scrollbar {{
            background: transparent;
            border: none;
        }}
        .clipv-scroll scrollbar slider {{
            background: {p.muted};
            border-radius: 5px;
            min-width: 6px;
            min-height: 6px;
            margin: 2px;
        }}
        .clipv-scroll scrollbar slider:hover {{ background: {p.accent}; }}
        """

    def _apply_theme(self) -> None:
        screen = self.get_screen()
        if screen is None:
            return
        if self._provider is None:
            self._provider = Gtk.CssProvider()
            Gtk.StyleContext.add_provider_for_screen(
                screen, self._provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self._provider.load_from_data(self._css().encode("utf-8"))
        self.queue_draw()

    def refresh_theme(self) -> None:
        self.theme = resolve_theme(self.config.get("ui.theme"))
        self.palette_ = palette_for(self.theme)
        self._preview.set_colors(self.palette_.card_bg, self.palette_.border)
        self._apply_theme()

    # ------------------------------------------------------------ 手绘背景
    def _on_draw(self, widget, cr) -> bool:
        w = widget.get_allocated_width()
        h = widget.get_allocated_height()
        if w <= 2 * MARGIN or h <= 2 * MARGIN:
            return False
        # 透明底（RGBA 窗口）
        cr.save()
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.restore()
        # 阴影：由外向内逐圈加深
        for d in range(1, MARGIN + 1):
            alpha = 0.10 * (1.0 - (d - 1) / MARGIN) ** 2.2
            if alpha <= 0.002:
                continue
            cr.set_source_rgba(0, 0, 0, alpha)
            _rounded_rect(cr, MARGIN - d, MARGIN - d,
                          w - 2 * (MARGIN - d), h - 2 * (MARGIN - d),
                          RADIUS + d * 0.8)
            cr.fill()
        # 卡片底：纵向渐变（顶亮底深，参考图氛围）
        card_h = h - 2 * MARGIN
        r0, g0, b0 = _hex_rgb(self.palette_.card_top)
        r1, g1, b1 = _hex_rgb(self.palette_.card_bg)
        grad = cairo.LinearGradient(0, MARGIN, 0, MARGIN + card_h * 0.55)
        grad.add_color_stop_rgb(0.0, r0, g0, b0)
        grad.add_color_stop_rgb(1.0, r1, g1, b1)
        cr.set_source(grad)
        _rounded_rect(cr, MARGIN, MARGIN, w - 2 * MARGIN, card_h, RADIUS)
        cr.fill()
        # 顶部翠绿微光（裁剪在卡片圆角内）
        ar, ag, ab = _hex_rgb(self.palette_.accent)
        glow = 0.10 if self.theme == "dark" else 0.05
        cr.save()
        _rounded_rect(cr, MARGIN, MARGIN, w - 2 * MARGIN, card_h, RADIUS)
        cr.clip()
        ga = cairo.LinearGradient(0, MARGIN, 0, MARGIN + card_h * 0.30)
        ga.add_color_stop_rgba(0.0, ar, ag, ab, glow)
        ga.add_color_stop_rgba(1.0, ar, ag, ab, 0.0)
        cr.set_source(ga)
        cr.rectangle(MARGIN, MARGIN, w - 2 * MARGIN, card_h * 0.30)
        cr.fill()
        cr.restore()
        # 卡片边框
        r, g, b = _hex_rgb(self.palette_.border)
        cr.set_source_rgba(r, g, b, 1.0)
        _rounded_rect(cr, MARGIN, MARGIN, w - 2 * MARGIN, card_h, RADIUS)
        cr.set_line_width(1.0)
        cr.stroke()
        return False

    def _on_delete_event(self, *_args) -> bool:
        return True  # 拦截 WM 关闭请求，仅隐藏

    # ------------------------------------------------------------ 数据
    def reload(self, preserve_selection: bool = True) -> None:
        """从存储重新加载并按当前搜索过滤。"""
        current_id = self._current_entry_id() if preserve_selection else None
        self._entries = self.store.list_previews()
        self._rebuild_filtered(current_id)

    def _current_entry_id(self) -> Optional[int]:
        row = self.listbox.get_selected_row()
        data = getattr(row, "clipv_data", None) if row is not None else None
        return data.entry.id if data is not None else None

    def _rebuild_filtered(self, preserve_id: Optional[int] = None) -> None:
        """差量重建：按 entry.id 复用行部件，只新建/刷新变化的行。"""
        query = self.search.get_text().strip()
        folded = query.casefold()
        filtered = (self.store.list_previews(folded) if folded
                    else self._entries)
        self._trim_thumb_cache(filtered)
        pinned_count = sum(1 for e in filtered if e.pinned)
        self._preview.hide()    # 行可能移动/销毁，预览同步隐藏

        existing = {}
        for row in self.listbox.get_children():
            data = getattr(row, "clipv_data", None)
            if data is None:
                self.listbox.remove(row)   # 旧组头
            else:
                existing[data.entry.id] = row

        desired: List[Gtk.ListBoxRow] = []
        if pinned_count:
            desired.append(self._build_group_header())
        target_row: Optional[Gtk.ListBoxRow] = None
        for i, entry in enumerate(filtered):
            last_pinned = (i == pinned_count - 1 and i < len(filtered) - 1)
            row = existing.get(entry.id)
            if row is not None and self._row_matches(row, entry):
                self._refresh_row(row, entry, query, last_pinned)
            else:
                if row is not None:
                    self.listbox.remove(row)
                preview = (self._image_preview(entry) if entry.kind == "image"
                           else preview_line(entry.content))
                data = RowData(entry=entry, preview=preview,
                               last_pinned=last_pinned)
                row = self._build_row(data, query)
                row.show_all()
                self._set_delete_visible(row, False)
            desired.append(row)
            if entry.id == preserve_id:
                target_row = row

        # 全部摘下再按新顺序装回：Python 引用保活部件，
        # 避免逐行销毁重建（搜索按键路径上的主要开销）
        for row in self.listbox.get_children():
            self.listbox.remove(row)
        for i, row in enumerate(desired):
            self.listbox.insert(row, i)

        if filtered:
            if target_row is None:
                target_row = next(
                    (r for r in desired if r.get_selectable()), None)
            if target_row is not None:
                self.listbox.select_row(target_row)
        self.stack.set_visible_child_name("list" if filtered else "empty")
        self.empty_label.set_text(
            "没有匹配的结果" if self._entries
            else "还没有历史记录，复制点什么吧")
        self.count_label.set_text(f"{len(filtered)} 条")

    @staticmethod
    def _row_matches(row: Gtk.ListBoxRow, entry: Entry) -> bool:
        old = row.clipv_data.entry
        return (old.kind == entry.kind and old.pinned == entry.pinned
                and old.captured_at == entry.captured_at
                and old.content == entry.content)

    def _refresh_row(self, row: Gtk.ListBoxRow, entry: Entry,
                     query: str, last_pinned: bool) -> None:
        """复用行：仅更新随搜索词/时间变化的展示内容。"""
        data = row.clipv_data
        data.entry = entry
        data.preview = (self._image_preview(entry) if entry.kind == "image"
                        else preview_line(entry.content))
        data.last_pinned = last_pinned
        row.clipv_preview_label.set_markup(
            self._preview_markup(data.preview, query))
        row.clipv_meta_label.set_text(self._meta_text(entry))
        ctx = row.get_style_context()
        if last_pinned and not entry.pinned:
            ctx.add_class("clipv-divider")
        else:
            ctx.remove_class("clipv-divider")

    def _build_group_header(self) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row.set_selectable(False)
        row.set_activatable(False)
        hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        hbox.set_margin_start(14)
        hbox.set_margin_top(8)
        hbox.set_margin_bottom(2)
        bar = Gtk.Box()
        bar.set_size_request(3, 11)
        bar.set_valign(Gtk.Align.CENTER)
        bar.get_style_context().add_class("clipv-group-bar")
        label = Gtk.Label(label=_GROUP_PINNED)
        label.set_xalign(0)
        label.get_style_context().add_class("clipv-group")
        hbox.pack_start(bar, False, False, 0)
        hbox.pack_start(label, False, False, 0)
        row.add(hbox)
        row.show_all()
        return row

    @staticmethod
    def _set_delete_visible(row: Gtk.ListBoxRow, visible: bool) -> None:
        """opacity 而非 hide：保持占位，悬停时行内布局不跳动。"""
        row.clipv_delete.set_opacity(1.0 if visible else 0.0)
        row.clipv_delete.set_sensitive(visible)

    def _trim_thumb_cache(self, filtered: List[Entry]) -> None:
        valid = {e.content for e in filtered if e.kind == "image"}
        for key in list(self._thumb_cache):
            if key not in valid:
                del self._thumb_cache[key]
                if key in self._thumb_order:
                    self._thumb_order.remove(key)
        self._thumb_failed &= valid

    @staticmethod
    def _image_preview(entry: Entry) -> str:
        size = png_size(entry.content)
        return f"[图片] {size[0]}×{size[1]}" if size else "[图片]"

    def _thumb_pixbuf(self, path: str):
        """行内缩略图：命中缓存直接返回；未命中后台解码，先返回 None。"""
        if path in self._thumb_cache:
            self._thumb_order.remove(path)
            self._thumb_order.append(path)
            return self._thumb_cache[path]
        if path in self._thumb_failed or path in self._thumb_pending:
            return None
        self._thumb_pending.add(path)
        self._thumb_queue.put(path)
        return None

    def _thumb_worker_loop(self) -> None:
        while True:
            path = self._thumb_queue.get()
            pixbuf = load_pixbuf(path, max_edge=THUMB_SIZE)
            GLib.idle_add(self._thumb_ready, path, pixbuf)

    def _thumb_ready(self, path: str, pixbuf) -> bool:
        self._thumb_pending.discard(path)
        if self._destroyed:
            return False
        if pixbuf is None:
            self._thumb_failed.add(path)   # 图片内容寻址不可变，失败不必重试
            return False
        self._thumb_cache[path] = pixbuf
        self._thumb_order.append(path)
        while len(self._thumb_order) > THUMB_CACHE_LIMIT:
            old = self._thumb_order.pop(0)
            self._thumb_cache.pop(old, None)
        for row in self.listbox.get_children():
            data = getattr(row, "clipv_data", None)
            if data is not None and data.entry.kind == "image" \
                    and data.entry.content == path:
                img = getattr(row, "clipv_thumb_image", None)
                if img is not None:
                    img.set_from_pixbuf(pixbuf)
        return False

    def _build_row(self, data: RowData, query: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        # 图片行更高：缩略图放大后文本区垂直居中
        row.set_size_request(
            -1, IMAGE_ROW_HEIGHT if data.entry.kind == "image" else ITEM_HEIGHT)
        row.clipv_data = data
        tip = data.entry.content
        row.set_tooltip_text(tip if len(tip) <= 800 else tip[:800] + "\n…")
        if data.last_pinned and not data.entry.pinned:
            row.get_style_context().add_class("clipv-divider")

        hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hbox.set_margin_start(13)   # 16 - 3（选中左条占位）
        hbox.set_margin_end(10)
        hbox.set_margin_top(7)
        hbox.set_margin_bottom(7)
        row.add(hbox)

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        vbox.set_valign(Gtk.Align.CENTER)
        preview = Gtk.Label()
        preview.set_markup(self._preview_markup(data.preview, query))
        preview.set_xalign(0)
        preview.set_ellipsize(Pango.EllipsizeMode.END)
        preview.get_style_context().add_class("clipv-preview")
        meta = Gtk.Label(label=self._meta_text(data.entry))
        meta.set_xalign(0)
        meta.set_ellipsize(Pango.EllipsizeMode.END)
        meta.get_style_context().add_class("clipv-meta")
        vbox.pack_start(preview, False, False, 0)
        vbox.pack_start(meta, False, False, 0)
        hbox.pack_start(vbox, True, True, 0)
        row.clipv_preview_label = preview
        row.clipv_meta_label = meta
        if data.entry.kind == "image":
            img = Gtk.Image()
            thumb = self._thumb_pixbuf(data.entry.content)
            if thumb is not None:
                img.set_from_pixbuf(thumb)
            img.set_valign(Gtk.Align.CENTER)
            row.clipv_thumb_image = img
            # EventBox 提供事件窗口：悬停时弹出稍大的预览（preview.py）
            thumb_box = Gtk.EventBox()
            thumb_box.get_style_context().add_class("clipv-thumb")
            thumb_box.add(img)
            path = data.entry.content
            thumb_box.connect(
                "enter-notify-event",
                lambda *_: self._preview.schedule(path))
            thumb_box.connect(
                "leave-notify-event",
                lambda *_: self._preview.hide())
            hbox.pack_start(thumb_box, False, False, 0)
            hbox.reorder_child(thumb_box, 0)

        pin = Gtk.Button(label="★" if data.entry.pinned else "☆")
        pin.get_style_context().add_class("clipv-pin")
        if data.entry.pinned:
            pin.get_style_context().add_class("clipv-pinned")
        pin.set_valign(Gtk.Align.CENTER)
        pin.set_relief(Gtk.ReliefStyle.NONE)
        pin.set_can_focus(False)
        pin.connect("clicked", lambda *_: self._toggle_pin(data.entry.id))
        hbox.pack_end(pin, False, False, 0)

        delete = Gtk.Button(label="✕")
        delete.get_style_context().add_class("clipv-del")
        delete.set_valign(Gtk.Align.CENTER)
        delete.set_relief(Gtk.ReliefStyle.NONE)
        delete.set_can_focus(False)
        delete.connect("clicked", lambda *_: self._delete_entry(data.entry.id))
        hbox.pack_end(delete, False, False, 0)
        row.clipv_delete = delete

        def on_state(_row, flags):
            self._set_delete_visible(row, bool(flags & Gtk.StateFlags.PRELIGHT))
        row.connect("state-flags-changed", on_state)
        return row

    @staticmethod
    def _meta_text(entry: Entry) -> str:
        meta = relative_time(entry.captured_at)
        if entry.source_app:
            meta += f" · {entry.source_app}"
        return meta

    def _preview_markup(self, text: str, query: str) -> str:
        """预览行 Pango markup：命中搜索关键词的片段加翠绿高亮底色。"""
        qf = query.strip().casefold()
        if not qf or qf not in text.casefold():
            return GLib.markup_escape_text(text)
        out: List[str] = []
        pos = 0
        qlen = len(qf)
        fold = text.casefold()
        while True:
            idx = fold.find(qf, pos)
            if idx < 0:
                out.append(GLib.markup_escape_text(text[pos:]))
                break
            if idx > pos:
                out.append(GLib.markup_escape_text(text[pos:idx]))
            hit = GLib.markup_escape_text(text[idx:idx + qlen])
            out.append(f'<span bgcolor="{self.palette_.accent}" bgalpha="28%">'
                       f"{hit}</span>")
            pos = idx + qlen
        return "".join(out)

    def _on_search_changed(self, _entry) -> None:
        if self._search_debounce:
            GLib.source_remove(self._search_debounce)
            self._search_debounce = 0
        if not self._entries and not self.search.get_text():
            return
        self._search_debounce = GLib.timeout_add(
            SEARCH_DEBOUNCE_MS, self._search_tick)

    def _search_tick(self) -> bool:
        self._search_debounce = 0
        self._rebuild_filtered()
        return False

    def _cancel_search_debounce(self) -> None:
        if self._search_debounce:
            GLib.source_remove(self._search_debounce)
            self._search_debounce = 0

    # ------------------------------------------------------------ 显示/隐藏
    def is_visible(self) -> bool:
        return self.get_visible()

    def xid(self) -> Optional[int]:
        """底层 X11 窗口 id（非 X11 会话或窗口句柄未创建时返回 None）。"""
        win = self.get_window()
        if win is None:
            return None
        try:
            gi.require_version("GdkX11", "3.0")
            from gi.repository import GdkX11
            return int(GdkX11.X11Window.get_xid(win))
        except Exception:
            return None

    def show_at_cursor(self) -> None:
        """显示在鼠标所在显示器（X11 精确居中；Wayland 由合成器决定）。"""
        self._cancel_search_debounce()
        # 清空搜索框时阻塞 changed 信号，避免"旧词重建 + 空词重建"两次
        self.search.handler_block(self._search_changed_handler)
        self.search.set_text("")
        self.search.handler_unblock(self._search_changed_handler)
        self.reload(preserve_selection=False)
        self._position_at_cursor()
        self.show()
        self.present()
        self.search.grab_focus()
        self._shown_at = time.monotonic()

    def _position_at_cursor(self) -> None:
        if self._wayland:
            # Wayland 不允许客户端设置窗口位置，面板位置由合成器决定
            return
        try:
            display = Gdk.Display.get_default()
            if display is None:
                return
            seat = display.get_default_seat()
            pointer = seat.get_pointer() if seat is not None else None
            if pointer is None:
                return
            _screen, mx, my = pointer.get_position()
            monitor = display.get_monitor_at_point(mx, my)
            if monitor is None:
                return
            geo = monitor.get_workarea()
            x = geo.x + max(0, (geo.width - PANEL_WIDTH) // 2)
            y = geo.y + max(0, int(geo.height * 0.24))
            # 小屏幕防护：面板放大后可能超出工作区底部
            y = min(y, geo.y + max(0, geo.height - PANEL_HEIGHT))
            # 每次显示前显式设置位置：
            # 规避 muffin（Cinnamon WM）窗口重映射上移缺陷，同时保证定位稳定
            self.move(x, y)
        except Exception:
            log.debug("面板定位失败", exc_info=True)

    def hide_panel(self) -> None:
        self._preview.hide()
        self.hide()
        if _LIBC is not None:
            try:
                _LIBC.malloc_trim(0)
            except Exception:
                pass

    # ------------------------------------------------------------ 键盘
    def _on_entry_key(self, _widget, event) -> bool:
        return self._handle_key(event.keyval, event.state)

    def _on_key_press(self, _widget, event) -> bool:
        # 焦点不在搜索框时（点击行/按钮后）的兜底
        return self._handle_key(event.keyval, event.state)

    def _handle_key(self, keyval: int, state) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if keyval in (Gdk.KEY_Down, Gdk.KEY_KP_Down):
            self._move_selection(1)
            return True
        if keyval in (Gdk.KEY_Up, Gdk.KEY_KP_Up):
            self._move_selection(-1)
            return True
        if keyval in (Gdk.KEY_Home, Gdk.KEY_KP_Home):
            self._select_edge(first=True)
            return True
        if keyval in (Gdk.KEY_End, Gdk.KEY_KP_End):
            self._select_edge(first=False)
            return True
        if keyval in (Gdk.KEY_Page_Down, Gdk.KEY_KP_Page_Down):
            self._page_selection(1)
            return True
        if keyval in (Gdk.KEY_Page_Up, Gdk.KEY_KP_Page_Up):
            self._page_selection(-1)
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_ISO_Enter):
            # Ctrl+Enter 仅复制，Enter 回贴（可选自动粘贴）
            self._activate_current(want_paste=not ctrl)
            return True
        if keyval == Gdk.KEY_Escape:
            self.hide_panel()
            return True
        if keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
            if ctrl and shift:
                self._request_clear()
            elif ctrl:
                pass  # Ctrl+Delete 未定义，忽略
            else:
                self._delete_current()
            return True
        if keyval in (Gdk.KEY_p, Gdk.KEY_P) and ctrl:
            eid = self._current_entry_id()
            if eid is not None:
                self._toggle_pin(eid)
            return True
        return False

    def _selectable_rows(self) -> List[Gtk.ListBoxRow]:
        return [r for r in self.listbox.get_children() if r.get_selectable()]

    def _move_selection(self, delta: int) -> None:
        rows = self._selectable_rows()
        if not rows:
            return
        row = self.listbox.get_selected_row()
        if row is None or row not in rows:
            new_row = rows[0] if delta > 0 else rows[-1]
        else:
            index = max(0, min(len(rows) - 1, rows.index(row) + delta))
            new_row = rows[index]
        self.listbox.select_row(new_row)
        self._scroll_to_row(new_row)

    def _select_edge(self, first: bool) -> None:
        rows = self._selectable_rows()
        if not rows:
            return
        row = rows[0] if first else rows[-1]
        self.listbox.select_row(row)
        self._scroll_to_row(row)

    def _page_selection(self, direction: int) -> None:
        """按可视页高翻页：选中目标滚动位置处的行。"""
        adj = self.scroll.get_vadjustment()
        page = adj.get_page_size()
        target = adj.get_value() + direction * page
        target = max(0.0, min(target, max(0.0, adj.get_upper() - page)))
        row = self.listbox.get_row_at_y(int(target))
        if row is not None and not row.get_selectable():
            row = self.listbox.get_row_at_index(row.get_index() + 1)
        if row is None or not row.get_selectable():
            rows = self._selectable_rows()
            if not rows:
                return
            row = rows[0] if direction > 0 else rows[-1]
        self.listbox.select_row(row)
        self._scroll_to_row(row)

    def _scroll_to_row(self, row: Gtk.ListBoxRow) -> None:
        def do_scroll() -> bool:
            adj = self.scroll.get_vadjustment()
            alloc = row.get_allocation()
            top = adj.get_value()
            bottom = top + adj.get_page_size()
            if alloc.y < top:
                adj.set_value(alloc.y)
            elif alloc.y + alloc.height > bottom:
                adj.set_value(alloc.y + alloc.height - adj.get_page_size())
            return False
        GLib.idle_add(do_scroll)

    # ------------------------------------------------------------ 鼠标
    def _on_list_scroll(self, _adj) -> None:
        self._preview.hide()

    def _on_row_activated(self, _listbox, row) -> None:
        data = getattr(row, "clipv_data", None)
        if data is None:
            return
        entry = self.store.get(data.entry.id)   # 列表仅存预览，回贴取全文
        if entry is not None:
            self._activate_entry(entry, want_paste=True)

    def _on_list_button(self, _widget, event) -> bool:
        if event.button == 3:   # 右键菜单
            row = self.listbox.get_row_at_y(int(event.y))
            data = getattr(row, "clipv_data", None) if row is not None else None
            if data is None:
                return False
            self.listbox.select_row(row)
            self._popup_menu(row, event)
            return True
        return False

    def _popup_menu(self, row, event) -> None:
        data = row.clipv_data
        menu = Gtk.Menu()
        item_pin = Gtk.MenuItem(
            label="取消固定" if data.entry.pinned else "固定")
        item_pin.connect("activate", lambda *_: self._toggle_pin(data.entry.id))
        item_copy = Gtk.MenuItem(label="仅复制到剪贴板")

        def copy_only(*_args):
            entry = self.store.get(data.entry.id)
            if entry is not None:
                self._activate_entry(entry, want_paste=False)
        item_copy.connect("activate", copy_only)
        item_del = Gtk.MenuItem(label="删除")
        item_del.connect("activate", lambda *_: self._delete_entry(data.entry.id))
        menu.append(item_pin)
        menu.append(item_copy)
        menu.append(Gtk.SeparatorMenuItem())
        menu.append(item_del)
        menu.show_all()
        self._menu_open = True
        self._menu = menu
        menu.connect("hide", self._on_menu_hide)
        menu.popup_at_pointer(event)

    def _on_menu_hide(self, *_args) -> None:
        self._menu_open = False
        self._menu = None

    # ------------------------------------------------------------ 操作
    def _activate_current(self, want_paste: bool) -> None:
        eid = self._current_entry_id()
        if eid is None:
            return
        entry = self.store.get(eid)
        if entry is not None:
            self._activate_entry(entry, want_paste)

    def _activate_entry(self, entry: Entry, want_paste: bool) -> None:
        if not self.is_visible():
            return  # 防双击/竞态导致的二次触发
        # 先隐藏面板，再交给守护进程写回/粘贴（F-27/F-29 时序）
        self.hide_panel()
        if self._on_activate is not None:
            self._on_activate(entry, want_paste)

    def _toggle_pin(self, entry_id: int) -> None:
        entry = self.store.get(entry_id)
        if entry is None:
            return
        self.store.set_pinned(entry_id, not entry.pinned)
        self.reload(preserve_selection=True)
        self._show_toast("已固定" if not entry.pinned else "已取消固定")
        self.search.grab_focus()

    def _delete_current(self) -> None:
        eid = self._current_entry_id()
        if eid is not None:
            self._delete_entry(eid)

    def _delete_entry(self, entry_id: int) -> None:
        row = self.listbox.get_selected_row()
        index = row.get_index() if row is not None else 0
        if self.store.delete(entry_id):
            self.reload(preserve_selection=False)
            count = len(self.listbox.get_children())
            if count:
                target = self.listbox.get_row_at_index(min(index, count - 1))
                if target is not None and target.get_selectable():
                    self.listbox.select_row(target)
            self._show_toast("已删除")
        self.search.grab_focus()

    def _request_clear(self) -> None:
        now = time.monotonic()
        if now < self._clear_confirm_until:
            removed = self.store.clear_unpinned()
            self._clear_confirm_until = 0.0
            self.reload(preserve_selection=False)
            self._show_toast(f"已清空 {removed} 条非固定记录")
            return
        self._clear_confirm_until = now + 2.5
        ctx = self.hint_label.get_style_context()
        ctx.remove_class("clipv-toast")
        ctx.add_class("clipv-danger")
        self.hint_label.set_text(_CONFIRM_HINT)
        self.footer_stack.set_visible_child_name("toast")
        self._schedule_footer_reset(2500)

    # ------------------------------------------------------------ 反馈
    def _show_toast(self, text: str) -> None:
        ctx = self.hint_label.get_style_context()
        ctx.remove_class("clipv-danger")
        ctx.add_class("clipv-toast")
        self.hint_label.set_text(text)
        self.footer_stack.set_visible_child_name("toast")
        self._schedule_footer_reset(1800)

    def _schedule_footer_reset(self, ms: int) -> None:
        self._remove_footer_source()
        self._footer_source = GLib.timeout_add(ms, self._reset_footer)

    def _remove_footer_source(self) -> None:
        if self._footer_source:
            GLib.source_remove(self._footer_source)
            self._footer_source = 0

    def _reset_footer(self) -> bool:
        self._footer_source = 0
        self._clear_confirm_until = 0.0
        ctx = self.hint_label.get_style_context()
        ctx.remove_class("clipv-toast")
        ctx.remove_class("clipv-danger")
        self.hint_label.set_text("")
        self.footer_stack.set_visible_child_name("hint")
        return False

    # ------------------------------------------------------------ 窗口事件
    def _on_focus_out(self, _widget, _event) -> bool:
        if not self.get_visible():
            return False
        # 刚显示时的短暂失活（WM 交互）不算用户切换窗口
        if time.monotonic() - self._shown_at < 0.3 or self._menu_open:
            return False
        if Gtk.grab_get_current() is not None:
            return False  # 右键菜单等内部 grab 期间不隐藏
        # 临时键盘 grab（输入法候选/其他应用菜单/远程输入工具）也会产生
        # focus-out(NotifyGrab)；延迟复核真实焦点，避免误隐藏（F-29）
        GLib.timeout_add(_FOCUS_LOSS_CHECK_MS, self._confirm_focus_loss)
        return False

    def _confirm_focus_loss(self) -> bool:
        if self.get_visible() and not self.is_active():
            self.hide_panel()
        return False
