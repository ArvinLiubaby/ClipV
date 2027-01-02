"""剪贴板图片存储：PNG 落盘（内容哈希去重）、尺寸解析、URI 识别、垃圾清理。

设计约束：模块顶层不导入 GUI 库（CLI 的快路径可能引入本模块），
需要 GdkPixbuf 的操作在函数内延迟导入。
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
import tempfile
import time
from typing import Optional, Tuple
from urllib.parse import unquote, urlparse

from .config import Config, config_path, data_dir, default_db_path, ensure_dir

log = logging.getLogger("clipv.images")

IMAGE_KIND = "image"
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff")
_MAX_SOURCE_BYTES = 20 * 1024 * 1024  # 单个源图片文件转存上限
_MAX_IMAGE_BYTES = 64 * 1024 * 1024   # 剪贴板图片字节流上限（Wayland 等）
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def images_dir(db_path: Optional[str] = None) -> str:
    """每库独占一个子目录；旧版直接写在 images/ 下的文件只读保留。"""
    if not db_path:
        # 仅查询路径时不创建默认配置。
        db_path = Config.load().db_path() if os.path.isfile(config_path()) else default_db_path()
    namespace = hashlib.sha256(os.fsencode(os.path.realpath(db_path))).hexdigest()
    return os.path.join(data_dir(), "images", namespace)


def _private_directory(directory: str) -> None:
    root = os.path.dirname(directory)
    if os.path.islink(root) or os.path.islink(directory):
        raise OSError("图片目录不能是符号链接")
    ensure_dir(root)
    ensure_dir(directory)
    os.chmod(directory, 0o700, follow_symlinks=False)


def is_image_path(path: str) -> bool:
    return bool(path) and path.lower().endswith(_IMAGE_EXTS)


def uri_to_path(text: str) -> Optional[str]:
    """把 file:// URI 或绝对路径文本转为本地路径（非法/不存在返回 None）。"""
    text = text.strip()
    if not text or "\n" in text:
        return None
    if text.startswith("file://"):
        parsed = urlparse(text)
        if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
            return None
        path = unquote(parsed.path)
    elif text.startswith("/"):
        path = text
    else:
        return None
    return path if os.path.isfile(path) else None


