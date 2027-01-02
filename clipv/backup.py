"""本地加密备份：只传输经过认证的记录和 PNG，不接收数据库、SQL 或文件路径。"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import sqlite3
import stat
import struct
import tempfile
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from . import images
from .config import ensure_dir
from .content import LABELS, classify
from .store import Store, content_hash

# 第 1 版：魔数、Argon2id 盐、secretstream 头、逐条带长度的密文、认证结束帧。
_MAGIC = b"ClipV\x00\x01"
_MAX_ROW = 16 * 1024 * 1024
_MAX_PNG = 64 * 1024 * 1024
_MAX_FILE = 4 * 1024 ** 3
_MAX_ROWS = 100_000
_FIELDS = ("id", "kind", "content", "pinned", "captured_at", "source_app", "source_class",
           "category", "title", "note", "group_name", "rank")
_SIDECARS = ("-wal", "-shm", "-journal")
_INVALID = "备份格式不正确、已损坏或口令错误"


class BackupError(Exception):
    """可直接展示给用户的错误，不含口令、条目正文或原始异常。"""


@contextmanager
def _operation(passphrase):
    if not isinstance(passphrase, str) or len(passphrase) < 8:
        raise BackupError("备份口令至少需要 8 个字符")
    try:
        from nacl import bindings, exceptions, pwhash
        if not hasattr(bindings, "crypto_secretstream_xchacha20poly1305_state"):
            raise ImportError
    except (ImportError, OSError):
        raise BackupError("请安装支持 secretstream 的 PyNaCl（python3-nacl）") from None
    try:
        yield bindings, pwhash.argon2id
    except exceptions.CryptoError:
        raise BackupError(_INVALID) from None
    except FileExistsError:
        raise BackupError("目标已存在，不能覆盖") from None
    except OSError:
        raise BackupError("文件读写失败，请检查目录、文件权限及磁盘空间") from None
    except sqlite3.Error:
        raise BackupError("数据库读写失败，请检查数据库格式与使用状态") from None
    except (ValueError, TypeError, OverflowError, RecursionError, struct.error):
        raise BackupError(_INVALID) from None


def _path(value):
    path = os.fspath(value)
    if not isinstance(path, str) or not os.path.isabs(path) or os.path.realpath(path) != path:
        raise BackupError("请选择不含符号链接或跳转的绝对路径")
    return path


def _new_target(path):
    if any(os.path.lexists(path + suffix) for suffix in ("",) + _SIDECARS):
        raise BackupError("目标或其数据库辅助文件已存在，不能覆盖")
    if path.endswith(_SIDECARS):
        raise BackupError("不能使用数据库辅助文件作为目标")


@contextmanager
def _reader(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise BackupError("文件类型不正确或超过大小限制")
        yield stream


class _Stream:
    def __init__(self, file, crypto, passphrase, *, writing=False):
        self.file = file
        self.api, kdf = crypto
        self.state = self.api.crypto_secretstream_xchacha20poly1305_state()
        if writing:
            salt = os.urandom(kdf.SALTBYTES)
        else:
            if file.read(len(_MAGIC)) != _MAGIC:
                raise BackupError(_INVALID)
            salt = self._read(kdf.SALTBYTES)
        # 固定 v1 参数，不允许输入文件指定资源开销。
        key = kdf.kdf(self.api.crypto_secretstream_xchacha20poly1305_KEYBYTES,
                      passphrase.encode(), salt, opslimit=2, memlimit=64 * 1024 * 1024)
        if writing:
            header = self.api.crypto_secretstream_xchacha20poly1305_init_push(self.state, key)
            file.write(_MAGIC + salt + header)
        else:
            header = self._read(self.api.crypto_secretstream_xchacha20poly1305_HEADERBYTES)
            self.api.crypto_secretstream_xchacha20poly1305_init_pull(self.state, header, key)

    def _read(self, size):
        data = self.file.read(size)
        if len(data) != size or self.file.tell() > _MAX_FILE:
            raise BackupError(_INVALID)
        return data

    def write(self, data, *, final=False):
        tag = (self.api.crypto_secretstream_xchacha20poly1305_TAG_FINAL if final else
               self.api.crypto_secretstream_xchacha20poly1305_TAG_MESSAGE)
        packet = self.api.crypto_secretstream_xchacha20poly1305_push(self.state, data, _MAGIC, tag)
        self.file.write(struct.pack(">I", len(packet)))
        self.file.write(packet)
        if self.file.tell() > _MAX_FILE:
            raise BackupError("备份超过 4 GiB 上限")

    def read(self, limit):
        size, = struct.unpack(">I", self._read(4))
        overhead = self.api.crypto_secretstream_xchacha20poly1305_ABYTES
        if not overhead <= size <= limit + overhead:
            raise BackupError(_INVALID)
        data, tag = self.api.crypto_secretstream_xchacha20poly1305_pull(
            self.state, self._read(size), _MAGIC)
        if tag == self.api.crypto_secretstream_xchacha20poly1305_TAG_FINAL:
            if self.file.read(1):
                raise BackupError(_INVALID)
            return data, True
        if tag != self.api.crypto_secretstream_xchacha20poly1305_TAG_MESSAGE:
            raise BackupError(_INVALID)
        return data, False


def _check_row(row, previous):
    if not isinstance(row, list) or len(row) != len(_FIELDS):
        raise BackupError(_INVALID)
    ident, kind, content, pin, captured, app, source, category, title, note, group, rank = row
    if (type(ident) is not int or not previous < ident < 2**63 - 1
            or kind not in ("text", "image") or type(pin) is not int or pin not in (0, 1)
            or type(captured) not in (int, float) or not math.isfinite(captured)
            or not 0 <= captured < 253402300800
            or type(rank) is not int or not -2**63 <= rank < 2**63
            or not isinstance(category, str) or category not in LABELS
            or (category == "image") != (kind == "image")):
        raise BackupError(_INVALID)
    # 旧版文本可能含有 NUL；JSON 与 SQLite 绑定参数均能无损往返。
    # 仅允许正文保留它，图片摘要和界面元数据继续使用严格校验。
    if not isinstance(content, str):
        raise BackupError(_INVALID)
    content.encode("utf-8")
    for value in (title, note, group, "" if app is None else app,
                  "" if source is None else source):
        if not isinstance(value, str) or "\x00" in value:
            raise BackupError(_INVALID)
        value.encode("utf-8")
    if kind == "image" and not re.fullmatch(r"[0-9a-f]{64}", content):
        raise BackupError(_INVALID)


def _check_png(raw, digest):
    if (hashlib.sha256(raw).hexdigest() != digest or not raw.startswith(images.PNG_SIGNATURE)
            or not raw.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82")):
        raise BackupError("PNG 图片内容或摘要不正确")
    try:
        from PIL import Image
    except ImportError:
        raise BackupError("校验 PNG 图片需要安装 Pillow（python3-pil）") from None
    try:
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
            if image.width * image.height > 32_000_000 or image.is_animated:
                raise ValueError
            image.verify()
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
            image.load()
    except Exception:
        raise BackupError("PNG 图片损坏、尺寸超限或不是静态图片") from None


def _managed_image(path, db):
    directory = images.images_dir(db)
    roots = (directory, os.path.dirname(directory))  # 2.4.0 及更早的图片直接位于 images/ 下。
    if not isinstance(path, str) or os.path.dirname(path) not in roots:
        raise BackupError("图片不属于 ClipV 管理目录")
    name = os.path.basename(path)
    if not re.fullmatch(r"[0-9a-f]{64}\.png", name):
        raise BackupError("图片文件名不正确")
    with _reader(_path(path), _MAX_PNG) as stream:
        if os.fstat(stream.fileno()).st_nlink != 1:
            raise BackupError("图片不允许使用硬链接")
        raw = stream.read(_MAX_PNG + 1)
    if len(raw) > _MAX_PNG:
        raise BackupError("PNG 图片超过 64 MiB 上限")
    _check_png(raw, name[:-4])
    return name[:-4], raw


def _snapshot(db, output):
    if not stat.S_ISREG(os.stat(db, follow_symlinks=False).st_mode):
        raise BackupError("请选择有效的数据库文件")
    for suffix in _SIDECARS:
        if os.path.islink(db + suffix):
            raise BackupError("数据库辅助文件不允许使用符号链接")
    with closing(sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='entries' "
                            "AND type='table' AND sql LIKE 'CREATE TABLE %'").fetchone():
            raise BackupError("缺少有效的 ClipV 记录表")
        columns = {col[1] for col in conn.execute("PRAGMA table_info(entries)")}
        if not set(_FIELDS[:7] + ("hash",)) <= columns:
            raise BackupError("不是有效的 ClipV 数据库")
        fields = [key if key in columns else ("0" if key == "rank" else "''") for key in _FIELDS]
        count = previous = 0
        for count, record in enumerate(conn.execute(
                f"SELECT {','.join(fields)}, hash FROM entries ORDER BY id"), 1):
            if count > _MAX_ROWS:
                raise BackupError("备份条目超过 10 万条上限")
            row = list(record[:-1])
            if not isinstance(row[2], str) or content_hash(row[2]) != record[-1]:
                raise BackupError("数据库记录内容与摘要不一致")
            raw = None
            if row[1] == "image":
                row[2], raw = _managed_image(row[2], db)
            if row[7] == "":
                row[7] = "image" if row[1] == "image" else classify(row[2])
            _check_row(row, previous)
            previous = row[0]
            data = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()
            if len(data) > _MAX_ROW:
                raise BackupError("单条记录编码后超过 16 MiB 上限")
            output.write(data)
            if raw is not None:
                output.write(raw)
        output.write(struct.pack(">I", count), final=True)
        return count


def create_backup(db_path: str, destination: str, passphrase: str) -> int:
    """在只读事务中导出一致快照，成功后才发布加密文件。"""
    with _operation(passphrase) as crypto:
        db, dest = _path(db_path), _path(destination)
        _new_target(dest)
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(dest)) as file:
            count = _snapshot(db, _Stream(file, crypto, passphrase, writing=True))
            file.flush()
            os.fsync(file.fileno())
            os.link(file.name, dest)
        return count


def _consume(source, crypto, passphrase, store=None, stage=None):
    with _reader(_path(source), _MAX_FILE) as file:
        stream = _Stream(file, crypto, passphrase)
        count = previous = 0
        while True:
            data, final = stream.read(_MAX_ROW)
            if final:
                if data != struct.pack(">I", count):
                    raise BackupError(_INVALID)
                return count
            if count >= _MAX_ROWS:
                raise BackupError(_INVALID)
            row = json.loads(data.decode("utf-8"))
            _check_row(row, previous)
            previous = row[0]
            if row[1] == "image":
                raw, final = stream.read(_MAX_PNG)
                if final:
                    raise BackupError(_INVALID)
                _check_png(raw, row[2])
                if store is not None:
                    row[2] = stage(row[2] + ".png", raw)
                del raw
            if store is not None:
                store.conn.execute(
                    f"INSERT INTO entries ({','.join(_FIELDS)}, hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (*row, content_hash(row[2])))
            count += 1


def verify_backup(source: str, passphrase: str) -> int:
    """完整验证流、记录、图片和结束标记，不写入磁盘。"""
    with _operation(passphrase) as crypto:
        return _consume(source, crypto, passphrase)


@contextmanager
def _owned_directory(path, *, temporary=False):
    # 私有目录按 FD 限定读写，回滚时只删除本次独占创建且身份未变的文件。
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent, name = os.path.split(path)
    parent_fd = os.open(parent, flags)
    try:
        if not temporary:
            os.mkdir(name, mode=0o700, dir_fd=parent_fd)
        directory = os.open(name, flags, dir_fd=parent_fd)
        owned = {}
        keep = False
        try:
            yield directory, owned
            keep = not temporary
        finally:
            if not keep:
                for filename, identity in owned.items():
                    with suppress(OSError):
                        current = os.stat(filename, dir_fd=directory, follow_symlinks=False)
                        if os.path.samestat(identity, current):
                            os.unlink(filename, dir_fd=directory)
                with suppress(OSError):
                    current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    if os.path.samestat(os.fstat(directory), current):
                        os.rmdir(name, dir_fd=parent_fd)
            os.close(directory)
    finally:
        os.close(parent_fd)


def _write_new(directory, owned, name, data):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as file:
        owned[name] = os.fstat(fd)
        file.write(data)
        os.fsync(fd)


def _publish(staged, dest, image_dir, directory, files):
    if len(files) == 1:  # 只有临时数据库，没有图片。
        _new_target(dest)
        os.link(staged, dest)
        return
    ensure_dir(os.path.dirname(image_dir))
    with _owned_directory(image_dir) as (target, created):
        for name, identity in files.items():
            if name == "history.db":
                continue
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as file:
                if not os.path.samestat(os.fstat(fd), identity):
                    raise BackupError("临时图片已被替换")
                raw = file.read(_MAX_PNG + 1)
            if hashlib.sha256(raw).hexdigest() + ".png" != name:
                raise BackupError("临时图片已损坏")
            _write_new(target, created, name, raw)
        _new_target(dest)
        os.link(staged, dest)


def restore_backup(source: str, destination_db: str, passphrase: str) -> int:
    """仅恢复到全新路径。使用内置 schema 和参数化写入，不执行归档内容。"""
    with _operation(passphrase) as crypto:
        dest = _path(destination_db)
        _new_target(dest)
        image_dir = _path(images.images_dir(dest))
        if os.path.lexists(image_dir):
            raise BackupError("目标数据库的图片目录已存在，请选择新库路径")
        tmp = tempfile.mkdtemp(dir=os.path.dirname(dest))
        with _owned_directory(tmp, temporary=True) as (directory, files):
            staged = os.path.join(tmp, "history.db")
            _write_new(directory, files, "history.db", b"")

            def stage(name, raw):
                if name not in files:
                    _write_new(directory, files, name, raw)
                return os.path.join(image_dir, name)

            with closing(Store(path=staged)) as store:
                # 私有临时库没有并发访问，关闭 WAL 让主文件可以单独发布。
                store.conn.execute("PRAGMA journal_mode=DELETE")
                with store.conn:
                    count = _consume(source, crypto, passphrase, store, stage)
            _publish(staged, dest, image_dir, directory, files)
        return count
