"""主面板与对话框共用的 GTK3 色板、图标和控件样式。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, Gtk


@dataclass(frozen=True)
class Palette:
    card_top: str
    card_bg: str
    border: str
    divider: str
    text: str
    muted: str
    input_bg: str
    hover: str
    selected_bg: str
    accent: str
    accent_soft: str
    accent_line: str
    danger: str
    danger_soft: str
    blue: str
    blue_soft: str
    violet: str
    violet_soft: str
    on_accent: str


_DARK = Palette(
    card_top="#14242b", card_bg="#10181f", border="#30414b", divider="#27333c",
    text="#f0f6f7", muted="#a1b1bf", input_bg="#1b2731", hover="#1b2730",
    selected_bg="#15372f", accent="#5ce5aa", accent_soft="#1b4036",
    accent_line="#358967", danger="#ff988b", danger_soft="#482823",
    blue="#98c8ff", blue_soft="#1e3247", violet="#c3b5ff", violet_soft="#312c48",
    on_accent="#09291e")
_LIGHT = Palette(
    card_top="#f1fbf7", card_bg="#fdfefe", border="#ccdcd7", divider="#e2eae8",
    text="#172d33", muted="#536973", input_bg="#ffffff", hover="#edf4f5",
    selected_bg="#e0f6ec", accent="#087950", accent_soft="#d8f3e6",
    accent_line="#23825e", danger="#ad3732", danger_soft="#fce5e3",
    blue="#336daa", blue_soft="#e6f0fd", violet="#6952a9", violet_soft="#eeeafd",
    on_accent="#ffffff")


def resolve_theme(setting: str) -> str:
    if setting in ("dark", "light"):
        return setting
    settings = Gtk.Settings.get_default()
    if settings and (settings.get_property("gtk-application-prefer-dark-theme") or
                     "dark" in str(settings.get_property("gtk-theme-name")).lower()):
        return "dark"
    return "light"


def palette_for(theme: str) -> Palette:
    return _DARK if theme == "dark" else _LIGHT


def styled(widget, name):
    widget.get_style_context().add_class("cv-" + name)
    return widget


def symbol(name: str, size: int = 16) -> Gtk.Image:
    image = Gtk.Image.new_from_icon_name(name + "-symbolic", Gtk.IconSize.MENU)
    image.set_pixel_size(size)
    return image


def icon_button(name, tooltip, handler, style="action"):
    button = styled(Gtk.Button(), style)
    button.set_can_focus(False)
    button.set_relief(Gtk.ReliefStyle.NONE)
    button.set_image(symbol(name))
    button.set_tooltip_text(tooltip)
    button.get_accessible().set_name(tooltip)
    button.connect("clicked", handler)
    return button


def brand(size: int) -> Gtk.Image:
    # 源码模式和安装包共用打包图标；不要求开发者预安装图标主题。
    path = Path(__file__).resolve().parents[1] / "packaging/icons/clipv.svg"
    if path.is_file():
        try:
            pix = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), size, size, True)
            return Gtk.Image.new_from_pixbuf(pix)
        except Exception:
            pass
    theme = Gtk.IconTheme.get_default()
    icon = "clipv" if theme and theme.has_icon("clipv") else "edit-paste-symbolic"
    image = Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.DIALOG)
    image.set_pixel_size(size)
    return image


def apply_theme(window, theme: str) -> None:
    """选择器限定在 ClipV 窗口之内，避免污染托盘和宿主主题。"""
    screen = window.get_screen()
    if not screen:
        return
    provider = getattr(window, "_cv_provider", None)
    if provider is None:
        provider = window._cv_provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_screen(
            screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        window.connect("destroy", lambda *_: Gtk.StyleContext.remove_provider_for_screen(
            screen, provider))
    scope = "cv-root-" + theme
    ctx = window.get_style_context()
    for old in ("cv-root-light", "cv-root-dark"):
        ctx.remove_class(old)
    ctx.add_class(scope)
    p = palette_for(theme)
    rules = f"""
    window.ROOT, .ROOT label {{ color: {p.text}; text-shadow: none; }}
    window.ROOT.cv-panel, .ROOT viewport, .ROOT list, .ROOT scrolledwindow {{
        background: transparent; border: none; box-shadow: none;
    }}
    .ROOT button {{
        background: none; color: {p.muted}; border: 1px solid transparent;
        border-radius: 8px; box-shadow: none; text-shadow: none; -gtk-icon-shadow: none;
        min-width: 28px; min-height: 28px; padding: 0; outline-offset: -3px;
    }}
    .ROOT button label, .ROOT button image {{ color: inherit; }}
    .ROOT button:hover {{ color: {p.text}; background-color: {p.hover}; }}
    .ROOT button:active {{ background-color: {p.accent_soft}; color: {p.accent}; }}
    .ROOT button.cv-clear {{ padding: 0 6px; font-size: 12px; }}
    .ROOT button.cv-clear:disabled {{ opacity: 0.5; }}
    .ROOT button.cv-danger:hover, .ROOT button.cv-danger.cv-armed {{
        color: {p.danger}; background-color: {p.danger_soft};
    }}
    .ROOT .cv-brand {{ font-size: 21px; font-weight: 800; letter-spacing: -0.6px; }}
    .ROOT .cv-caption {{ color: {p.muted}; font-size: 13px; }}
    .ROOT separator {{ background: {p.divider}; min-height: 1px; min-width: 1px; }}
    .ROOT entry.cv-search {{
        background: {p.input_bg}; color: {p.text}; border: 1px solid {p.border};
        border-radius: 11px; min-height: 42px; padding: 0 14px;
        font-size: 15px; box-shadow: none; caret-color: {p.accent};
    }}
    .ROOT entry.cv-search:focus {{ border-color: {p.accent_line}; box-shadow: 0 0 0 2px {p.accent_soft}; }}
    .ROOT entry.cv-search selection, .ROOT label selection {{ background: {p.accent}; color: {p.on_accent}; }}
    .ROOT entry.cv-search image {{ color: {p.muted}; }}
    .ROOT entry.cv-search:focus image.left {{ color: {p.accent}; }}
    .ROOT button.cv-filter {{ font-size: 13px; padding: 0 9px; font-weight: 500; }}
    .ROOT button.cv-filter.cv-compact {{ min-width: 18px; padding: 0 4px; font-size: 12px; }}
    .ROOT button.cv-filter:checked {{ background: {p.accent_soft}; color: {p.accent}; font-weight: 700; }}
    .ROOT label.cv-count {{ color: {p.accent}; font-size: 12px; font-weight: 600;
        background: {p.accent_soft}; border-radius: 12px; padding: 2px 10px; }}
    .ROOT list row {{
        margin: 0; border: none; background: transparent; padding: 0; box-shadow: none;
    }}
    .ROOT row .cv-cell {{ padding: 0 11px; margin: 2px 0; border: 1px solid transparent; border-radius: 12px; }}
    .ROOT row:hover .cv-cell {{ background: {p.hover}; }}
    .ROOT row:selected .cv-cell {{ background: {p.selected_bg}; border-color: {p.accent_line}; box-shadow: inset 3px 0 {p.accent_line}; }}
    .ROOT row.cv-marked .cv-cell {{ background: {p.accent_soft}; border-color: {p.accent_line}; }}
    .ROOT .cv-code {{ color: {p.accent}; background: {p.accent_soft}; border-radius: 9px; }}
    .ROOT .cv-code-label {{ font-family: monospace; font-size: 14px; }}
    .ROOT button.cv-pause.cv-paused, .ROOT button.cv-batch-active {{ color: {p.accent}; background: {p.accent_soft}; }}
    .ROOT button.cv-fold {{ color: {p.muted}; padding: 0 5px; min-height: 23px; font-size: 12px; }}
    .ROOT button.cv-fold:hover {{ color: {p.accent}; }}
    .ROOT button.cv-mini {{ font-size: 12px; min-width: 20px; min-height: 25px; padding: 0 5px; }}
    .ROOT button.cv-choice {{ background: {p.accent_soft}; color: {p.accent}; }}
    .ROOT.cv-dense .cv-cell {{ margin: 1px 0; padding: 0 8px; }}
    .ROOT.cv-dense label.cv-preview {{ font-size: 14px; }}
    .ROOT.cv-dense label.cv-meta {{ font-size: 11px; }}
    .ROOT.cv-dense entry.cv-search {{ min-height: 36px; }}
    .ROOT label.cv-paused {{ color: {p.accent}; font-size: 12px; }}
    .ROOT label.cv-batch {{ color: {p.muted}; font-size: 12px; }}
    .ROOT .cv-text, .ROOT .cv-link, .ROOT .cv-photo {{ border-radius: 10px; }}
    .ROOT .cv-text {{ background: {p.blue_soft}; color: {p.blue}; }}
    .ROOT .cv-link {{ background: {p.violet_soft}; color: {p.violet}; }}
    .ROOT .cv-photo {{ background: {p.input_bg}; color: {p.accent}; }}
    .ROOT label.cv-preview {{ font-size: 15px; font-weight: 500; }}
    .ROOT label.cv-meta {{ color: {p.muted}; font-size: 12px; }}
    .ROOT row:selected label.cv-meta {{ color: {p.accent}; }}
    .ROOT row button:hover {{ background: {p.border}; color: {p.text}; }}
    .ROOT row button.cv-pinned, .ROOT row button.cv-action:hover {{ color: {p.accent}; }}
    .ROOT .cv-group {{ color: {p.muted}; font-size: 12px; font-weight: 600; }}
    .ROOT .cv-group-icon {{ color: {p.accent}; }}
    .ROOT label.cv-key {{
        background: {p.input_bg}; color: {p.text}; border: 1px solid {p.border};
        border-bottom-width: 2px; border-radius: 5px; padding: 1px 5px; font-size: 11px; font-weight: 600;
    }}
    .ROOT .cv-hint {{ color: {p.muted}; font-size: 12px; }}
    .ROOT .cv-status {{ color: {p.accent}; font-size: 13px; font-weight: 600; }}
    .ROOT .cv-status.cv-error {{ color: {p.danger}; }}
    .ROOT .cv-empty-icon {{ color: {p.accent}; background: {p.accent_soft}; border-radius: 18px; }}
    .ROOT .cv-heading {{ font-weight: 700; font-size: 17px; }}
    .ROOT button.cv-reset {{ padding: 2px 12px; font-size: 13px; color: {p.accent}; background: {p.accent_soft}; }}
    .ROOT scrollbar, .ROOT scrollbar trough {{ background: transparent; border: none; }}
    .ROOT scrollbar slider {{ background: {p.muted}; border: none; border-radius: 6px; min-width: 5px; margin: 2px; }}
    .ROOT scrollbar slider:hover {{ background: {p.accent}; }}
    .ROOT.cv-dialog, .ROOT.cv-dialog .dialog-vbox {{ background: {p.card_bg}; color: {p.text}; }}
    .ROOT label.cv-placeholder {{ font-size: 15px; color: {p.muted}; }}
    .ROOT row.cv-recent {{ box-shadow: 0 -1px {p.divider}; }}
    .ROOT label.cv-section-count {{ color: {p.muted}; font-size: 11px; }}
    .ROOT.cv-dialog button {{ font-size: 13px; min-height: 34px; padding: 0 13px; background: {p.input_bg}; border-color: {p.border}; color: {p.text}; }}
    .ROOT.cv-dialog button:hover {{ background: {p.hover}; border-color: {p.accent_line}; }}
    .ROOT.cv-dialog button:disabled {{ opacity: .52; }}
    .ROOT.cv-dialog entry {{ color: {p.text}; background: {p.input_bg}; border-color: {p.border}; caret-color: {p.accent}; }}
    .ROOT.cv-dialog entry:focus {{ border-color: {p.accent_line}; box-shadow: none; }}
    .ROOT.cv-dialog textview {{ border: 1px solid {p.border}; padding: 4px; border-radius: 7px; }}
    .ROOT.cv-dialog button.cv-primary {{ background: {p.accent}; border-color: {p.accent}; color: {p.on_accent}; font-weight: 700; }}
    .ROOT.cv-dialog button.cv-primary:hover {{ opacity: 0.88; }}
    .ROOT.cv-dialog button.link {{ background: transparent; border-color: transparent; padding: 0; color: {p.accent}; }}
    .ROOT .cv-key-area {{ background: {p.input_bg}; border: 1px solid {p.border}; border-radius: 12px; padding: 20px 12px; }}
    .ROOT label.cv-big-key {{ background: {p.accent_soft}; color: {p.accent}; font-size: 18px; font-weight: 700; border-radius: 8px; border: 1px solid {p.accent_line}; border-bottom-width: 3px; padding: 6px 13px; }}
    """
    provider.load_from_data(rules.replace(".ROOT", "." + scope).encode())
    window.queue_draw()


def dialog_area(dialog: Gtk.Dialog, theme: str) -> Gtk.Box:
    styled(dialog, "dialog")
    apply_theme(dialog, resolve_theme(theme))
    dialog.set_position(Gtk.WindowPosition.CENTER)
    dialog.set_resizable(False)
    dialog.set_keep_above(True)
    dialog.set_modal(True)
    dialog.set_border_width(14)
    area = dialog.get_content_area()
    area.set_spacing(12)
    for edge in (area.set_margin_top, area.set_margin_start, area.set_margin_end,
                 area.set_margin_bottom):
        edge(10)
    return area
