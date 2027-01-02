"""历史详情与常用片段编辑。所有修改仅操作副本，由调用方负责使用或保存。"""
from __future__ import annotations

import threading

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango

from .appearance import dialog_area, palette_for, resolve_theme, styled
from .content import LABELS, classify, query_terms, transform
from .images import png_size

_MAX_CHARS = 512 * 1024
_MAX_LINE = 64 * 1024  # 超长单行可能溢出 Pango 布局宽度，导致整段空白
_MAX_PIXELS = 32 * 1024 * 1024
_ACTIONS = (("json_pretty", "JSON 美化"), ("json_compact", "JSON 紧凑"),
            ("remove_blank", "去空行"), ("trim", "去两端空格"),
            ("dedupe", "去重行"), ("upper", "转为大写"), ("lower", "转为小写"))


def _area(dialog, theme, width, height):
    theme = resolve_theme(theme)
    area = dialog_area(dialog, theme)
    dialog.set_resizable(True)
    dialog.set_destroy_with_parent(True)
    parent = dialog.get_transient_for()
    display = dialog.get_display()
    monitor = (display.get_monitor_at_window(parent.get_window())
               if parent and parent.get_window() else display.get_primary_monitor())
    if monitor:
        rect = monitor.get_workarea()
        width = min(width, int(rect.width * .9))
        height = min(height, int(rect.height * .85))
    dialog.set_default_size(width, height)
    dialog.connect("key-press-event", _escape)
    p = palette_for(theme)
    provider = Gtk.CssProvider()
    styled(dialog, "detail")
    scope = f".cv-root-{theme}.cv-detail"
    rules = f"""
    {scope} textview, {scope} textview text {{
        background: {p.input_bg}; color: {p.text}; caret-color: {p.accent};
    }}
    {scope} textview text selection {{ background: {p.accent}; color: {p.on_accent}; }}
    {scope} button:disabled {{ opacity: .5; }}
    {scope} button.cv-tool {{ padding: 0 8px; min-height: 30px; }}
    """
    provider.load_from_data(rules.encode())
    screen = dialog.get_screen()
    Gtk.StyleContext.add_provider_for_screen(screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    dialog.connect("destroy", lambda *_: Gtk.StyleContext.remove_provider_for_screen(screen, provider))
    return area, p


def _escape(dialog, event):
    if event.keyval == Gdk.KEY_Escape:
        dialog.response(Gtk.ResponseType.CANCEL)
        return True
    return False


def _editor():
    return Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, left_margin=12, right_margin=12,
                        top_margin=10, bottom_margin=10, pixels_below_lines=2)


def _text(view):
    buf = view.get_buffer()
    return buf.get_text(*buf.get_bounds(), True)


def _oversized(text):
    return (len(text) > _MAX_CHARS or
            (len(text) > _MAX_LINE and any(len(line) > _MAX_LINE for line in text.split("\n"))))


def _pages(text, words):
    limit = min(_MAX_LINE, _MAX_CHARS)
    pos = 0
    if words:
        folded = text.casefold()
        pos = min((i for word in words if (i := folded.find(word)) >= 0), default=0)
        if pos and len(folded) != len(text):
            # 如 ß 折叠为 ss，折叠串的偏移不再等于原文字符位置。
            offset = 0
            for index, char in enumerate(text):
                offset += len(char.casefold())
                if offset > pos:
                    pos = index
                    break
    # 命中词跨页时提前分页，以便在一页内定位完整关键词。
    page = pos // limit
    starts = list(range(0, len(text), limit))
    if words and pos + max(map(len, words)) > (page + 1) * limit and pos > starts[page]:
        page += 1
        starts[page:] = range(pos, len(text), limit)
    return starts + [len(text)], page


