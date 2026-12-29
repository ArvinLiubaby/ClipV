"""历史记录存储：SQLite（WAL），支持去重置顶、固定、容量清理。"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from dataclasses import dataclass
from typing import List, Optional, Tuple

from .config import Config, default_db_path, ensure_dir

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT    NOT NULL DEFAULT 'text',
    content      TEXT    NOT NULL,
    hash         TEXT    NOT NULL,
    pinned       INTEGER NOT NULL DEFAULT 0,
    captured_at  REAL    NOT NULL,
    source_app   TEXT,
    source_class TEXT
);
CREATE INDEX IF NOT EXISTS idx_entries_order ON entries(pinned DESC, captured_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_entries_hash ON entries(hash);
"""


@dataclass
class Entry:
    id: int
    kind: str
    content: str
    pinned: bool
    captured_at: float
    source_app: Optional[str]
    source_class: Optional[str]

    @staticmethod
    def from_row(row: sqlite3.Row) -> "Entry":
        return Entry(
            id=row["id"], kind=row["kind"], content=row["content"],
            pinned=bool(row["pinned"]), captured_at=row["captured_at"],
            source_app=row["source_app"], source_class=row["source_class"])


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def search_text(entry: Entry) -> str:
    """条目参与搜索匹配的文本（已 casefold）。

    图片条目的 content 为文件路径，用"图片/image"作为可搜索别名。
    """
    if entry.kind == "image":
        return "图片 image"
    return entry.content.casefold()


def _sql_match(kind: str, content: str, query: str) -> bool:
    """SQLite 自定义函数：与 search_text 完全一致的匹配语义。

    在 SQL 侧对完整内容匹配，列表查询只需取回截断预览，
    避免把全部条目全文加载进内存。
    """
    if kind == "image":
        return query in "图片 image"
    # 仅中文、数字等无大小写且已命中的内容不再构造第二份全文。
    if query.islower():
        return query in content.casefold()
    return query in content or query in content.casefold()


#: 列表预览取回的最大字符数（预览行 200 字符 + tooltip 800 字符足够）
PREVIEW_CHARS = 800


