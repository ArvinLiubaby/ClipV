"""配置管理：默认值、加载/校验/原子保存、点号键访问、快捷键语法解析。"""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from typing import Any, Dict, List, Optional, Tuple

VALID_THEMES = ("auto", "dark", "light")
VALID_DENSITIES = ("standard", "compact")

#: 默认配置。storage.path 为空表示使用 `default_db_path()`。
DEFAULTS: Dict[str, Any] = {
    "hotkey": {
        "toggle": "Super+V",          # 修饰键( Ctrl/Alt/Shift/Super ) + 单键
    },
    "history": {
        "max_items": 100,             # 非固定条目保留上限（F-10/F-14）
        "max_item_kb": 512,           # 单条内容上限，超限截断
        "retention_days": 0,          # 0 表示不过期
        "image_quota_mb": 0,          # 0 表示不限制图片占用
    },
    "paste": {
        "auto_paste": True,           # 确认后自动模拟粘贴（类似 Win+V）
        "delay_ms": 120,              # 隐藏面板后注入按键的延迟
    },
    "ignore": {
        "apps": ["keepassxc", "keepass", "bitwarden", "1password", "enpass"],
    },
    "storage": {
        "path": "",                   # 空 = 默认 ~/.local/share/clipv/history.db
    },
    "ui": {
        "theme": "auto",              # auto | dark | light
        "density": "standard",
        "width": 0,                   # 宽高单独设为 0 时自适应
        "height": 0,
        "collapse_pinned": False,
    },
    "privacy": {
        "skip_sensitive": False,
        "pause_until": 0,             # -1 手动恢复，0 正常，正值为截止时间戳（秒）
    },
    "daemon": {
        "poll_interval_ms": 100,      # 剪贴板轮询防抖
    },
}

_KNOWN_MODS = {"ctrl": "ctrl", "control": "ctrl", "alt": "alt",
               "shift": "shift", "super": "super", "meta": "super",
               "win": "super", "cmd": "super"}
_KEY_RE = re.compile(r"^(?:[a-z0-9]|f(?:[1-9]|1[0-9]|2[0-4]))$")


# ---------------------------------------------------------------- 路径

def _xdg_dir(env: str, default: str) -> str:
    value = os.environ.get(env, "")
    if not value or not value.startswith("/"):
        value = os.path.expanduser(default)
    return value


def config_dir() -> str:
    return os.path.join(_xdg_dir("XDG_CONFIG_HOME", "~/.config"), "clipv")


def data_dir() -> str:
    return os.path.join(_xdg_dir("XDG_DATA_HOME", "~/.local/share"), "clipv")


def state_dir() -> str:
    return os.path.join(_xdg_dir("XDG_STATE_HOME", "~/.local/state"), "clipv")


def config_path() -> str:
    return os.path.join(config_dir(), "config.json")


def default_db_path() -> str:
    return os.path.join(data_dir(), "history.db")


def log_path() -> str:
    return os.path.join(state_dir(), "clipv.log")


def socket_path() -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime and os.path.isdir(runtime):
        return os.path.join(runtime, "clipv.sock")
    return f"/tmp/clipv-{os.getuid()}.sock"


def ensure_dir(path: str, mode: int = 0o700) -> None:
    if not path:  # 相对文件名没有目录部分
        return
    path = os.fspath(path)
    images = os.path.join(data_dir(), "images")
    if path == images:
        ensure_dir(data_dir())
    os.makedirs(path, mode=mode, exist_ok=True)
    # 仅收紧应用私有目录；自定义数据库父目录、autostart 等可能由别的程序共用。
    if path in (config_dir(), data_dir(), state_dir(), images) and not os.path.islink(path):
        os.chmod(path, mode, follow_symlinks=False)


# ---------------------------------------------------------------- 快捷键

