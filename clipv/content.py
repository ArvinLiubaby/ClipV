"""剪贴板内容的纯文本分类、检索和转换。不打开路径、链接或执行内容。"""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

LABELS = {"text": "文本", "link": "链接", "sql": "SQL", "json": "JSON",
          "path": "路径", "color": "颜色", "image": "图片"}
_TYPES = {name.casefold(): key for key, label in LABELS.items() for name in (key, label)}
_TYPES.update({"url": "link", "网址": "link", "图像": "image", "纯文本": "text",
               "文件路径": "path", "色值": "color"})
_SQL = re.compile(
    r"(?:select\s+(?:\d+\s*;?$|\S.*?\sfrom\s+\S)|insert\s+into\s+\S|"
    r"update\s+\S+\s+set\s+\S|delete\s+from\s+\S|"
    r"(?:create|alter|drop)\s+(?:table|view|index|database)\s+\S|"
    r"with\s+\w+\s+as\s*\(\s*select\s+\S)", re.I | re.S)


def _invalid_constant(value):
    raise ValueError("JSON 不支持 " + value)


def _parse_json(text):
    # 不将数值转为浮点数或大整数；验证后格式化只调整字符串外的空白。
    return json.loads(text, parse_int=str, parse_float=str, parse_constant=_invalid_constant)


def _is_link(value: str) -> bool:
    if re.search(r'[\s\x00-\x1f\x7f<>"\\]', value):
        return False
    try:
        url = urlsplit(value)
        host = url.hostname
        if not host or url.netloc.endswith(":") or url.port == 0:
            return False
        if ":" in host:  # urlsplit 已检查方括号内的 IPv6 地址
            return url.netloc.startswith("[")
        return all(re.fullmatch(r"[^\W_](?:[\w-]{0,61}[^\W_])?", part)
                   for part in host.rstrip(".").split("."))
    except ValueError:
        return False


def classify(text: str) -> str:
    """只按原文判断类型，不能用列表里截断的预览替代。"""
    value = text.strip()
    if not value:
        return "text"
    if value[:8].lower().startswith(("http://", "https://")):
        return "link" if _is_link(value) else "text"
    if value.startswith(("{", "[")) and value.endswith(("}", "]")):
        try:
            _parse_json(value)
            return "json"
        except (ValueError, RecursionError):
            return "text"
    if re.fullmatch(r"#(?:[a-fA-F0-9]{3,4}|[a-fA-F0-9]{6}|[a-fA-F0-9]{8})", value):
        return "color"
    if re.fullmatch(r"(?:/(?![/* ])|~/|\.\.?/|[a-zA-Z]:[\\/]|file://(?:localhost)?/)[^\x00-\x1f]+", value):
        return "path"
    if _SQL.match(value[:4096]):
        return "sql"
    return "text"


def query_terms(query: str):
    """拆分普通词和带前缀的限定词；空前缀值仍按字面查找。"""
    for token in query.casefold().split():
        field, _, value = token.partition(":")
        if field in ("app", "type") and value:
            yield field, value
        else:
            yield "", token


def matches(entry, query: str) -> bool:
    """不同关键词可分别命中不同字段，图片不暴露内部文件路径。"""
    if not query:
        return True
    image = entry.kind == "image"
    source = tuple((getattr(entry, key, None) or "").casefold()
                   for key in ("source_app", "source_class"))
    meta = source + tuple((getattr(entry, key, None) or "").casefold()
                          for key in ("title", "note", "group_name"))
    content = "图片 image" if image else None
    for field, value in query_terms(query):
        if field == "type":
            category = "image" if image else getattr(entry, "category", None) or classify(entry.content)
            if _TYPES.get(value) != category:
                return False
        elif field == "app":
            if not any(value in item for item in source):
                return False
        elif not any(value in item for item in meta):
            if content is None:
                content = entry.content.casefold()
            if value not in content:
                return False
    return True


_JSON_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[{}\[\],:]|[^\s{}\[\],:"]+')


def _format_json(text: str, pretty: bool) -> str:
    try:
        _parse_json(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON 格式错误：第 {exc.lineno} 行，第 {exc.colno} 列") from exc
    except RecursionError as exc:
        raise ValueError("JSON 嵌套过深") from exc
    parts = []
    depth = size = 0
    previous = ""
    for match in _JSON_TOKEN.finditer(text):
        token = match.group()
        if pretty:
            if token in ("}", "]"):
                depth -= 1
            if previous in ("{", "[", ",") or token in ("}", "]"):
                if previous + token not in ("{}", "[]"):
                    indent = "\n" + "  " * depth
                    size += len(indent)
                    if size > 4_000_000:
                        raise ValueError("JSON 展开后过大")
                    parts.append(indent)
            if token in ("{", "["):
                depth += 1
        parts.append(": " if pretty and token == ":" else token)
        previous = token
    return "".join(parts)


def transform(text: str, action: str) -> str:
    """转换编辑副本，失败抛出可直接显示的 ValueError。"""
    if action in ("json_pretty", "json_compact"):
        return _format_json(text, action == "json_pretty")
    if action == "trim":
        return text.strip()
    if action == "upper":
        return text.upper()
    if action == "lower":
        return text.lower()
    if action in ("remove_blank", "dedupe"):
        seen = set()
        result = []
        for line in text.splitlines(keepends=True):
            if action == "remove_blank":
                if not line.strip():
                    continue
            else:
                key = line.rstrip("\r\n")
                if key in seen:
                    continue
                seen.add(key)
            result.append(line)
        if result and not text.endswith(("\n", "\r")):
            result[-1] = result[-1].rstrip("\r\n")
        return "".join(result)
    raise ValueError("未知文本转换操作")
