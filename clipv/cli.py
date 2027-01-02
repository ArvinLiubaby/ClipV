"""命令行入口。

设计约束：本模块与子命令实现（list/clear/config/doctor 等）**不导入 GUI 库**，
保证 `clipv toggle` 在快捷键路径上的启动速度；需要 GUI 的命令在函数内
延迟导入 daemon 模块。
"""
from __future__ import annotations

import argparse
import ast
import getpass
import json
import tempfile
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

from . import __app_name__, __version__, config as cfg_mod, ipc, wlclip
from .config import Config, ConfigError
from .images import (IMAGE_KIND, gc_orphan_images, is_image_path, png_size,
                     save_image_bytes, save_image_file, save_png_bytes,
                     uri_to_path)
from .privacy import file_selection, is_paused, is_sensitive, pause_label, pause_until
from .store import open_store
from .util import relative_time, setup_logging, truncate_text

# ---------------------------------------------------------------- 工具

_STATE_KEYS_BACKUP = os.path.join(cfg_mod.state_dir(), "shortcut-backup.json")


def _pkg_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _clipv_command() -> str:
    """生成稳定的 clipv 启动命令（供 autostart / 快捷键绑定使用）。"""
    venv_script = os.path.join(os.path.dirname(sys.executable), "clipv")
    if os.path.isfile(venv_script):
        return venv_script
    found = shutil.which("clipv")
    if found:
        return found
    return f"env PYTHONPATH={_pkg_root()} {sys.executable} -m clipv"


_DAEMON_BG_ENV = "CLIPV_DAEMON_BG"  # 标记“后台重启”子进程，防止自我重启循环


def _daemon_env() -> Dict[str, str]:
    env = os.environ.copy()
    root = _pkg_root()
    if root not in env.get("PYTHONPATH", "").split(os.pathsep):
        env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    return env