class DetailDialog(Gtk.Dialog):
    def __init__(self, parent, entry, theme, on_use, query=""):
        super().__init__(title="历史详情", transient_for=parent)
        self._entry = entry
        self._on_use = on_use
        self._closed = False
        self._is_image = entry.kind == "image"
        self._readonly = False
        area, self._palette = _area(self, theme, 760, 540)
        category = "image" if self._is_image else getattr(entry, "category", "") or classify(entry.content)
        header = Gtk.Box(spacing=10)
        header.add(styled(Gtk.Label(label=LABELS.get(category, "文本")), "count"))
        self._stats = styled(Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END), "caption")
        header.pack_start(self._stats, True, True, 0)
        area.add(header)
        self._tools = Gtk.Box(spacing=6)
        area.add(self._tools)
        self._scroll = Gtk.ScrolledWindow()
        area.pack_start(self._scroll, True, True, 0)
        self._status = styled(Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END), "status")
        area.add(self._status)
        self.add_button("关闭", Gtk.ResponseType.CANCEL)
        self._copy = self.add_button("复制", Gtk.ResponseType.APPLY)
        self._copy.set_tooltip_text("仅复制，不回贴（Ctrl+Enter）")
        self.connect("key-press-event", self._copy_key)
        self._paste = styled(self.add_button("回贴", Gtk.ResponseType.OK), "primary")
        self.connect("response", self._response)
        self.connect("destroy", self._destroyed)
        if self._is_image:
            self._build_image()
        else:
            self._build_text(category, query)

    def _copy_key(self, _widget, event):
        if (event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter)
                and event.state & Gtk.accelerator_get_default_mod_mask() == Gdk.ModifierType.CONTROL_MASK):
            self.response(Gtk.ResponseType.APPLY)
            return True
        return False

    def _destroyed(self, *_):
        self._closed = True

    def _response(self, _dialog, response):
        if response not in (Gtk.ResponseType.APPLY, Gtk.ResponseType.OK):
            self.destroy()
            return
        if self._closed or not self._copy.get_sensitive():
            return
        text = None if self._is_image else (self._entry.content if self._readonly else _text(self._view))
        if text is not None and self._readonly:
            text = text.replace("\x00", "␀")
        self.destroy()
        self._on_use(text, response == Gtk.ResponseType.OK)

    def _message(self, text, error=False):
        self._status.set_text(text)
        self._status.set_tooltip_text(text)
        ctx = self._status.get_style_context()
        (ctx.add_class if error else ctx.remove_class)("cv-error")

    def _enable_use(self, enabled):
        self._copy.set_sensitive(enabled)
        self._paste.set_sensitive(enabled)

    def _tool(self, label, callback):
        button = styled(Gtk.Button(label=label), "tool")
        button.connect("clicked", callback)
        self._tools.add(button)
        return button

    def _build_text(self, category, query):
        original = self._entry.content
        self._words = list(dict.fromkeys(word for field, word in query_terms(query) if not field))
        paged = _oversized(original)
        self._readonly = paged or "\x00" in original
        self._view = _editor()
        self._view.set_editable(not self._readonly)
        self._view.set_monospace(category in ("sql", "json"))
        self._scroll.add(self._view)
        buf = self._view.get_buffer()
        self._hit = buf.create_tag("hit", background=self._palette.accent,
                                   foreground=self._palette.on_accent)
        if self._readonly:
            self._changed(buf)
            self._bounds, page = _pages(original, self._words) if paged else ([0, len(original)], 0)
            self._prev = self._tool("上一页", lambda *_: self._reset(self._page - 1))
            self._page_number = styled(Gtk.Label(), "caption")
            self._tools.add(self._page_number)
            self._next = self._tool("下一页", lambda *_: self._reset(self._page + 1))
            self._reset(page)
        else:
            menu = Gtk.Menu()
            for action, name in _ACTIONS:
                item = Gtk.MenuItem(label=name)
                item.connect("activate", self._convert, action)
                menu.append(item)
            menu.show_all()
            convert = styled(Gtk.MenuButton(label="文本转换 ▾", popup=menu), "tool")
            self._tools.add(convert)
            self._tool("恢复原文", lambda *_: self._reset())
            buf.connect("changed", self._changed)
            self._reset()
        self._view.grab_focus()

    def _reset(self, page=0):
        original = self._entry.content
        shown = original
        if self._readonly:
            count = len(self._bounds) - 1
            self._page = page
            self._prev.set_sensitive(page > 0)
            self._next.set_sensitive(page + 1 < count)
            self._page_number.set_text(f"{page + 1} / {count}")
            shown = original[self._bounds[page]:self._bounds[page + 1]].replace("\x00", "␀")
        buf = self._view.get_buffer()
        buf.set_text(shown)
        buf.place_cursor(buf.get_start_iter())
        self._view.scroll_to_mark(buf.get_insert(), 0, True, 0, 0)
        if self._readonly:
            if "\x00" in original:
                self._copy.set_label("复制可见副本")
                self._paste.set_label("回贴可见副本")
                self._message("只读 · 复制和回贴将全文中的空字符替换为 ␀，不修改原文", True)
            else:
                reason = "超限分段只读"
                if original.endswith("\n…[内容过长已截断]"):
                    reason = "采集已截断 · " + reason
                self._message(reason + " · 复制和回贴使用已保存全文", True)
        elif original.endswith("\n…[内容过长已截断]"):
            self._message("采集时已截断，仅能使用已保存的内容", True)
        if self._words:
            self._highlight()

    def _changed(self, buf):
        text = self._entry.content if self._readonly else _text(self._view)
        lines = text.count("\n") + 1 if self._readonly else buf.get_line_count()
        self._stats.set_text(f"{lines:,} 行  ·  {len(text):,} 字符  ·  {len(text.encode('utf-8')):,} 字节")
        self._enable_use(bool(text))
        self._message("仅编辑副本，不改变历史记录")
        if self._words:
            buf.remove_tag(self._hit, *buf.get_bounds())

    def _highlight(self):
        buf = self._view.get_buffer()
        first = None
        hits = 0
        for word in self._words:
            cursor = buf.get_start_iter()
            while hits < 128:
                match = cursor.forward_search(word, Gtk.TextSearchFlags.CASE_INSENSITIVE, None)
                if not match:
                    break
                start, cursor = match
                buf.apply_tag(self._hit, start, cursor)
                if first is None or start.compare(first) < 0:
                    first = start
                hits += 1
        if first is not None:
            buf.place_cursor(first)
            self._view.scroll_to_mark(buf.get_insert(), 0.1, True, 0, .35)

    def _convert(self, _item, action):
        try:
            result = transform(_text(self._view), action)
            if _oversized(result):
                raise ValueError("转换结果过大，已保留当前内容")
        except ValueError as exc:
            self._message(str(exc), True)
            return
        self._view.get_buffer().set_text(result)
        self._highlight()

    def _build_image(self):
        self._image = Gtk.Image()
        self._scroll.add(self._image)
        self._zoom = None
        self._scale = 1.0
        self._size = None
        self._loading = False
        self._pending = None
        self._tool("适应窗口", lambda *_: self._zoom_to(None))
        self._tool("实际尺寸", lambda *_: self._zoom_to(1.0))
        self._tool("−", lambda *_: self._zoom_to(self._scale / 1.25)).set_tooltip_text("缩小")
        self._tool("+", lambda *_: self._zoom_to(self._scale * 1.25)).set_tooltip_text("放大")
        self._enable_use(False)
        self._tools.set_sensitive(False)
        self._message("正在载入图片…")
        self._scroll.connect("size-allocate", self._resize)

    def _resize(self, _widget, rect):
        size = (max(1, rect.width - 4), max(1, rect.height - 4))
        if size != self._size:
            self._size = size
            if self._zoom is None:
                self._zoom_to(None)

    def _zoom_to(self, zoom):
        self._zoom = zoom
        self._pending = (zoom, self._size)
        if not self._loading:
            self._load()

    def _load(self):
        # 串行解码，只保留最近一次缩放请求，避免连续拖动并发分配大图。
        self._loading = True
        request, self._pending = self._pending, None
        path = self._entry.content

        def worker():
            try:
                original = png_size(path)
                if not original:
                    raise ValueError("图片已丢失或损坏")
                width, height = original
                if width * height > _MAX_PIXELS or max(original) > 32767:
                    raise ValueError(f"{width} × {height} 像素 · 图片过大，无法安全预览")
                zoom, (w, h) = request
                fit = min(1.0, w / width, h / height)
                limit = min(8.0, (_MAX_PIXELS / (width * height)) ** .5, 32767 / max(original))
                scale = fit if zoom is None else min(limit, max(1 / max(original), zoom))
                pix = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                    path, max(1, int(width * scale)), max(1, int(height * scale)), True)
                GLib.idle_add(self._loaded, pix, original, scale, "")
            except (ValueError, GLib.Error, OSError) as exc:
                message = str(exc) if isinstance(exc, ValueError) else "图片已丢失或损坏"
                GLib.idle_add(self._loaded, None, None, 1.0, message)

        threading.Thread(target=worker, daemon=True).start()

    def _loaded(self, pix, original, scale, error):
        self._loading = False
        if self._closed:
            return False
        if self._pending is not None:
            self._load()
            return False
        self._enable_use(pix is not None)
        self._tools.set_sensitive(pix is not None)
        if error:
            self._message(error, True)
            return False
        self._scale = scale
        self._image.set_from_pixbuf(pix)
        self._stats.set_text(f"{original[0]} × {original[1]} 像素  ·  {scale:.1%}")
        self._message("复制和回贴使用原图")
        return False


