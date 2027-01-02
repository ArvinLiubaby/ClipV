"""本地采集策略。只判断是否跳过；不记录、输出或上传命中的原文。"""
from __future__ import annotations

import re
import time


_SECRET = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----|"
    r"\b(?:gh[pousr]_|github_pat_|sk-(?:proj-)?)[a-zA-Z0-9_\-]{20,}|"
    r"\bBearer[ \t]+[a-zA-Z0-9._~+/=-]{12,}|"
    r"(?:^|[\s\"'&?{,;])(?:pass(?:word|wd)|api[_-]?key|access[_-]?token|secret|密码|口令)"
    r"[\"']?[ \t]{0,10}[:=：][ \t]{0,10}[\"']?[^\s\"'&,;]{4,}|"
    r"(?:验证码|一次性密码|动态码|verification code|\botp\b|\b2fa\b)"
    r"[^\d\n]{0,16}\d{4,8}(?!\d)|(?<!\d)\d{4,8}[^\d\n]{0,16}(?:验证码|verification code)",
    re.IGNORECASE)


def is_sensitive(text: str) -> bool:
    return bool(_SECRET.search(text))


def is_paused(config) -> bool:
    until = config.get("privacy.pause_until")
    return until == -1 or until > time.time()


def pause_label(config) -> str:
    until = config.get("privacy.pause_until")
    if until == -1:
        return "已暂停"
    if until > time.time():
        return time.strftime("暂停至 %H:%M", time.localtime(until))
    return "记录中"


def pause_until(minutes: int) -> int:
    if type(minutes) is not int or not -1 <= minutes <= 1440:
        raise ValueError("暂停时长应为 1–1440 分钟，-1 为持续暂停，0 为恢复")
    return minutes if minutes <= 0 else int(time.time()) + minutes * 60


def file_selection(text: str) -> str:
    """只有单个显式 file URI 属于文件；复制编辑器中的本地路径须保持纯文本。"""
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    if lines and lines[0] in ("copy", "cut"):
        lines = lines[1:]
    if len(lines) == 1 and lines[0].startswith("file://"):
        return lines[0]
    return ""
