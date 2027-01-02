"""关于对话框：显示版本、许可与可点击的项目链接。"""
from __future__ import annotations

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

from . import __app_name__, __version__
from .appearance import brand, dialog_area, styled
from .tray import _resolve_icon_name

REPO_URL = "https://github.com/ArvinLiubaby/ClipV"


class AboutDialog(Gtk.Dialog):
    def __init__(self, theme: str = "auto") -> None:
        super().__init__(title=f"关于 {__app_name__}")
        self.set_icon_name(_resolve_icon_name())
        monitor = self.get_display().get_primary_monitor() or self.get_display().get_monitor(0)
        self.set_default_size(min(420, monitor.get_workarea().width - 20) if monitor else 420, -1)
        area = dialog_area(self, theme)
        area.set_spacing(7)
        area.add(brand(68))
        area.add(styled(Gtk.Label(label=__app_name__), "brand"))
        area.add(styled(Gtk.Label(label=f"版本 {__version__}"), "status"))
        description = Gtk.Label(label="Linux 剪贴板历史管理器")
        description.set_margin_top(8)
        area.add(description)
        area.add(styled(Gtk.Label(label="文本与图片  ·  本地存储  ·  离线可用"), "caption"))
        divider = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        divider.set_margin_top(10)
        area.add(divider)
        link = Gtk.LinkButton.new_with_label(REPO_URL, REPO_URL)
        link.set_tooltip_text("在浏览器中打开 GitHub 仓库")
        area.add(link)
        area.add(styled(Gtk.Label(label="MIT License · Copyright © 2026 arvin"), "meta"))
        styled(self.add_button("关闭", Gtk.ResponseType.CLOSE), "primary")
        self.set_default_response(Gtk.ResponseType.CLOSE)
        self.connect("response", lambda *_: self.destroy())