def parse_hotkey(hotkey: str) -> Tuple[List[str], str]:
    """解析快捷键字符串为 (修饰键列表, 主键)，如 'Super+Shift+V' → (['super','shift'],'v')。

    修饰键支持 Ctrl/Alt/Shift/Super（含别名 Control/Meta/Win/Cmd）；
    主键支持字母、数字、F1-F24。非法输入抛 ValueError。
    """
    parts = [p.strip().lower() for p in hotkey.split("+") if p.strip()]
    if len(parts) < 1:
        raise ValueError("快捷键不能为空")
    mods: List[str] = []
    key: Optional[str] = None
    for part in parts:
        if part in _KNOWN_MODS:
            mod = _KNOWN_MODS[part]
            if mod in mods:
                raise ValueError(f"修饰键重复：{part}")
            mods.append(mod)
        elif key is None and _KEY_RE.match(part):
            key = part
        else:
            raise ValueError(f"无法识别的按键：{part}（主键仅支持字母/数字/F1-F24）")
    if key is None:
        raise ValueError("缺少主键（如 Super+V 中的 V）")
    if not mods:
        raise ValueError("至少需要一个修饰键（Ctrl/Alt/Shift/Super）")
    return mods, key


def format_hotkey(mods: List[str], key: str) -> str:
    """规范显示形式，如 ['super'] + 'v' → 'Super+V'。"""
    order = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "super": "Super"}
    return "+".join([order[m] for m in mods] + [key.upper()])


# ---------------------------------------------------------------- 加载/保存

class ConfigError(Exception):
    pass


INT_RANGES = {
    "history.max_items": (1, 10000),
    "history.max_item_kb": (1, 10240),
    "history.retention_days": (0, 3650),
    "history.image_quota_mb": (0, 1048576),
    "paste.delay_ms": (0, 3000),
    "daemon.poll_interval_ms": (100, 5000),
    "privacy.pause_until": (-1, 253402300799),
    "ui.width": (360, 1440),
    "ui.height": (420, 1600),
}
_INVALID_TEXT = re.compile(r"[\x00\ud800-\udfff]")


def _valid_text(value: Any) -> bool:
    return isinstance(value, str) and not _INVALID_TEXT.search(value)