def _spawn_daemon_process() -> None:
    """以全新解释器进程在后台启动守护进程。

    fork 之后继续初始化 GTK 在部分环境会死锁（fork 前已加载的 GLib
    状态被继承），因此后台化统一采用“重新 exec 一个进程”的方式。
    """
    env = _daemon_env()
    env[_DAEMON_BG_ENV] = "1"
    subprocess.Popen(
        [sys.executable, "-m", "clipv", "daemon"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True, env=env)


def _daemon_running() -> bool:
    return ipc.is_running()


def _start_daemon_background() -> bool:
    """拉起后台守护进程并等待 socket 就绪。"""
    _spawn_daemon_process()
    for _ in range(50):  # 最多等待 ~7.5 秒（GTK 冷启动通常 <1 秒，保守预留）
        time.sleep(0.15)
        if _daemon_running():
            return True
    return False


def _notify_daemon_reload() -> None:
    try:
        ipc.call({"cmd": "reload"}, timeout=2)
    except ipc.IpcError:
        pass


# ---------------------------------------------------------------- 子命令

def cmd_toggle(_args) -> int:
    try:
        resp = ipc.call({"cmd": "toggle"}, timeout=3)
        return 0 if resp.get("ok") else _fail(resp)
    except ipc.IpcNotRunning:
        pass
    if not _start_daemon_background():
        _err("守护进程启动失败，请运行 `clipv daemon` 查看错误")
        return 1
    resp = ipc.call({"cmd": "toggle"}, timeout=5)
    return 0 if resp.get("ok") else _fail(resp)


def cmd_list(args) -> int:
    config = Config.load()
    if config.load_error:
        raise ConfigError(config.load_error)
    store = open_store(config)
    try:
        if args.limit < 0:
            _err("条数不能为负数")
            return 1
        if args.query or getattr(args, "category", "all") != "all" or getattr(args, "days", 0):
            days = getattr(args, "days", 0)
            if not 0 <= days <= 3650:
                return _fail({"error": "时间范围应为 0–3650 天"})
            result = store.search_previews(args.query or "", getattr(args, "category", "all"),
                                           time.time() - days * 86400 if days else 0)
            matches = result[:args.limit] if args.limit else result
            entries = [item for r in matches if (item := store.get(r.id)) is not None]
        else:
            entries = store.list(limit=args.limit)
        if args.json:
            print(json.dumps([
                {"id": e.id, "kind": e.kind, "content": e.content,
                 "pinned": e.pinned, "captured_at": e.captured_at,
                 "source_app": e.source_app, "category": e.category, "title": e.title,
                 "group_name": e.group_name, "rank": e.rank, "note": e.note}
                for e in entries], ensure_ascii=False, indent=2))
            return 0
        if not entries:
            print("（无历史记录）")
            return 0
        for i, e in enumerate(entries, 1):
            pin = "★" if e.pinned else " "
            when = relative_time(e.captured_at)
            source = e.source_app or "未知"
            if e.kind == "image":
                size = png_size(e.content)
                preview = (f"[图片] {size[0]}×{size[1]}" if size else "[图片]")
            else:
                preview = e.content.replace("\n", " ").strip()
                if len(preview) > 60:
                    preview = preview[:60] + "…"
            print(f"{i:>4}  {pin}  {when:<10}  {source:<12}  {preview}")
    finally:
        store.close()
    return 0


def cmd_clear(args) -> int:
    cfg = Config.load()
    if cfg.load_error:
        raise ConfigError(cfg.load_error)
    if args.all and not args.yes:
        if sys.stdin.isatty():
            answer = input("将清空全部历史（含固定条目），确认？[y/N] ")
            if answer.strip().lower() not in ("y", "yes"):
                print("已取消")
                return 1
        else:
            _err("清空全部历史需要 --yes 确认（非交互环境）")
            return 1
    request = {"cmd": "clear", "all": bool(args.all)}
    try:
        resp = ipc.call(request, timeout=3)
        if resp.get("ok"):
            print(f"已清空 {resp.get('data', {}).get('removed', 0)} 条历史")
            return 0
        return _fail(resp)
    except ipc.IpcNotRunning:
        pass
    config = Config.load()
    if config.load_error:
        raise ConfigError(config.load_error)
    store = open_store(config)
    try:
        removed = store.clear_all() if args.all else store.clear_unpinned()
        gc_orphan_images(store)  # 清理不再被引用的图片文件
        print(f"已清空 {removed} 条历史")
    finally:
        store.close()
    return 0


def cmd_add(args) -> int:
    config = Config.load()
    if config.load_error or is_paused(config):
        return _fail({"error": "配置有误或记录已暂停，未添加"})
    max_bytes = config.get("history.max_item_kb") * 1024
    if args.text is not None:
        content = args.text
    else:
        raw = sys.stdin.buffer.read(max_bytes + 4)
        content = raw.decode("utf-8", errors="replace")
    content = truncate_text(content.rstrip("\n"), max_bytes)
    if config.get("privacy.skip_sensitive") and is_sensitive(content):
        return _fail({"error": "已跳过疑似敏感文本"})
    if not content.strip() or "\x00" in content:
        _err("内容为空或包含二进制数据，未添加")
        return 1
    try:
        resp = ipc.call({"cmd": "add", "content": content,
                         "source_app": "cli"}, timeout=3)
        return 0 if resp.get("ok") else _fail(resp)
    except ipc.IpcNotRunning:
        pass
    store = open_store(config)
    try:
        store.add(content, source_app="cli")
    finally:
        store.close()
    return 0


_INGEST_MAX_BYTES = wlclip.MAX_FETCH_BYTES   # 单次读取上限（文本+图片）


def _ingest_capture(mime: str, raw: bytes):
    """按 MIME 将一次 Wayland 剪贴板载荷转为 (kind, 内容或图片路径)。

    返回 None 表示不可识别（空内容/二进制乱码等），避免把坏数据写入历史：
    - 图片：image/png 原始字节直存；其余图片格式解码转 PNG；
    - 文本：若为图片文件路径/URI 则转存为图片条目，其余按文本记录。
    """
    if not raw:
        return None
    base = (mime or "").split(";", 1)[0].strip().lower()
    if base == "image/png" or (not base and raw.startswith(wlclip.PNG_SIGNATURE)):
        saved = save_png_bytes(raw)
        return (IMAGE_KIND, saved) if saved else None
    if wlclip.is_image_mime(mime):
        saved = save_image_bytes(raw)
        return (IMAGE_KIND, saved) if saved else None
    if base and not wlclip.is_text_mime(base):
        return None
    if b"\0" in raw:
        # 老版 wl-paste 无 MIME 时，GIF、BMP 等二进制也可能恰好是合法 UTF-8。
        saved = save_image_bytes(raw) if not base else None
        return (IMAGE_KIND, saved) if saved else None
    try:
        text = raw.decode("utf-8", errors="replace" if base else "strict")
    except UnicodeDecodeError:
        saved = save_image_bytes(raw)
        return (IMAGE_KIND, saved) if saved else None
    if not text.strip():
        return None
    uri = file_selection(text)
    path = uri_to_path(uri) if uri else None
    if path and is_image_path(path):
        saved = save_image_file(path)
        if saved:
            return IMAGE_KIND, saved
    return "text", text


def _submit_ingest(kind: str, content: str) -> None:
    """把采集结果提交给守护进程；守护进程未运行时直接写存储。"""
    config = None
    # 小文本交由守护进程按配置裁剪；大文本在序列化前截断，避免超大 IPC 请求。
    if kind == "text" and len(content) > 128 * 1024:
        config = Config.load()
        content = truncate_text(content, config.get("history.max_item_kb") * 1024)
    try:
        resp = ipc.call({"cmd": "add", "content": content, "kind": kind},
                        timeout=5)
    except ipc.IpcNotRunning:
        pass
    else:
        if not resp.get("ok"):
            raise ipc.IpcError("守护进程拒绝采集请求")
        return
    if config is None:
        config = Config.load()
        if kind == "text":
            content = truncate_text(content, config.get("history.max_item_kb") * 1024)
    config.reload_if_changed()
    if config.load_error or is_paused(config) or (
            kind == "text" and config.get("privacy.skip_sensitive") and is_sensitive(content)):
        return
    store = open_store(config)
    try:
        store.add(content, kind=kind)
    finally:
        store.close()


def cmd_ingest(_args) -> int:
    """隐藏命令：Wayland 下由 `wl-paste --watch` 逐次调用。

    wl-paste 在子进程环境提供 CLIPBOARD_TYPE（stdin 数据的 MIME）与
    CLIPBOARD_STATE（data / sensitive / nil）：
    - sensitive（KDE 密码管理器标记）与 nil（剪贴板被清空）直接跳过；
    - 若选区同时提供图片（如浏览器"复制图片"也带文本），优先补读图片；
    - 图片字节流走图片仓库（png 直存/其余转 png），文本走原逻辑。
    """
    state = os.environ.get("CLIPBOARD_STATE", "").strip().lower()
    mime = os.environ.get("CLIPBOARD_TYPE", "").strip()
    if state not in ("", "data") or wlclip.is_sensitive_mime(mime):
        return 0
    # 暂停期间必须在读取 stdin、补读、写 PNG 之前返回；损坏的配置不可降级为采集。
    policy = Config.load()
    if policy.load_error or is_paused(policy):
        return 0
    image = wlclip.is_image_mime(mime)
    types = [] if image and state else wlclip.list_types()
    if any(wlclip.is_sensitive_mime(t) for t in types):
        return 0

    image_mime = None if image else wlclip.preferred_image_mime(types)
    text = wlclip.is_text_mime(mime) if mime else (
        not types or any(wlclip.is_text_mime(t) for t in types))
    if not (image or image_mime or text):
        return 0
    try:
        raw = sys.stdin.buffer.read(_INGEST_MAX_BYTES + 1)
    except (OSError, ValueError):
        raw = b""
    if len(raw) > _INGEST_MAX_BYTES:
        if not wlclip.is_text_mime(mime):
            return 0  # 无 MIME 时也可能是图片，绝不把截断的字节交给图片仓库
        raw = raw[:_INGEST_MAX_BYTES]

    capture = None
    if not mime and raw.startswith(wlclip.PNG_SIGNATURE):
        mime = "image/png"  # 已有完整 PNG，不必重复拉取
    elif image_mime:
        data = wlclip.fetch(image_mime)
        if data:
            capture = _ingest_capture(image_mime, data)
        if not mime and not text:
            mime = "image/*"  # 只知道是图片；stdin 格式可能不同于首选格式
    if capture is None:
        capture = _ingest_capture(mime, raw)
    if capture is None:
        return 0
    kind, content = capture
    policy.reload_if_changed()
    if policy.load_error or is_paused(policy) or (
            kind == "text" and policy.get("privacy.skip_sensitive") and is_sensitive(content)):
        return 0
    try:
        _submit_ingest(kind, content)
    except Exception as exc:  # wl-paste --watch 子进程失败不应影响桌面
        _err(f"剪贴板内容记录失败：{exc}")
        return 1
    return 0


def cmd_daemon(args) -> int:
    if args.detached and not os.environ.get(_DAEMON_BG_ENV):
        _spawn_daemon_process()   # 重新 exec 一个全新进程提供后台化
        return 0
    setup_logging(log_file=cfg_mod.log_path(), verbose=args.verbose,
                  to_stderr=not args.detached
                  and not os.environ.get(_DAEMON_BG_ENV))
    from .daemon import run_daemon   # 延迟导入：需要 GTK
    return run_daemon(detached=args.detached, verbose=args.verbose)


def cmd_stop(_args) -> int:
    try:
        resp = ipc.call({"cmd": "quit"}, timeout=3)
        if resp.get("ok"):
            print("守护进程已停止")
            return 0
        return _fail(resp)
    except ipc.IpcNotRunning:
        print("守护进程未运行")
        return 0


def cmd_config(args) -> int:
    sub = args.config_command or "show"
    path = cfg_mod.config_path()
    if sub == "path":
        print(path)
        return 0
    if sub == "show":
        config = Config.load()
        print(json.dumps(config.data, ensure_ascii=False, indent=2))
        print(f"# 配置文件：{path}", file=sys.stderr)
        if config.load_error:
            print(f"# 警告：{config.load_error}", file=sys.stderr)
        return 0
    if sub == "edit":
        editor = os.environ.get("EDITOR") or shutil.which("nano") or "vi"
        Config.load()  # 确保文件存在
        rc = subprocess.call([editor, path])
        if rc == 0:
            _notify_daemon_reload()
        return rc
    if sub == "get":
        config = Config.load()
        try:
            value = config.get(args.key)
        except ConfigError as exc:
            _err(str(exc))
            return 1
        print(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
        return 0
    if sub == "set":
        config = Config.load()
        if config.load_error:
            raise ConfigError("配置有误，请先用 clipv config edit 修复；原文件未覆盖")
        value: Any = args.value
        try:
            value = json.loads(args.value)
        except (json.JSONDecodeError, ValueError):
            pass  # 按字符串处理
        try:
            normalized = config.set(args.key, value)
        except (ConfigError, ValueError) as exc:
            _err(str(exc))
            return 1
        print(f"{args.key} = "
              f"{normalized if isinstance(normalized, str) else json.dumps(normalized, ensure_ascii=False)}")
        if args.key == "storage.path":
            print("数据库位置将在下次启动时生效；切换前请备份，退出旧进程后再启动。")
        if args.key in ("history.retention_days", "history.image_quota_mb") and normalized:
            print("已启用本地历史清理策略，固定与片段除外。")
        _notify_daemon_reload()
        return 0
    if sub == "reset":
        config = Config.load()
        if os.path.isfile(path):
            with open(path, "rb") as src, tempfile.NamedTemporaryFile(
                    dir=os.path.dirname(path), prefix="config-before-reset-", suffix=".json", delete=False) as copy:
                shutil.copyfileobj(src, copy)
                copy.flush()
                os.fsync(copy.fileno())
                print(f"原配置已备份到 {copy.name}")
        config.load_error = ""
        config.data = json.loads(json.dumps(cfg_mod.DEFAULTS))
        config.save()
        print("配置已重置为默认值")
        _notify_daemon_reload()
        return 0
    _err(f"未知配置子命令：{sub}")
    return 1


# ---------------------------------------------------------------- autostart

def _autostart_path() -> str:
    return os.path.join(cfg_mod._xdg_dir("XDG_CONFIG_HOME", "~/.config"),
                        "autostart", "clipv.desktop")


def cmd_autostart(args) -> int:
    path = _autostart_path()
    if args.action == "enable":
        cfg_mod.ensure_dir(os.path.dirname(path))
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=ClipV 剪贴板历史\n"
            "Comment=ClipV 剪贴板历史守护进程（类似 Win+V）\n"
            f"Exec={_clipv_command()} daemon\n"
            "Icon=clipv\n"
            "Terminal=false\n"
            "StartupNotify=false\n"
            "X-GNOME-Autostart-enabled=true\n")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        print(f"已启用登录自启动：{path}")
        return 0
    if args.action == "disable":
        if os.path.exists(path):
            os.unlink(path)
            print("已禁用登录自启动")
        else:
            print("登录自启动未启用")
        return 0
    _err(f"未知操作：{args.action}")
    return 1


# ---------------------------------------------------------------- shortcut

def _gsettings_get(schema: str, key: str) -> Any:
    try:
        out = subprocess.run(["gsettings", "get", schema, key],
                             capture_output=True, text=True, timeout=5)
        if out.returncode != 0:
            return None
        text = out.stdout.strip()
        try:
            return ast.literal_eval(text)
        except (ValueError, SyntaxError):
            pass
        # gsettings 对空数组等会带 GVariant 类型注解输出，如 "@as []"
        if text.startswith("@") and " " in text:
            try:
                return ast.literal_eval(text.split(" ", 1)[1])
            except (ValueError, SyntaxError):
                pass
        return text.strip("'")
    except (OSError, subprocess.TimeoutExpired):
        return None


def _gsettings_set(schema: str, key: str, value: str) -> bool:
    try:
        out = subprocess.run(["gsettings", "set", schema, key, value],
                             capture_output=True, text=True, timeout=5)
        return out.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _hotkey_to_gsettings(hotkey: str) -> str:
    mods, key = cfg_mod.parse_hotkey(hotkey)
    order = [("<Super>", "super"), ("<Ctrl>", "ctrl"), ("<Alt>", "alt"),
             ("<Shift>", "shift")]
    key_name = key.upper() if len(key) > 1 else key
    return "".join(token for token, mod in order if mod in mods) + key_name


# ---------------------------------------------------------------- GNOME 快捷键

_GNOME_MEDIA_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys"
_GNOME_KEYBINDINGS_KEY = "custom-keybindings"
_GNOME_CUSTOM_ROOT = ("/org/gnome/settings-daemon/plugins/media-keys/"
                      "custom-keybindings/")


def _is_gnome_desktop(desktop: Optional[str] = None) -> bool:
    """是否 GNOME 系桌面（含 Ubuntu/Pop/Unity 等使用同一自定义快捷键 schema）。"""
    value = (desktop if desktop is not None
             else os.environ.get("XDG_CURRENT_DESKTOP", "")).lower()
    return any(name in value for name in ("gnome", "unity", "ubuntu", "pop"))


def _gvariant_str(value: str) -> str:
    """字符串转为 gsettings set 可接受的 GVariant 文本字面量。"""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _gnome_entry_schema(path: str) -> str:
    return ("org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:"
            f"{path}")


def _gnome_custom_list() -> List[str]:
    value = _gsettings_get(_GNOME_MEDIA_SCHEMA, _GNOME_KEYBINDINGS_KEY)
    if not isinstance(value, list) or not all(isinstance(p, str) and p for p in value):
        raise ConfigError("无法读取 GNOME 快捷键列表，已停止写入")
    return value


def _binding_matches(binding: Any, binding_text: str) -> bool:
    if isinstance(binding, (list, tuple)):
        return binding_text in binding
    return isinstance(binding, str) and binding_text == binding


def _reload_cinnamon_customs() -> bool:
    """触发 Cinnamon 重新加载自定义快捷键。

    Cinnamon 的 keybindingManager 只在 custom-list 变化时重建各条目的
    注册。只在有多个项目时交换次序，不把其他程序的绑定移出列表。
    """
    schema = "org.cinnamon.desktop.keybindings"
    custom_list = _gsettings_get(schema, "custom-list") or []
    if isinstance(custom_list, str):
        custom_list = [custom_list]
    if not custom_list:
        return True
    # 不清空整张桌面快捷键表。多条时通过变更顺序触发；只有一条时避免
    # 未成功写回导致绑定丢失，交给桌面自身的键变化监听和自主注册兜底。
    if not isinstance(custom_list, list) or len(custom_list) == 1:
        return True
    reordered = custom_list[1:] + custom_list[:1]
    if not _gsettings_set(schema, "custom-list", repr(reordered)):
        return False
    if _gsettings_get(schema, "custom-list") != reordered:
        return False  # 其他设置窗口同时修改，切勿覆盖
    return _gsettings_set(schema, "custom-list", repr(custom_list))


def de_binds_toggle(hotkey: str) -> bool:
    """检测桌面环境是否已把 hotkey 绑定到本工具的 toggle 命令。

    守护进程用它避免与桌面环境快捷键"双路径"重复触发：
    如 Cinnamon / GNOME 的 `clipv shortcut install` 已写入绑定，则不再
    自主抢占注册；Wayland 下也用于判断热键是否已由桌面接管。
    支持 Cinnamon 与 GNOME 系（GNOME/Ubuntu/Pop/Unity）；其他桌面返回 False。
    """
    if not shutil.which("gsettings"):
        return False
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    try:
        binding_text = _hotkey_to_gsettings(hotkey)
    except (ValueError, ConfigError):
        return False
    if "cinnamon" in desktop:
        schema = "org.cinnamon.desktop.keybindings"
        custom_list = _gsettings_get(schema, "custom-list") or []
        if isinstance(custom_list, str):
            custom_list = [custom_list]
        for idx in custom_list:
            schema_path = (f"org.cinnamon.desktop.keybindings.custom-keybinding:"
                           f"/org/cinnamon/desktop/keybindings/custom-keybindings/{idx}/")
            binding = _gsettings_get(schema_path, "binding")
            if not isinstance(binding, list) or binding_text not in binding:
                continue
            command = _gsettings_get(schema_path, "command")
            if isinstance(command, str) and "clipv" in command and "toggle" in command:
                return True
        return False
    if _is_gnome_desktop(desktop):
        try:
            paths = _gnome_custom_list()
        except ConfigError:
            return False
        for path in paths:
            schema_path = _gnome_entry_schema(path)
            binding = _gsettings_get(schema_path, "binding")
            if not _binding_matches(binding, binding_text):
                continue
            command = _gsettings_get(schema_path, "command")
            if isinstance(command, str) and "clipv" in command and "toggle" in command:
                return True
    return False


def _save_shortcut_backup(backup: Dict[str, Any]) -> bool:
    """重复安装或改键不覆盖第一次绑定前的状态。"""
    cfg_mod.ensure_dir(cfg_mod.state_dir())
    if os.path.exists(_STATE_KEYS_BACKUP):
        try:
            with open(_STATE_KEYS_BACKUP, encoding="utf-8") as fh:
                previous = json.load(fh)
        except (OSError, ValueError):
            previous = None
        if (isinstance(previous, dict) and previous.get("action") in ("created", "modified")
                and all(previous.get(k) == backup.get(k) for k in ("desktop", "idx", "path"))):
            return True
        _err("已有其他或损坏的快捷键备份，请先检查备份再绑定")
        return False
    with open(_STATE_KEYS_BACKUP, "x", encoding="utf-8") as fh:
        json.dump(backup, fh, ensure_ascii=False, indent=2)
    return True


def _shortcut_install_cinnamon(hotkey: str, command: str) -> int:
    schema = "org.cinnamon.desktop.keybindings"
    binding_text = _hotkey_to_gsettings(hotkey)
    custom_list = _gsettings_get(schema, "custom-list")
    if not isinstance(custom_list, list) or not all(isinstance(i, str) for i in custom_list):
        _err("无法读取 Cinnamon 快捷键列表，已停止写入")
        return 1

    def entry_path(idx: str) -> str:
        return (f"org.cinnamon.desktop.keybindings.custom-keybinding:"
                f"/org/cinnamon/desktop/keybindings/custom-keybindings/{idx}/")

    existing_same_command: Optional[str] = None
    existing_same_binding: Optional[str] = None
    for idx in custom_list:
        schema_path = entry_path(idx)
        cmd = _gsettings_get(schema_path, "command")
        binding = _gsettings_get(schema_path, "binding")
        if isinstance(cmd, str) and "clipv" in cmd and "toggle" in cmd:
            existing_same_command = idx
        if isinstance(binding, list) and binding_text in binding:
            existing_same_binding = idx

    if existing_same_binding and existing_same_binding != existing_same_command:
        _err("组合键已绑定其他命令，未覆盖。请先在系统设置中更改冲突的绑定。")
        return 1
    target_idx = existing_same_command
    if target_idx is None:
        used = {int(i.replace("custom", "")) for i in custom_list
                if i.startswith("custom") and i[6:].isdigit()}
        n = 0
        while n in used:
            n += 1
        target_idx = f"custom{n}"
        backup = {"desktop": "cinnamon", "action": "created", "idx": target_idx}
    else:
        backup = {
            "desktop": "cinnamon", "action": "modified", "idx": target_idx,
            "name": _gsettings_get(entry_path(target_idx), "name"),
            "binding": _gsettings_get(entry_path(target_idx), "binding"),
            "command": _gsettings_get(entry_path(target_idx), "command"),
        }
    if not _save_shortcut_backup(backup):
        return 1
    ok = (_gsettings_set(entry_path(target_idx), "name", "'ClipV 剪贴板历史'")
          and _gsettings_set(entry_path(target_idx), "binding", repr([binding_text]))
          and _gsettings_set(entry_path(target_idx), "command", _gvariant_str(f"{command} toggle")))
    if ok and backup["action"] == "created":
        ok = _gsettings_set(schema, "custom-list", repr(custom_list + [target_idx]))
    if not ok:
        _err("写入 Cinnamon 快捷键失败")
        return 1
    if not _reload_cinnamon_customs():
        print("提示：未能触发桌面环境重载快捷键，如未生效请注销后重新登录")
    print(f"已将 {hotkey} 绑定到 `clipv toggle`（原绑定已备份，可用 "
          f"`clipv shortcut remove` 还原）")
    return 0


def _shortcut_remove_cinnamon() -> int:
    try:
        with open(_STATE_KEYS_BACKUP, "r", encoding="utf-8") as fh:
            backup = json.load(fh)
    except (OSError, json.JSONDecodeError):
        _err("没有可还原的快捷键备份（仅支持还原本工具修改的绑定）")
        return 1
    if (not isinstance(backup, dict) or backup.get("desktop") != "cinnamon"
            or backup.get("action") not in ("created", "modified")
            or not isinstance(backup.get("idx"), str) or not backup["idx"]):
        _err("备份不属于当前桌面环境")
        return 1
    schema = "org.cinnamon.desktop.keybindings"
    entry = (f"org.cinnamon.desktop.keybindings.custom-keybinding:"
             f"/org/cinnamon/desktop/keybindings/custom-keybindings/"
             f"{backup['idx']}/")
    if backup.get("action") == "created":
        custom_list = _gsettings_get(schema, "custom-list")
        if not isinstance(custom_list, list):
            _err("无法读取 Cinnamon 快捷键列表，已保留备份")
            return 1
        new_list = [i for i in custom_list if i != backup["idx"]]
        ok = _gsettings_set(schema, "custom-list", repr(new_list))
    else:
        ok = (_gsettings_set(entry, "name", repr(backup.get("name") or ""))
              and _gsettings_set(entry, "binding", repr(backup.get("binding") or []))
              and _gsettings_set(entry, "command", repr(backup.get("command") or "")))
    if not ok or not _reload_cinnamon_customs():
        _err("还原失败，已保留快捷键备份")
        return 1
    os.unlink(_STATE_KEYS_BACKUP)
    print("快捷键绑定已还原")
    return 0


def _shortcut_install_gnome(hotkey: str, command: str) -> int:
    """把快捷键写入 GNOME 系桌面自定义快捷键（gsettings，Wayland 下同样生效）。"""
    binding_text = _hotkey_to_gsettings(hotkey)
    custom_list = _gnome_custom_list()

    existing_same_command: Optional[str] = None
    existing_same_binding: Optional[str] = None
    for path in custom_list:
        schema_path = _gnome_entry_schema(path)
        cmd = _gsettings_get(schema_path, "command")
        binding = _gsettings_get(schema_path, "binding")
        if isinstance(cmd, str) and "clipv" in cmd and "toggle" in cmd:
            existing_same_command = path
        if _binding_matches(binding, binding_text):
            existing_same_binding = path

    if existing_same_binding and existing_same_binding != existing_same_command:
        _err("组合键已绑定其他命令，未覆盖。请先在系统设置中更改冲突的绑定。")
        return 1
    target_path = existing_same_command
    if target_path is None:
        used = set()
        for path in custom_list:
            tail = path.rstrip("/").rsplit("/", 1)[-1]
            if tail.startswith("custom") and tail[6:].isdigit():
                used.add(int(tail[6:]))
        n = 0
        while n in used:
            n += 1
        target_path = f"{_GNOME_CUSTOM_ROOT}custom{n}/"
        backup = {"desktop": "gnome", "action": "created", "path": target_path}
    else:
        entry = _gnome_entry_schema(target_path)
        backup = {
            "desktop": "gnome", "action": "modified", "path": target_path,
            "name": _gsettings_get(entry, "name"),
            "binding": _gsettings_get(entry, "binding"),
            "command": _gsettings_get(entry, "command"),
        }
    if not _save_shortcut_backup(backup):
        return 1
    entry = _gnome_entry_schema(target_path)
    ok = (_gsettings_set(entry, "name", _gvariant_str("ClipV 剪贴板历史"))
          and _gsettings_set(entry, "binding", _gvariant_str(binding_text))
          and _gsettings_set(entry, "command",
                             _gvariant_str(f"{command} toggle")))
    if ok and backup["action"] == "created":
        ok = _gsettings_set(_GNOME_MEDIA_SCHEMA, _GNOME_KEYBINDINGS_KEY,
                            repr(custom_list + [target_path]))
    if not ok:
        _err("写入 GNOME 快捷键失败")
        return 1
    print(f"已将 {hotkey} 绑定到 `clipv toggle`（原绑定已备份，可用 "
          f"`clipv shortcut remove` 还原）")
    return 0


def _shortcut_remove_gnome() -> int:
    try:
        with open(_STATE_KEYS_BACKUP, "r", encoding="utf-8") as fh:
            backup = json.load(fh)
    except (OSError, json.JSONDecodeError):
        _err("没有可还原的快捷键备份（仅支持还原本工具修改的绑定）")
        return 1
    if (not isinstance(backup, dict) or backup.get("desktop") != "gnome"
            or backup.get("action") not in ("created", "modified")
            or not isinstance(backup.get("path"), str) or not backup["path"].startswith("/")):
        _err("备份不属于当前桌面环境")
        return 1
    path = backup.get("path", "")
    if backup.get("action") == "created":
        new_list = [p for p in _gnome_custom_list() if p != path]
        ok = _gsettings_set(_GNOME_MEDIA_SCHEMA, _GNOME_KEYBINDINGS_KEY,
                            repr(new_list))
    else:
        entry = _gnome_entry_schema(path)
        ok = all(_gsettings_set(entry, key, _gvariant_str(str(backup.get(key) or "")))
                 for key in ("name", "binding", "command"))
    if not ok:
        _err("还原失败，已保留快捷键备份")
        return 1
    os.unlink(_STATE_KEYS_BACKUP)
    print("快捷键绑定已还原")
    return 0


def cmd_shortcut(args) -> int:
    if args.action == "edit":
        # 打开图形化快捷键设置对话框（由守护进程弹出，与托盘菜单同一入口）
        try:
            resp = ipc.call({"cmd": "hotkey-dialog"}, timeout=5)
        except ipc.IpcNotRunning:
            if not _start_daemon_background():
                _err("守护进程启动失败，请运行 `clipv daemon` 查看错误")
                return 1
            try:
                resp = ipc.call({"cmd": "hotkey-dialog"}, timeout=5)
            except ipc.IpcNotRunning:
                _err("守护进程未运行")
                return 1
        if resp.get("ok"):
            print("已打开快捷键设置对话框，按下新的组合键后点「保存」即可")
            return 0
        return _fail(resp)
    hotkey = Config.load().get("hotkey.toggle")
    command = _clipv_command()
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    if args.action == "install":
        gsettings = shutil.which("gsettings")
        if gsettings and "cinnamon" in desktop:
            return _shortcut_install_cinnamon(hotkey, command)
        if gsettings and _is_gnome_desktop(desktop):
            return _shortcut_install_gnome(hotkey, command)
        print("未检测到可自动配置的桌面环境，请手动绑定：")
        print(f"  快捷键 {hotkey} → 命令 `{command} toggle`")
        print("  GNOME / Ubuntu：设置 → 键盘 → 自定义快捷键"
              "（或安装 gsettings 后重新运行本命令）")
        print("  KDE：系统设置 → 快捷键 → 自定义快捷键（命令处填上述命令）")
        print("  Sway/Hyprland：在配置里绑定 exec " + f"'{command} toggle'")
        return 1
    if args.action == "remove":
        try:
            with open(_STATE_KEYS_BACKUP, "r", encoding="utf-8") as fh:
                backup = json.load(fh)
        except (OSError, json.JSONDecodeError):
            backup = None
        if isinstance(backup, dict) and backup.get("desktop") == "gnome":
            return _shortcut_remove_gnome()
        if "cinnamon" in desktop:
            return _shortcut_remove_cinnamon()
        if _is_gnome_desktop(desktop):
            return _shortcut_remove_gnome()
        _err("当前桌面环境不支持自动还原，请手动删除自定义快捷键")
        return 1
    _err(f"未知操作：{args.action}")
    return 1


# ---------------------------------------------------------------- about

def cmd_about(_args) -> int:
    """打开关于对话框（与托盘菜单「关于 ClipV」同一入口）。"""
    try:
        resp = ipc.call({"cmd": "about-dialog"}, timeout=5)
    except ipc.IpcNotRunning:
        if not _start_daemon_background():
            _err("守护进程启动失败，请运行 `clipv daemon` 查看错误")
            return 1
        try:
            resp = ipc.call({"cmd": "about-dialog"}, timeout=5)
        except ipc.IpcNotRunning:
            _err("守护进程未运行")
            return 1
    if resp.get("ok"):
        print("已打开「关于」对话框")
        return 0
    return _fail(resp)


# ---------------------------------------------------------------- doctor

def _doctor_hotkey(daemon_ok: bool, session=None) -> None:
    config = Config.load()
    hotkey = config.get("hotkey.toggle")
    if daemon_ok:
        try:
            data = ipc.call({"cmd": "status"}, timeout=3).get("data", {})
            owner = data.get("hotkey_owner")
            if owner == "de":
                print(f"  ✓ 全局热键 {hotkey}：由桌面环境接管（`clipv shortcut install`）")
            elif owner == "self":
                print(f"  ✓ 全局热键 {hotkey}：守护进程已注册")
            elif owner == "conflict" or data.get("hotkey_conflict"):
                print(f"  ⚠ 全局热键 {hotkey}：注册失败（被其他程序占用）")
                print("    先解除冲突或换键，再按需运行 clipv shortcut install")
            elif owner == "de-unbound":
                print(f"  – 全局热键 {hotkey}：当前 Wayland 会话无法自主注册")
                print("    建议：clipv shortcut install（GNOME/Cinnamon 可自动绑定；"
                      "其他桌面请把 `clipv toggle` 绑到该组合）")
            else:
                print(f"  – 全局热键 {hotkey}：未注册")
            return
        except ipc.IpcError:
            pass
    # 守护进程未运行时做无副作用探测
    if session is not None and session.is_wayland:
        if de_binds_toggle(hotkey):
            print(f"  ✓ 全局热键 {hotkey}：桌面环境已绑定 `clipv toggle`")
        else:
            print(f"  – 全局热键 {hotkey}：Wayland 下需桌面环境绑定 `clipv toggle`")
            print("    可用 `clipv shortcut install` 自动配置（GNOME/Cinnamon），"
                  "或手动在系统设置绑定")
        return
    if (session is not None and not session.is_x11) \
            or not os.environ.get("DISPLAY"):
        print(f"  – 全局热键 {hotkey}：非 X11 会话，需桌面环境绑定 `clipv toggle`")
        return
    try:
        from .x11util import HotkeyConflict, X11, X11Unavailable
    except ImportError:
        print(f"  – 全局热键 {hotkey}：未安装 python-xlib，需桌面绑定 `clipv toggle`")
        return
    try:
        x = X11()
        try:
            x.grab_hotkey(hotkey)
            print(f"  ✓ 全局热键 {hotkey}：当前可自主注册")
        except HotkeyConflict:
            print(f"  ⚠ 全局热键 {hotkey}：已被占用（可能已被桌面环境绑定到本工具或其他程序）")
            print("    可用 `clipv shortcut install` 检查/重绑")
        finally:
            x.close()
    except X11Unavailable:
        print(f"  – 全局热键 {hotkey}：无法连接 X 服务器")
    except Exception as exc:  # Xlib 依赖缺失等
        print(f"  – 全局热键 {hotkey}：检查失败（{exc}）")


def cmd_doctor(_args) -> int:
    from .session import detect
    from .paste import describe_paste_methods

    config = Config.load()
    session = detect()
    print(f"{__app_name__} {__version__} 环境诊断")
    print("─" * 46)

    print(f"会话：{session.session_type}", end="")
    if session.desktop:
        print(f"（{session.desktop}）", end="")
    print()
    if session.display:
        print(f"  DISPLAY={session.display}", end="")
    if session.wayland_display:
        print(f"  WAYLAND_DISPLAY={session.wayland_display}", end="")
    print()

    running = _daemon_running()
    data = {}
    if running:
        try:
            data = ipc.call({"cmd": "status"}, timeout=3).get("data", {})
            print(f"守护进程：✓ 运行中（pid={data.get('pid', '?')}，"
                  f"面板{'显示' if data.get('panel_visible') else '隐藏'}）")
            if data.get("version") != __version__:
                print("  提示：常驻进程与当前命令版本不同，请退出旧进程后重新启动 ClipV。")
        except ipc.IpcError:
            print("守护进程：✓ 运行中")
    else:
        print("守护进程：– 未运行")

    print(f"配置：{cfg_mod.config_path()}"
          + (f"（⚠ {config.load_error}）" if config.load_error else "（✓）"))

    db_path = config.db_path()
    print("记录状态：" + (data.get("recording") or pause_label(config)))
    if data.get("db_path", db_path) != db_path:
        print("  注意：数据库路径已变更，需重启常驻进程才能切换。")
    if os.path.exists(db_path) and not config.load_error:
        mode = oct(os.stat(db_path).st_mode & 0o777)
        try:
            store = open_store(config)
            total, pinned = store.stats()
            store.close()
            print(f"存储：{db_path}（权限 {mode}，{total} 条 / {pinned} 固定）")
        except Exception as exc:
            print(f"存储：{db_path}（⚠ 读取失败：{exc}）")
    else:
        print(f"存储：{db_path}（尚未创建）")

    _doctor_hotkey(running, session)

    if session.is_x11:
        if running and data.get("watch_running"):
            print("剪贴板监听：✓ X11 GTK owner-change 信号已连接")
        else:
            print("剪贴板监听：X11 使用 GTK owner-change 信号（实际状态未确认）")
    elif session.is_wayland:
        if not session.has_tool("wl-paste"):
            print("剪贴板监听：✗ 未安装 wl-clipboard"
                  "（sudo apt install wl-clipboard）")
        elif data.get("watch_running") is True:
            print("剪贴板监听：✓ wl-paste --watch 进程运行中（文本 + 图片）")
        elif data.get("watch_running") is False and session.wl_data_control:
            print("剪贴板监听：⚠ 监听进程未运行，请检查合成器协议支持与守护进程日志")
        elif session.wl_data_control:
            print("剪贴板监听：wl-paste 探测通过，需启动守护进程确认后台监听")
        else:
            print("剪贴板监听：⚠ 探测未通过，检查 Wayland 连接及合成器的 data-control 支持")
    else:
        print("剪贴板监听：✗ 无图形会话")

    print("自动粘贴：")
    for name, ok, note in describe_paste_methods(session):
        mark = "✓" if ok else "–"
        print(f"  {mark} {name}：{note}")
    if not config.get("paste.auto_paste"):
        print("  （配置中 auto_paste=false，当前仅写回剪贴板）")

    print("运行环境：")
    print(f"  Python {sys.version.split()[0]}（{sys.executable}）")
    print(f"  clipv 命令：{_clipv_command()}")
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk  # noqa: F401
        print("  GTK3（PyGObject）：✓")
    except (ImportError, ValueError):
        print("  GTK3（PyGObject）：✗ 未安装（sudo apt install python3-gi gir1.2-gtk-3.0）")
    try:
        import Xlib  # noqa: F401
        print("  python-xlib：✓")
    except ImportError:
        print("  python-xlib：✗ 未安装（X11 热键/粘贴需要）")
    return 0


def cmd_control(args) -> int:
    if args.command == "settings":
        if not _daemon_running() and not _start_daemon_background():
            return _fail({"error": "无法启动图形会话"})
        reply = ipc.call({"cmd": "settings"})
        return 0 if reply.get("ok") else _fail(reply)
    minutes = args.minutes if args.command == "pause" else 0
    try:
        until = pause_until(minutes)
    except ValueError as exc:
        return _fail({"error": str(exc)})
    try:
        reply = ipc.call({"cmd": "pause", "minutes": minutes})
    except ipc.IpcNotRunning:
        config = Config.load()
        config.set("privacy.pause_until", until)
        print(pause_label(config))
        return 0
    if not reply.get("ok"):
        return _fail(reply)
    print(reply["data"])
    return 0


def cmd_data(args) -> int:
    if args.command == "usage":
        cfg = Config.load()
        if cfg.load_error:
            raise ConfigError(cfg.load_error)
        store = open_store(cfg)
        try:
            print(json.dumps(store.usage(), ensure_ascii=False, indent=2))
        finally:
            store.close()
        return 0
    from . import backup
    if not sys.stdin.isatty():
        return _fail({"error": "请在交互终端或设置中心输入备份口令，不从参数或管道读取"})
    try:
        password = getpass.getpass("备份口令：")
        path = os.path.abspath(os.path.expanduser(args.file))
        if args.command == "backup":
            config = Config.load()
            if config.load_error:
                raise ConfigError(config.load_error)
            if password != getpass.getpass("再次输入："):
                return _fail({"error": "两次口令不一致"})
            count = backup.create_backup(config.db_path(), path, password)
            print(f"已加密备份 {count} 条记录至 {path}")
        elif args.command == "verify":
            count = backup.verify_backup(path, password)
            print(f"校验通过：{count} 条记录")
        else:
            dest = os.path.abspath(os.path.expanduser(args.new_db))
            count = backup.restore_backup(path, dest, password)
            print(f"已恢复 {count} 条至 {dest}；原库未替换。切换前请退出 ClipV，修改 storage.path 后再启动。")
    except (backup.BackupError, EOFError, KeyboardInterrupt) as exc:
        return _fail({"error": str(exc) or "操作取消"})
    return 0


def cmd_version(_args) -> int:
    print(f"{__app_name__} {__version__}")
    return 0


# ---------------------------------------------------------------- 入口

def _err(message: str) -> None:
    print(f"错误：{message}", file=sys.stderr)


def _fail(resp: Dict[str, Any]) -> int:
    _err(str(resp.get("error", "未知错误")))
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clipv", description=f"{__app_name__} —— Linux 剪贴板历史管理工具")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("toggle", help="呼出/隐藏历史面板（默认命令）")

    p_list = sub.add_parser("list", help="列出历史记录")
    p_list.add_argument("-n", "--limit", type=int, default=0, help="最多显示条数")
    p_list.add_argument("-q", "--query", default=None, help="多个关键词，支持 app: 与 type:")
    p_list.add_argument("--category", default="all", choices=("all", "pinned", "snippets", "image",
                        "text", "link", "path", "color", "sql", "json"), help="类型或分组")
    p_list.add_argument("--days", type=int, default=0, help="近 N 天，默认全部")
    p_list.add_argument("--json", action="store_true", help="以 JSON 输出")

    p_clear = sub.add_parser("clear", help="清空非固定历史")
    p_clear.add_argument("--all", action="store_true", help="同时清空固定条目")
    p_clear.add_argument("-y", "--yes", action="store_true", help="跳过确认")

    p_add = sub.add_parser("add", help="新增一条历史（无参数时读取 stdin）")
    p_add.add_argument("text", nargs="?", default=None, help="文本内容")

    p_daemon = sub.add_parser("daemon", help="启动守护进程")
    p_daemon.add_argument("--detached", action="store_true", help="后台运行")
    p_daemon.add_argument("-v", "--verbose", action="store_true", help="调试日志")

    sub.add_parser("stop", help="停止守护进程")

    p_config = sub.add_parser("config", help="查看或修改配置")
    config_sub = p_config.add_subparsers(dest="config_command")
    config_sub.add_parser("show", help="显示当前配置")
    config_sub.add_parser("path", help="显示配置文件路径")
    config_sub.add_parser("edit", help="用编辑器打开配置文件")
    config_sub.add_parser("reset", help="重置为默认配置")
    p_cfg_get = config_sub.add_parser("get", help="读取配置项")
    p_cfg_get.add_argument("key")
    p_cfg_set = config_sub.add_parser("set", help="修改配置项")
    p_cfg_set.add_argument("key")
    p_cfg_set.add_argument("value")

    p_auto = sub.add_parser("autostart", help="登录自启动管理")
    p_auto.add_argument("action", choices=["enable", "disable"])

    p_short = sub.add_parser("shortcut", help="全局快捷键绑定管理")
    p_short.add_argument("action", choices=["install", "remove", "edit"])

    sub.add_parser("settings", help="打开设置与数据管理")
    pause = sub.add_parser("pause", help="暂停采集，默认 15 分钟，-1 持续暂停")
    pause.add_argument("minutes", nargs="?", type=int, default=15)
    sub.add_parser("resume", help="恢复采集")
    sub.add_parser("usage", help="查看当前历史库和图片用量")
    for name, title in (("backup", "加密备份历史与图片"), ("verify", "校验备份"),
                        ("restore", "恢复到新库，不替换原库")):
        operation = sub.add_parser(name, help=title)
        operation.add_argument("file", help="备份文件路径")
        if name == "restore":
            operation.add_argument("new_db", help="尚不存在的新数据库文件路径")
    sub.add_parser("about", help="打开关于对话框")

    sub.add_parser("doctor", help="环境与能力诊断")

    sub.add_parser("version", help="显示版本")

    sub.add_parser("_ingest")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command or "toggle"
    handlers = {
        "toggle": cmd_toggle,
        "list": cmd_list,
        "clear": cmd_clear,
        "add": cmd_add,
        "daemon": cmd_daemon,
        "stop": cmd_stop,
        "config": cmd_config,
        "autostart": cmd_autostart,
        "shortcut": cmd_shortcut,
        "about": cmd_about,
        "doctor": cmd_doctor,
        "version": cmd_version,
        "_ingest": cmd_ingest,
        "settings": cmd_control, "pause": cmd_control, "resume": cmd_control,
        "usage": cmd_data, "backup": cmd_data, "restore": cmd_data, "verify": cmd_data,
    }
    try:
        return handlers[command](args)
    except (ipc.IpcError, ConfigError, sqlite3.Error, OSError) as exc:
        _err(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