class Store:
    def __init__(self, path: Optional[str] = None, max_items: int = 100):
        self.path = path or default_db_path()
        self.max_items = max_items
        ensure_dir(os.path.dirname(os.path.abspath(self.path)))
        # 在 SQLite 创建 WAL/SHM 之前限定权限，二者将继承主文件模式。
        if self.path != ":memory:":
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                if os.fstat(fd).st_mode & 0o077:
                    os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        self.conn = sqlite3.connect(self.path, timeout=3.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.create_function("clipv_match", 3, _sql_match,
                                  deterministic=True)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=3000")
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def revision(self) -> Tuple[int, int]:
        """本连接写入和其他连接提交都会使面板的预览缓存失效。"""
        return self.conn.total_changes, self.conn.execute("PRAGMA data_version").fetchone()[0]

    # ------------------------------------------------------------ 写入
    def add(self, content: str, source_app: Optional[str] = None,
            source_class: Optional[str] = None, kind: str = "text"
            ) -> Tuple[Entry, str]:
        """新增历史。同一内容（全局哈希去重，F-03）已存在时移动到顶部。

        返回 (entry, action)，action 为 'created' 或 'promoted'。
        """
        digest = content_hash(content)
        # Python sqlite3 的默认隐式事务从第一次写入而非 SELECT 开始。
        # 先拿写锁，避免 CLI 与守护进程同时把同一条目判为新内容。
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            rows = self.conn.execute(
                "SELECT id, pinned FROM entries WHERE hash = ? AND kind = ?"
                " ORDER BY pinned DESC, id DESC", (digest, kind)).fetchall()
            if rows:
                entry_id, pinned = rows[0]
                # 不改 id：列表选择和固定状态不随重复复制丢失；兼容旧库重复行。
                if len(rows) > 1:
                    self.conn.executemany("DELETE FROM entries WHERE id = ?",
                                          ((r[0],) for r in rows[1:]))
                self.conn.execute(
                    "UPDATE entries SET captured_at=?, source_app=?, source_class=?"
                    " WHERE id=?", (now, source_app, source_class, entry_id))
                action = "promoted"
            else:
                cur = self.conn.execute(
                    "INSERT INTO entries(kind, content, hash, captured_at,"
                    " source_app, source_class) VALUES(?,?,?,?,?,?)",
                    (kind, content, digest, now, source_app, source_class))
                entry_id, pinned = cur.lastrowid, False
                action = "created"
            self._prune()
        return Entry(entry_id, kind, content, bool(pinned), now, source_app, source_class), action

    def _prune(self) -> int:
        """仅清理非固定条目，保留最近 max_items 条（F-10/F-14）。"""
        cur = self.conn.execute(
            "DELETE FROM entries WHERE id IN "
            "(SELECT id FROM entries WHERE pinned = 0 "
            "ORDER BY captured_at DESC, id DESC LIMIT -1 OFFSET ?)",
            (self.max_items,))
        return cur.rowcount

    def set_pinned(self, entry_id: int, pinned: bool) -> bool:
        with self.conn:
            cur = self.conn.execute(
                "UPDATE entries SET pinned = ? WHERE id = ?",
                (1 if pinned else 0, entry_id))
            if cur.rowcount and not pinned:
                self._prune()
        return bool(cur.rowcount)

    def delete(self, entry_id: int) -> bool:
        with self.conn:
            cur = self.conn.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
        return bool(cur.rowcount)

    def clear_unpinned(self) -> int:
        with self.conn:
            cur = self.conn.execute("DELETE FROM entries WHERE pinned = 0")
        return cur.rowcount

    def clear_all(self) -> int:
        with self.conn:
            cur = self.conn.execute("DELETE FROM entries")
        return cur.rowcount

    # ------------------------------------------------------------ 读取
    def get(self, entry_id: int) -> Optional[Entry]:
        row = self.conn.execute(
            "SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
        return Entry.from_row(row) if row else None

    def list(self, query: Optional[str] = None, limit: int = 0) -> List[Entry]:
        """按固定状态和时间倒序列出全文，限制条数在 SQL 侧生效。"""
        return self._select(query, limit, previews=False)

    def list_previews(self, query: Optional[str] = None, limit: int = 0) -> List[Entry]:
        """只取文本预览，搜索仍匹配全文；图片路径必须完整，回贴用 get(id)。"""
        return self._select(query, limit, previews=True)

    def _select(self, query: Optional[str], limit: int, *, previews: bool) -> List[Entry]:
        content = ("CASE WHEN kind='image' THEN content ELSE substr(content, 1, ?) END"
                   if previews else "content")
        params = [PREVIEW_CHARS] if previews else []
        sql = (f"SELECT id, kind, {content} AS content, pinned, captured_at,"
               " source_app, source_class FROM entries")
        # 无关键词是展开面板的热路径，不能为每行解码和 casefold 正文。
        if query:
            sql += " WHERE clipv_match(kind, content, ?)"
            params.append(query.casefold())
        sql += " ORDER BY pinned DESC, captured_at DESC, id DESC"
        if limit > 0:
            sql += " LIMIT ?"
            params.append(limit)
        return [Entry.from_row(row) for row in self.conn.execute(sql, params)]

    def image_paths(self) -> List[str]:
        """全部图片条目的文件路径（供孤儿图片清理，不加载其他内容）。"""
        return [row[0] for row in self.conn.execute(
            "SELECT content FROM entries WHERE kind = 'image'")]

    def stats(self) -> Tuple[int, int]:
        total = self.conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        pinned = self.conn.execute(
            "SELECT COUNT(*) FROM entries WHERE pinned = 1").fetchone()[0]
        return total, pinned

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass


def open_store(config: Config) -> Store:
    """按配置打开存储（daemon 与 CLI 共用入口）。"""
    return Store(path=config.db_path(), max_items=config.get("history.max_items"))