def _validate_value(key: str, value: Any) -> Any:
    """按键校验并归一化取值，失败抛 ConfigError。"""
    if not isinstance(key, str):
        raise ConfigError("配置项名称必须是字符串")
    if key == "hotkey.toggle":
        if not _valid_text(value):
            raise ConfigError("hotkey.toggle 必须是有效字符串")
        try:
            mods, main = parse_hotkey(value)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        return format_hotkey(mods, main)
    if key in INT_RANGES:
        low, high = INT_RANGES[key]
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if isinstance(value, str):
            try:
                value = int(value)
            except ValueError as exc:
                raise ConfigError(f"{key} 必须是整数") from exc
        auto = key in ("ui.width", "ui.height")
        if type(value) is not int or not (low <= value <= high or (auto and value == 0)):
            extra = "0 或 " if auto else ""
            raise ConfigError(f"{key} 应为 {extra}{low}-{high} 之间的整数")
        return value
    if key in ("paste.auto_paste", "ui.collapse_pinned", "privacy.skip_sensitive"):
        if isinstance(value, (bool, int)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            value = value.strip().lower()
            if value in ("false", "0", "no", "off"):
                return False
            if value in ("true", "1", "yes", "on"):
                return True
        raise ConfigError(f"{key} 应为 true 或 false")
    if key == "ignore.apps":
        if isinstance(value, str):
            value = [s for s in re.split(r"[,\s]+", value) if s]
        if not isinstance(value, list) or not all(_valid_text(s) for s in value):
            raise ConfigError("ignore.apps 应为字符串列表")
        return [s.strip().lower() for s in value if s.strip()]
    if key == "storage.path":
        if not _valid_text(value):
            raise ConfigError("storage.path 必须是有效字符串")
        return os.path.expanduser(value.strip())
    if key in ("ui.theme", "ui.density"):
        choices = VALID_THEMES if key == "ui.theme" else VALID_DENSITIES
        if value not in choices:
            raise ConfigError(f"{key} 应为 {'/'.join(choices)} 之一")
        return value
    raise ConfigError(f"未知配置项：{key}")


class Config:
    """运行期配置对象；loaded_mtime 记录最近一次读取的文件修改时间。"""

    def __init__(self, path: Optional[str] = None, data: Optional[Dict[str, Any]] = None):
        self.path = path or config_path()
        self.data = data if data is not None else copy.deepcopy(DEFAULTS)
        self.loaded_mtime: float = 0.0
        self.load_error: str = ""

    # ------------------------------------------------------ 取值
    def get(self, key: str) -> Any:
        node: Any = self.data
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                raise ConfigError(f"未知配置项：{key}")
            node = node[part]
        return node

    def db_path(self) -> str:
        custom = self.get("storage.path")
        if custom and not os.path.isabs(custom):
            raise ConfigError("存储位置是相对路径，请用 clipv config edit 指定原库的绝对路径")
        return custom or default_db_path()

    # ------------------------------------------------------ 文件
    @classmethod
    def load(cls, path: Optional[str] = None) -> "Config":
        """读取配置文件；文件不存在时用默认值并自动落盘一份。"""
        cfg = cls(path=path)
        try:
            cfg._read()
        except FileNotFoundError:
            try:
                cfg.save()
            except OSError as exc:
                cfg.load_error = f"无法创建默认配置：{exc}"
        return cfg

    def _read(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                self.loaded_mtime = os.fstat(fh.fileno()).st_mtime
                raw = json.load(fh)
            if not isinstance(raw, dict):
                raise ValueError("配置根节点必须是对象")
        except FileNotFoundError:
            raise
        except (OSError, ValueError, RecursionError) as exc:
            self.load_error = f"配置读取失败：{exc}"
            return

        # 旧版自动写入的 350ms 默认值仅在旧配置结构中迁移；不回写磁盘。
        old_daemon = raw.get("daemon")
        if ("privacy" not in raw and isinstance(old_daemon, dict)
                and old_daemon.get("poll_interval_ms") == 350):
            old_daemon["poll_interval_ms"] = DEFAULTS["daemon"]["poll_interval_ms"]
        # 保留扩展字段；仅用已通过校验的值覆盖各项默认值。
        errors = []
        for section, defaults in DEFAULTS.items():
            values = raw.get(section, {})
            if not isinstance(values, dict):
                errors.append(f"{section} 必须是对象")
                values = {}
            for name, default in defaults.items():
                key = f"{section}.{name}"
                try:
                    values[name] = _validate_value(key, values.get(name, default))
                except ConfigError as exc:
                    errors.append(f"{key}: {exc}")
                    values[name] = copy.deepcopy(default)
            raw[section] = values
        if raw["storage"]["path"] and not os.path.isabs(raw["storage"]["path"]):
            errors.append("storage.path 必须是绝对路径；请将原库完整路径写入配置后重启")
        self.data = raw
        self.load_error = "；".join(errors)

    def reload_if_changed(self) -> bool:
        """文件被外部修改时重新加载。返回是否发生重载。"""
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            return False
        if mtime == self.loaded_mtime:
            return False
        fresh = Config(self.path)
        try:
            fresh._read()
        except FileNotFoundError:  # 文件正被替换，不自动写入默认配置
            return False
        self.loaded_mtime = fresh.loaded_mtime
        self.load_error = fresh.load_error
        if fresh.load_error:
            return False
        self.data = fresh.data
        return True

    def save(self) -> None:
        directory = os.path.dirname(self.path) or "."
        ensure_dir(directory)
        tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                          prefix=".clipv-", delete=False)
        try:
            with tmp:
                json.dump(self.data, tmp, ensure_ascii=False, indent=2)
                tmp.write("\n")
                tmp.flush()
                os.fsync(tmp.fileno())
                mtime = os.fstat(tmp.fileno()).st_mtime
            os.replace(tmp.name, self.path)
        except BaseException:
            try:
                os.unlink(tmp.name)
            except FileNotFoundError:
                pass
            raise
        self.loaded_mtime = mtime
        self.load_error = ""

    def set(self, key: str, value: Any) -> Any:
        """校验并写入配置项（点号键），随后原子保存。返回归一化后的值。"""
        return self.set_many({key: value})[key]

    def set_many(self, values: Dict[str, Any]) -> Dict[str, Any]:
        """先校验全部变更，再一次性保存；失败时保留原配置。"""
        if self.load_error:
            raise ConfigError("配置文件有误，请先修复或备份后重置。原配置未覆盖。")
        normalized = {key: _validate_value(key, value) for key, value in values.items()}
        path = normalized.get("storage.path")
        if path and not os.path.isabs(path):
            raise ConfigError("请指定数据库的绝对路径")
        if not normalized:
            return {}
        previous = self.data
        updated = previous.copy()
        for key, value in normalized.items():
            section, name = key.split(".")
            updated[section] = {**updated.get(section, {}), name: value}
        self.data = updated
        try:
            self.save()
        except BaseException:
            self.data = previous
            raise
        return normalized