class SnippetDialog(Gtk.Dialog):
    def __init__(self, parent, entry, theme, on_save):
        super().__init__(title="编辑常用片段", transient_for=parent)
        self._on_save = on_save
        area, _ = _area(self, theme, 460, 410)
        grid = Gtk.Grid(column_spacing=12, row_spacing=10)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.add(grid)
        area.pack_start(scroll, True, True, 0)
        self._title = styled(Gtk.Entry(text=getattr(entry, "title", ""), activates_default=True), "search")
        self._group = styled(Gtk.Entry(text=getattr(entry, "group_name", ""), activates_default=True), "search")
        self._note = _editor()
        self._note.get_buffer().set_text(getattr(entry, "note", ""))
        notes = Gtk.ScrolledWindow(min_content_height=65, vexpand=True)
        notes.add(self._note)
        self._rank = styled(Gtk.Entry(text=str(getattr(entry, "rank", 0)), activates_default=True,
                                      input_purpose=Gtk.InputPurpose.NUMBER), "search")
        for i, (label, field) in enumerate((("名称", self._title), ("分组", self._group),
                                            ("顺序", self._rank), ("备注", notes))):
            caption = styled(Gtk.Label(label=label, xalign=0), "caption")
            caption.set_mnemonic_widget(self._note if field is notes else field)
            field.set_hexpand(True)
            grid.attach(caption, 0, i, 1, 1)
            grid.attach(field, 1, i, 1, 1)
        self._hint = styled(Gtk.Label(label="同组内数字小的排在前面；名称留空可取消片段。",
                                      xalign=0, wrap=True), "hint")
        area.add(self._hint)
        self.add_button("取消", Gtk.ResponseType.CANCEL)
        styled(self.add_button("保存", Gtk.ResponseType.OK), "primary")
        self.set_default_response(Gtk.ResponseType.OK)
        self.connect("response", self._response)
        self._title.grab_focus()

    def _response(self, _dialog, response):
        if response != Gtk.ResponseType.OK:
            self.destroy()
            return
        title = self._title.get_text().strip()
        if title:
            raw = self._rank.get_text().strip() or "0"
            digits = raw[1:] if raw.startswith(("-", "+")) else raw
            if not (len(digits) <= 19 and digits.isdecimal() and -2**63 <= int(raw) < 2**63):
                self._hint.set_text("顺序需要填写有效整数")
                self._rank.grab_focus()
                return
            data = title, _text(self._note), self._group.get_text().strip(), int(raw)
        else:
            data = "", "", "", 0
        self.destroy()
        self._on_save(*data)