def png_size(path: str) -> Optional[Tuple[int, int]]:
    """解析 PNG 头（IHDR）返回 (宽, 高)；非 PNG 或损坏返回 None。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(24)
    except OSError:
        return None
    if (len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n"
            or head[12:16] != b"IHDR"):
        return None
    width = int.from_bytes(head[16:20], "big")
    height = int.from_bytes(head[20:24], "big")
    if width <= 0 or height <= 0:
        return None
    return width, height


def _encode_png(pixbuf) -> Optional[bytes]:
    try:
        ok, buf = pixbuf.save_to_bufferv("png", [], [])
    except Exception as exc:
        log.debug("PNG 编码失败：%s", exc)
        return None
    if not ok or buf is None:
        return None
    if isinstance(buf, (bytes, bytearray, memoryview)):
        return bytes(buf)
    try:  # PyGObject 的 GBytes（支持缓冲协议）
        return bytes(buf)
    except TypeError:
        try:
            return bytes(buf.get_data())
        except Exception:  # noqa: BLE001 - 防御不同 PyGObject 版本
            return None


def _store_png_bytes(raw: bytes, db_path: Optional[str]) -> Optional[str]:
    """按内容哈希把 PNG 字节落盘（去重）；返回文件路径，失败返回 None。"""
    digest = hashlib.sha256(raw).hexdigest()
    directory = images_dir(db_path)
    path = os.path.join(directory, f"{digest}.png")
    tmp = None
    try:
        _private_directory(directory)
        if os.path.isfile(path) and not os.path.islink(path) and os.path.getsize(path) == len(raw):
            os.chmod(path, 0o600, follow_symlinks=False)
            # 下一次 GC 可能恰好发生在写文件与 IPC 入库之间。
            os.utime(path, follow_symlinks=False)
            return path
        # 同目录原子替换，不让读取线程看到半张图片或错误的权限。
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".capture-", delete=False) as fh:
            tmp = fh.name
            fh.write(raw)
        os.replace(tmp, path)
        tmp = None
    except OSError as exc:
        log.warning("写入图片失败：%s", exc)
        return None
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    log.debug("图片已存储（%d 字节）：%s", len(raw), path)
    return path


def save_png_bytes(raw: bytes, db_path: Optional[str] = None) -> Optional[str]:
    """原始 PNG 字节直接落盘（内容哈希去重，免解码重编码）。

    非 PNG 签名或写入失败返回 None。
    """
    if not raw or len(raw) > _MAX_IMAGE_BYTES or not raw.startswith(PNG_SIGNATURE):
        return None
    return _store_png_bytes(raw, db_path)


def save_pixbuf_as_png(pixbuf, db_path: Optional[str] = None) -> Optional[str]:
    """把 GdkPixbuf 编码为 PNG 并存入图片目录（按内容哈希去重）。

    返回文件路径；编码/写入失败返回 None。
    """
    raw = _encode_png(pixbuf)
    if not raw:
        return None
    return _store_png_bytes(raw, db_path)


def save_image_bytes(raw: bytes, db_path: Optional[str] = None) -> Optional[str]:
    """把任意图片格式的字节流存入图片目录（PNG 原始字节直存，其余转 PNG）。

    用于 Wayland 剪贴板（wl-paste 按 MIME 提供图片字节流）。
    解码失败/超限返回 None；PNG 路径无 GUI 依赖，其余格式延迟导入 GdkPixbuf。
    """
    if not raw or len(raw) > _MAX_IMAGE_BYTES:
        return None
    if raw.startswith(PNG_SIGNATURE):
        return _store_png_bytes(raw, db_path)
    try:
        import gi
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf
        loader = GdkPixbuf.PixbufLoader()
        loader.write(raw)
        loader.close()
        pixbuf = loader.get_pixbuf()
    except Exception as exc:
        log.debug("图片字节解码失败：%s", exc)
        return None
    if pixbuf is None:
        return None
    return save_pixbuf_as_png(pixbuf, db_path)


def save_image_file(path: str, db_path: Optional[str] = None) -> Optional[str]:
    """读取本地图片文件并转存为 PNG（覆盖"复制图片文件"的场景）。"""
    try:
        if os.path.getsize(path) > _MAX_SOURCE_BYTES:
            log.info("图片文件过大（>%dMB），跳过转存：%s",
                     _MAX_SOURCE_BYTES // (1024 * 1024), path)
            return None
    except OSError:
        return None
    pixbuf = load_pixbuf(path)
    if pixbuf is None:
        return None
    return save_pixbuf_as_png(pixbuf, db_path)


def load_pixbuf(path: str, max_edge: int = 0):
    """加载图片为 GdkPixbuf；max_edge > 0 时等比缩放到该边长内。

    加载失败（文件缺失/损坏/无 GdkPixbuf）返回 None。
    """
    try:
        import gi
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf
    except (ImportError, ValueError):
        return None
    try:
        if max_edge > 0:
            return GdkPixbuf.Pixbuf.new_from_file_at_scale(
                path, max_edge, max_edge, True)
        return GdkPixbuf.Pixbuf.new_from_file(path)
    except Exception as exc:
        log.debug("加载图片失败（%s）：%s", path, exc)
        return None


def _open_namespace(directory: str) -> int:
    root, namespace = os.path.split(directory)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(root, flags)
    try:
        return os.open(namespace, flags, dir_fd=root_fd)
    finally:
        os.close(root_fd)


def local_image_path(path: str, db_path: str) -> str:
    """跨库只复制经校验的托管文件，旧共享目录和外部路径保持原样。"""
    directory, name = os.path.split(os.path.abspath(path))
    if not re.fullmatch(r"[0-9a-f]{64}\.png", name):
        return path
    root, namespace = os.path.split(directory)
    if (root != os.path.join(data_dir(), "images") or not re.fullmatch(r"[0-9a-f]{64}", namespace)
            or directory == images_dir(db_path)):
        return path
    fd = _open_namespace(directory)
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_IMAGE_BYTES:
                raise ValueError("跨库图片不是有效的托管文件")
            raw = file.read(_MAX_IMAGE_BYTES + 1)
    finally:
        os.close(fd)
    if not raw.startswith(PNG_SIGNATURE) or hashlib.sha256(raw).hexdigest() != name[:-4]:
        raise ValueError("跨库图片内容与文件名不一致")
    saved = save_png_bytes(raw, db_path)
    if saved is None:
        raise OSError("无法复制图片到当前数据库")
    return saved


def gc_orphan_images(store, *, grace_seconds: float = 0) -> int:
    """仅清理本库独占目录中的孤儿 PNG，绝不遍历旧共享目录或其他库。"""
    if not getattr(store, "path", None) or store.path == ":memory:":
        return 0
    directory = images_dir(getattr(store, "real_path", store.path))
    try:
        directory_fd = _open_namespace(directory)
    except OSError:
        return 0
    removed = 0
    try:
        cutoff = time.time() - grace_seconds
        referenced = {os.path.abspath(p) for p in store.image_paths()}
        with os.scandir(directory_fd) as files:
            for item in files:
                if not re.fullmatch(r"[0-9a-f]{64}\.png", item.name):
                    continue
                if os.path.join(directory, item.name) in referenced:
                    continue
                try:
                    if not item.is_file(follow_symlinks=False):
                        continue
                    if grace_seconds and item.stat(follow_symlinks=False).st_mtime >= cutoff:
                        continue
                    os.unlink(item.name, dir_fd=directory_fd)
                    removed += 1
                except OSError:
                    pass
    finally:
        os.close(directory_fd)
    if removed:
        log.info("已清理 %d 个未引用的图片文件", removed)
    return removed
