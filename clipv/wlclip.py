"""Wayland 剪贴板辅助（wl-clipboard / wl-paste）。

Wayland 下普通应用无法直接监听全局选区，ClipV 通过
`wl-paste --watch python -m clipv _ingest` 事件驱动采集：

- wl-paste 每次选区变化时执行 `_ingest`，并在子进程环境中提供
  `CLIPBOARD_STATE`（data / sensitive / nil）与 `CLIPBOARD_TYPE`（本次
  传入 stdin 数据的 MIME 类型）；
- 当 `wl-paste --watch` 按文本推断取到的不是图片、而选区同时提供图片
  （浏览器复制图片等）时，由本模块的 `list_types()` + `fetch()` 补读图片。

本模块顶层无 GUI 依赖（`_ingest` 快路径可导入）。
"""
from __future__ import annotations

import io
import logging
import select
import shutil
import subprocess
import time
from typing import List, Optional

log = logging.getLogger("clipv.wlclip")

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

#: 单次读取上限（防止异常大内容占满内存）
MAX_FETCH_BYTES = 64 * 1024 * 1024

_LIST_TIMEOUT = 2.0     # wl-paste --list-types 超时
_FETCH_TIMEOUT = 5.0    # wl-paste --type 读取超时

#: 图片 MIME 优先级：image/png 可原字节直存，最优先；svg 不解码为位图
IMAGE_MIME_PREF = ("image/png", "image/webp", "image/jpeg", "image/jpg",
                   "image/bmp", "image/tiff", "image/gif")


def wl_paste_path() -> Optional[str]:
    """返回 wl-paste 可执行文件路径；未安装返回 None。"""
    return shutil.which("wl-paste")


def _run(args: List[str], timeout: float, max_bytes: int) -> Optional[bytes]:
    """限量读取管道；等待输出和进程退出共用同一个截止时间。"""
    deadline = time.monotonic() + timeout
    try:
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, bufsize=0) as proc:
            try:
                out = io.BytesIO()
                poll = select.poll()
                poll.register(proc.stdout, select.POLLIN)
                while out.tell() <= max_bytes:
                    left = deadline - time.monotonic()
                    if left <= 0 or not poll.poll(left * 1000):
                        return None
                    chunk = proc.stdout.read(min(65536, max_bytes + 1 - out.tell()))
                    if not chunk:
                        if proc.wait(timeout=deadline - time.monotonic()) == 0:
                            return out.getvalue()
                        return None
                    out.write(chunk)
            finally:
                if proc.returncode is None:
                    proc.kill()  # 上下文退出时关闭管道并回收进程
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        log.debug("wl-paste 执行失败（%s）：%s", args[1], exc)
    return None


def list_types(wl_paste: Optional[str] = None) -> List[str]:
    """返回当前选区提供的 MIME 类型列表（小写）；失败返回 []。"""
    exe = wl_paste or wl_paste_path()
    if not exe:
        return []
    out = _run([exe, "--list-types"], _LIST_TIMEOUT, 64 * 1024)
    if out is None:
        return []
    return [line.strip().lower()
            for line in out.decode("utf-8", "replace").splitlines()
            if line.strip()]


def preferred_image_mime(types: List[str]) -> Optional[str]:
    """从选区提供的 MIME 列表中选最合适的图片类型；无图片返回 None。"""
    if not types:
        return None
    offered = {t.split(";", 1)[0].strip().lower() for t in types if t}
    for mime in IMAGE_MIME_PREF:
        if mime in offered:
            return mime
    for mime in sorted(offered):
        if mime.startswith("image/") and mime != "image/svg+xml":
            return mime
    return None


def fetch(mime: str, wl_paste: Optional[str] = None,
          max_bytes: int = MAX_FETCH_BYTES) -> Optional[bytes]:
    """按指定 MIME 读取当前选区内容；失败/超时/超限返回 None。"""
    exe = wl_paste or wl_paste_path()
    if not exe or not mime:
        return None
    base = mime.split(";", 1)[0].strip().lower()
    args = [exe, "--type", mime]
    if base.startswith("text/"):
        args.insert(1, "--no-newline")
    out = _run(args, _FETCH_TIMEOUT, max_bytes)
    return out if out is not None and len(out) <= max_bytes else None


def is_image_mime(mime: str) -> bool:
    base = (mime or "").split(";", 1)[0].strip().lower()
    return base.startswith("image/") and base != "image/svg+xml"


def is_text_mime(mime: str) -> bool:
    base = mime.split(";", 1)[0].strip().lower()
    return base.startswith("text/") or base in (
        "utf8_string", "string", "text", "compound_text", "application/json",
        "application/xml", "x-special/gnome-copied-files")


def is_sensitive_mime(mime: str) -> bool:
    """兼容未设置 CLIPBOARD_STATE 的旧版 wl-paste。"""
    return mime.split(";", 1)[0].strip().lower() in (
        "x-kde-passwordmanagerhint", "application/x-kde-passwordmanagerhint")
