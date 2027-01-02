"""ClipV 偏好设置。只写入用户改动的项目；数据管理操作独立执行。"""
from __future__ import annotations

import os
import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Pango

from .appearance import dialog_area, styled, resolve_theme, palette_for
from .config import ConfigError, INT_RANGES
from .privacy import pause_label, pause_until


def _caption(text, style="caption"):
    label = styled(Gtk.Label(label=text, xalign=0, wrap=True), style)
    label.set_max_width_chars(38)
    label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    return label


def _action(text, callback):
    button = Gtk.Button(label=text)
    button.connect("clicked", lambda *_: callback())
    return button


def _size(value):
    return f"{value / (1024 ** 2):.1f} MiB" if value >= 1024 ** 2 else f"{value / 1024:.1f} KiB"


class SettingsDialog(Gtk.Dialog):
    def __init__(self, config, store, on_apply, on_hotkey, on_backup, on_restore, parent=None):
        super().__init__(title="ClipV 设置", transient_for=parent)
        self.config, self.store, self._apply = config, store, on_apply
        self.fields, self._readers, self._before = {}, {}, {}
        self.set_icon_name("clipv")
        mode = resolve_theme(config.get("ui.theme"))
        area = dialog_area(self, mode)
        self.set_resizable(True)
        screen = self.get_display().get_primary_monitor() or self.get_display().get_monitor(0)
        geo = screen.get_workarea() if screen else None
        width, height = (min(556, geo.width - 24), min(608, geo.height - 68)) if geo else (556, 608)
        self.set_default_size(max(300, width), max(330, height))
        self.narrow = width < 460
        if self.narrow:
            self.set_border_width(4)
            area.set_margin_start(2)
            area.set_margin_end(2)
        self._style(mode)
        top = Gtk.Box(spacing=8)
        top.pack_start(_caption("偏好设置", "heading"), True, True, 0)
        top.add(_action("呼出快捷键", on_hotkey))
        area.add(top)
        self.pages = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=90)
        switcher = Gtk.StackSwitcher(stack=self.pages, homogeneous=True)
        area.add(switcher)
        area.pack_start(self.pages, True, True, 0)
        self._page("appearance", "外观", "显示与布局")
        self._choices("ui.theme", "外观", [("auto", "跟随系统"), ("dark", "深色"), ("light", "浅色")])
        self._choices("ui.density", "列表密度", [("standard", "标准"), ("compact", "紧凑")])
        self._toggle("ui.collapse_pinned", "默认收起固定记录")
        self._dimension("ui.width", "面板宽度")
        self._dimension("ui.height", "面板高度")
        self.page.add(_caption("自适应尺寸按密度选择；面板将限制在显示器工作区内。"))
        self._page("capture", "采集", "复制与回贴")
        self._toggle("paste.auto_paste", "回车后自动粘贴")
        self._spin("paste.delay_ms", "回贴等待（毫秒）", 10)
        self._spin("daemon.poll_interval_ms", "X11 采集等待（毫秒）", 10)
        self._spin("history.max_item_kb", "单条文本上限（KiB）")
        self._spin("history.max_items", "非固定记录上限")
        self.page.add(_caption("降低记录上限后，下一次写入会淘汰超额的较早记录。图片另受容量策略管理。"))
        self._page("privacy", "隐私", "自动记录")
        self.page.add(_caption("当前状态：" + pause_label(config)))
        self._choices(None, "记录策略", [("keep", "保持现状"), ("0", "恢复记录"), ("5", "暂停 5 分钟"),
                                    ("15", "暂停 15 分钟"), ("60", "暂停 1 小时"), ("-1", "持续暂停")])
        self._toggle("privacy.skip_sensitive", "跳过疑似敏感文本")
        self.page.add(_caption("暂停时不会自动采集，也不接受命令行新增。查看、编辑副本与回贴已有记录不受影响。"))
        self.page.add(_caption("仅在本机匹配部分密钥、口令和验证码，无法识别全部敏感信息；处理机密内容前请暂停采集。"))
        self.page.add(_caption("忽略应用（X11，英文逗号分隔）", "group"))
        ignore = styled(Gtk.Entry(text=", ".join(config.get("ignore.apps"))), "search")
        ignore.get_accessible().set_name("忽略应用")
        self.page.add(ignore)
        self._track("ignore.apps", ignore, ignore.get_text)
        self.page.add(_caption("X11 按窗口类名估计来源。Wayland 无法按应用过滤，仍会跳过提供敏感标记的内容。"))
        self._page("data", "数据", "本地存储")
        self.stats = _caption("")
        self.page.add(self.stats)
        self._usage()
        location = os.path.abspath(os.fspath(store.path))
        home = os.path.expanduser("~") + os.sep
        path = _caption("~/" + location[len(home):] if location.startswith(home) else location)
        path.set_selectable(True)
        path.set_tooltip_text("更改 storage.path 需重启，不自动迁移原记录")
        self.page.add(path)
        self._spin("history.retention_days", "保留天数（0 不限）")
        self._spin("history.image_quota_mb", "图片 MiB（0 不限）")
        self.page.add(_caption("先按时间、再按图片容量淘汰旧记录。固定和片段始终保留，可能超过限额。正常使用中的历史库不加密。"))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL if self.narrow else Gtk.Orientation.HORIZONTAL, spacing=6)
        box.add(_action("加密备份", on_backup))
        box.add(_action("恢复到新库", on_restore))
        box.add(_action("刷新用量", self._usage))
        self.page.add(box)
        self.status = _caption("", "status")
        self.status.set_no_show_all(True)
        self.status.get_style_context().add_class("cv-error")
        area.add(self.status)
        self.add_button("取消", Gtk.ResponseType.CANCEL)
        styled(self.add_button("保存", Gtk.ResponseType.OK), "primary")
        self.set_default_response(Gtk.ResponseType.OK)
        self.connect("response", self._response)
        if config.load_error:
            self._error("配置损坏，已暂停采集。请先修复配置文件。")

    def _style(self, mode):
        p = palette_for(mode)
        self.get_style_context().add_class("cv-prefs")
        css = Gtk.CssProvider()
        css.load_from_data(f"""
        .cv-prefs stack, .cv-prefs viewport, .cv-prefs scrolledwindow {{ background: {p.card_bg}; }}
        .cv-prefs stackswitcher button {{ padding: 0 4px; min-width: 32px; }}
        .cv-prefs stackswitcher button:checked {{ background: {p.accent_soft}; color: {p.accent}; border-color: {p.accent_line}; }}
        .cv-prefs spinbutton, .cv-prefs spinbutton entry, .cv-prefs entry {{ color: {p.text}; background: {p.input_bg}; min-height: 32px; }}
        .cv-prefs spinbutton {{ border: 1px solid {p.border}; box-shadow: none; border-radius: 8px; }}
        .cv-prefs spinbutton:disabled {{ opacity: 0.55; }}
        .cv-prefs spinbutton button {{ padding: 0 4px; min-width: 20px; min-height: 30px; border: none; }}
        .cv-prefs checkbutton check:checked {{ background: {p.accent}; color: {p.on_accent}; border-color: {p.accent_line}; }}
        .cv-prefs switch {{ background: {p.border}; border-color: {p.border}; }}
        .cv-prefs combobox button {{ padding: 0 6px; }}
        .cv-prefs switch:checked {{ background: {p.accent_line}; }}
        """.encode())
        screen = self.get_screen()
        Gtk.StyleContext.add_provider_for_screen(screen, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self.connect("destroy", lambda *_: Gtk.StyleContext.remove_provider_for_screen(screen, css))

    def _usage(self):
        try:
            data = self.store.usage()
            self.stats.set_text(f"{data['total']} 条历史  ·  {data['pinned']} 条固定  ·  {data['snippets']} 个片段\n"
                                f"数据库 {_size(data['db_bytes'])}  ·  {data['images']} 张图片 {_size(data['image_bytes'])}")
        except Exception:
            self.stats.set_text("暂时无法读取用量")

    def _page(self, name, title, heading):
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=6)
        self.page.set_margin_end(13)
        self.page.add(_caption(heading, "group"))
        scroll.add(self.page)
        self.pages.add_titled(scroll, name, title)

    def _row(self, text, widget):
        box = Gtk.Box(spacing=8)
        caption = _caption(text)
        caption.set_mnemonic_widget(widget)
        box.pack_start(caption, True, True, 0)
        widget.set_valign(Gtk.Align.CENTER)
        widget.get_accessible().set_name(text)
        box.pack_end(widget, False, False, 0)
        self.page.add(box)

    def _track(self, key, widget, read):
        self.fields[key] = widget
        self._readers[key] = read
        self._before[key] = read()

    def _toggle(self, key, text):
        switch = Gtk.Switch(active=self.config.get(key))
        self._row(text, switch)
        self._track(key, switch, switch.get_active)

    def _choices(self, key, text, items):
        combo = Gtk.ComboBoxText()
        for value, title in items:
            combo.append(value, title)
        combo.set_active_id(self.config.get(key) if key else "keep")
        self._row(text, combo)
        self._track(key or "pause", combo, combo.get_active_id)

    def _dimension(self, key, text):
        low, high = INT_RANGES[key]
        value = self.config.get(key)
        auto = Gtk.CheckButton(label="自动", active=not value)
        spin = Gtk.SpinButton.new_with_range(low, high, 10)
        spin.set_numeric(True)
        spin.set_value(value or (680 if key == "ui.width" else 760))
        spin.set_sensitive(bool(value))
        auto.connect("toggled", lambda button: spin.set_sensitive(not button.get_active()))
        box = Gtk.Box(spacing=5)
        box.add(auto)
        box.add(spin)
        self._row(text, box)
        self._track(key, spin, lambda: 0 if auto.get_active() else spin.get_value_as_int())

    def _spin(self, key, text, step=1):
        spin = Gtk.SpinButton.new_with_range(*INT_RANGES[key], step)
        spin.set_numeric(True)
        spin.set_value(self.config.get(key))
        self._row(text, spin)
        self._track(key, spin, spin.get_value_as_int)

    def _error(self, message):
        self.status.set_text(message)
        self.status.show()

    def _confirm(self, changes):
        warnings = []
        for key, label in (("history.retention_days", "保留天数"), ("history.image_quota_mb", "图片容量"),
                           ("history.max_items", "历史条数")):
            old = self.config.get(key)
            new = changes.get(key, 0)
            if new and (not old or new < old):
                warnings.append(f"{label}：{old or '不限'} → {new}")
        if not warnings:
            return True
        ask = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.WARNING,
                                text="收紧保留条件可能移除较早的历史")
        ask.format_secondary_text("\n".join(warnings) + "\n不会移除固定记录和片段。移除后不能撤销，建议先备份。")
        ask.add_button("取消", Gtk.ResponseType.CANCEL)
        ask.add_button("应用限制", Gtk.ResponseType.OK)
        ask.set_default_response(Gtk.ResponseType.CANCEL)
        try:
            return ask.run() == Gtk.ResponseType.OK
        finally:
            ask.destroy()

    def _response(self, _dialog, response):
        if response != Gtk.ResponseType.OK:
            self.destroy()
            return
        for widget in self.fields.values():
            if isinstance(widget, Gtk.SpinButton):
                widget.update()
        values = {key: fn() for key, fn in self._readers.items()}
        changes = {k: v for k, v in values.items() if v != self._before[k]}
        if "pause" in changes:
            changes["privacy.pause_until"] = pause_until(int(changes.pop("pause")))
        try:
            self.config.reload_if_changed()
            if self.config.load_error:
                raise ConfigError(self.config.load_error)
            if not self._confirm(changes):
                return
            if changes:
                self.config.set_many(changes)
                self._apply()
        except (ConfigError, OSError, ValueError) as exc:
            self._error(str(exc))
            return
        self.destroy()
