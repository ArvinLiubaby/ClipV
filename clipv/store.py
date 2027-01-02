"""历史记录存储：SQLite（WAL），支持去重置顶、固定、容量清理。"""
from __future__ import annotations

import hashlib
import math
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Tuple

from .config import Config, default_db_path, ensure_dir
from .content import classify, matches, query_terms
from .images import local_image_path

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


_METADATA = {
    "category": "TEXT NOT NULL DEFAULT ''",
    "title": "TEXT NOT NULL DEFAULT ''",
    "note": "TEXT NOT NULL DEFAULT ''",
    "group_name": "TEXT NOT NULL DEFAULT ''",
    "rank": "INTEGER NOT NULL DEFAULT 0",
}


@dataclass
class Entry:
    id: int
    kind: str
    content: str
    pinned: bool
    captured_at: float
    source_app: Optional[str]
    source_class: Optional[str]
    category: str = ""
    title: str = ""
    note: str = ""
    group_name: str = ""
    rank: int = 0
    hit_text: str = ""

    @staticmethod
    def from_row(row: sqlite3.Row) -> "Entry":
        return Entry(
            id=row["id"], kind=row["kind"], content=row["content"],
            pinned=bool(row["pinned"]), captured_at=row["captured_at"],
            source_app=row["source_app"], source_class=row["source_class"],
            category=row["category"], title=row["title"], note=row["note"],
            group_name=row["group_name"], rank=row["rank"])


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


def _category(kind: str, content: str) -> str:
    return "image" if kind == "image" else classify(content)


def _search_match(query, *fields):
    return matches(Entry(*fields), query)


def _hit_text(content: str, query: str) -> str:
    """仅定位预览外的正文命中；casefold 可能将一个原字符展开为多个。"""
    if len(content) <= PREVIEW_CHARS:
        return ""
    preview = content[:PREVIEW_CHARS].casefold()
    terms = [term for field, term in query_terms(query) if not field and term not in preview]
    if not terms:
        return ""
    folded = content.casefold()
    pos = min((index for term in terms if (index := folded.find(term)) >= 0), default=-1)
    if pos < 0:
        return ""
    if len(content) != len(folded):
        # 用分块重新定位，避免为全文创建逐字符下标表。
        offset = 0
        while offset + 1024 < len(content):
            width = len(content[offset:offset + 1024].casefold())
            if pos < width:
                break
            offset += 1024
            pos -= width
        while pos >= len(content[offset].casefold()):
            pos -= len(content[offset].casefold())
            offset += 1
        pos = offset
    start = max(0, min(pos - 48, len(content) - 160))
    return content[start:start + 160]


def _prepare_reader(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.create_function("clipv_match", 3, _sql_match, deterministic=True)
    conn.create_function("clipv_search", 13, _search_match, deterministic=True)
    conn.create_function("clipv_hit", 2, _hit_text, deterministic=True)


def _file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except (OSError, ValueError):
        return 0


#: 列表预览取回的最大字符数（预览行 200 字符 + tooltip 800 字符足够）
PREVIEW_CHARS = 800


class Store:
    def __init__(self, path: Optional[str] = None, max_items: int = 100):
        self.path = os.fspath(path or default_db_path())
        self.max_items = max_items
        self.real_path = os.path.realpath(self.path) if self.path != ":memory:" else self.path
        # 在 SQLite 创建 WAL/SHM 之前限定权限，二者将继承主文件模式。
        if self.path != ":memory:":
            ensure_dir(os.path.dirname(self.real_path))
            fd = os.open(self.real_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                if os.fstat(fd).st_mode & 0o077:
                    os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        self.conn = sqlite3.connect(self.real_path, timeout=3.0)
        _prepare_reader(self.conn)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=3000")
        try:
            self.conn.executescript(_SCHEMA)
            self._migrate()
        except Exception:
            self.conn.close()
            raise

    @contextmanager
    def _write(self):
        # 去重、撤销等读改写操作必须在第一次 SELECT 前取得写锁。
        if self.conn.in_transaction:
            yield
            return
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            yield

    def _migrate(self) -> None:
        def columns():
            return {r[1] for r in self.conn.execute("PRAGMA table_info(entries)")}

        if not _METADATA.keys() <= columns():
            with self._write():
                # 另一个进程可能刚刚迁移完成，取得锁后再检查一次。
                present = columns()
                for name, definition in _METADATA.items():
                    if name not in present:
                        self.conn.execute(f"ALTER TABLE entries ADD COLUMN {name} {definition}")
        # 旧客户端仍可写入缺分类的记录。空分类的部分索引让重新开库无需扫全文。
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_entries_unclassified "
                          "ON entries(id) WHERE category=''")
        if self.conn.execute("SELECT 1 FROM entries WHERE category='' LIMIT 1").fetchone():
            self.conn.create_function("clipv_category", 2, _category, deterministic=True)
            with self._write():
                self.conn.execute("UPDATE entries SET category=clipv_category(kind, content) "
                                  "WHERE category=''")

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
        if kind == "image":
            content = local_image_path(content, self.real_path)
        digest = content_hash(content)
        with self._write():
            now = time.time()
            rows = self.conn.execute(
                "SELECT id, pinned, category, title, note, group_name, rank FROM entries"
                " WHERE hash = ? AND kind = ? ORDER BY (title!='') DESC, pinned DESC, id DESC",
                (digest, kind)).fetchall()
            if rows:
                entry_id, pinned, category, title, note, group, rank = rows[0]
                # 不改 id：列表选择和固定状态不随重复复制丢失；兼容旧库重复行。
                if len(rows) > 1:
                    self.conn.executemany("DELETE FROM entries WHERE id = ?",
                                          ((r[0],) for r in rows[1:]))
                category = category or _category(kind, content)
                self.conn.execute(
                    "UPDATE entries SET captured_at=?, source_app=?, source_class=?, category=?"
                    " WHERE id=?", (now, source_app, source_class, category, entry_id))
                action = "promoted"
            else:
                category = _category(kind, content)
                cur = self.conn.execute(
                    "INSERT INTO entries(kind, content, hash, captured_at,"
                    " source_app, source_class, category) VALUES(?,?,?,?,?,?,?)",
                    (kind, content, digest, now, source_app, source_class, category))
                entry_id, pinned = cur.lastrowid, False
                title, note, group, rank = "", "", "", 0
                action = "created"
            self._prune()
        return Entry(entry_id, kind, content, bool(pinned), now, source_app, source_class,
                     category, title, note, group, rank), action

    def _prune(self) -> int:
        """仅清理非固定条目，保留最近 max_items 条（F-10/F-14）。"""
        cur = self.conn.execute(
            "DELETE FROM entries WHERE id IN "
            "(SELECT id FROM entries WHERE pinned = 0 AND title='' "
            "ORDER BY captured_at DESC, id DESC LIMIT -1 OFFSET ?)",
            (self.max_items,))
        return cur.rowcount

    def promote(self, entry_id: int) -> bool:
        """回贴现有记录只修改时间，不因查看或回贴触发写入新历史时的淘汰策略。"""
        with self._write():
            cur = self.conn.execute("UPDATE entries SET captured_at=? WHERE id=?", (time.time(), entry_id))
        return bool(cur.rowcount)

    def set_pinned(self, entry_id: int, pinned: bool) -> bool:
        with self._write():
            if pinned:
                cur = self.conn.execute("UPDATE entries SET pinned=1 WHERE id=?", (entry_id,))
            else:
                # 满容量时先把刚取消固定的条目移到最新，避免同一事务又将其淘汰。
                newest = self.conn.execute(
                    "SELECT max(captured_at) FROM entries WHERE pinned=0").fetchone()[0]
                now = max(time.time(), math.nextafter(newest or 0, math.inf))
                cur = self.conn.execute(
                    "UPDATE entries SET pinned=0, captured_at=CASE WHEN pinned=1 THEN ? "
                    "ELSE captured_at END WHERE id=? AND title=''", (now, entry_id))
                if cur.rowcount:
                    self._prune()
        return bool(cur.rowcount)

    def set_snippet(self, entry_id: int, title: str, note: str = "",
                    group_name: str = "", rank: int = 0) -> bool:
        """设置片段时自动固定；清空标题只解除片段身份。"""
        with self._write():
            cur = self.conn.execute(
                "UPDATE entries SET title=?, note=?, group_name=?, rank=?, "
                "pinned=CASE WHEN ?!='' THEN 1 ELSE pinned END WHERE id=?",
                (title, note, group_name, rank, title, entry_id))
        return bool(cur.rowcount)

    def delete(self, entry_id: int) -> bool:
        with self._write():
            cur = self.conn.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
        return bool(cur.rowcount)

    def delete_many(self, ids: Iterable[int]) -> List[Entry]:
        """在同一写事务内读取原文并删除；不受 SQLite 参数个数限制。"""
        with self._write():
            entries = [entry for i in dict.fromkeys(ids) if (entry := self.get(i)) is not None]
            self.conn.executemany("DELETE FROM entries WHERE id=?", ((e.id,) for e in entries))
        return entries

    def restore_entries(self, entries: Iterable[Entry]) -> int:
        """恢复原 ID 和元数据，跳过已重新占用的 ID 或内容，不裁掉后来新增的条目。"""
        restored = 0
        with self._write():
            for e in entries:
                content = local_image_path(e.content, self.real_path) if e.kind == "image" else e.content
                digest = content_hash(content)
                cur = self.conn.execute(
                    "INSERT INTO entries(id, kind, content, hash, pinned, captured_at, source_app, "
                    "source_class, category, title, note, group_name, rank) "
                    "SELECT ?,?,?,?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS "
                    "(SELECT 1 FROM entries WHERE id=? OR (kind=? AND hash=?))",
                    (e.id, e.kind, content, digest, bool(e.pinned or e.title), e.captured_at,
                     e.source_app, e.source_class, e.category or _category(e.kind, content),
                     e.title, e.note, e.group_name, e.rank, e.id, e.kind, digest))
                restored += cur.rowcount
        return restored

    def clear_unpinned(self, expected_revision=None) -> int:
        with self._write():
            # 确认后若另一个连接已写入，先拒绝清空；检查与删除共用写锁。
            if expected_revision is not None and self.revision() != expected_revision:
                return -1
            cur = self.conn.execute("DELETE FROM entries WHERE pinned=0 AND title=''")
        return cur.rowcount

    def clear_all(self) -> int:
        with self._write():
            cur = self.conn.execute("DELETE FROM entries")
        return cur.rowcount

    def maintain(self, retention_days: int = 0, image_quota_mb: int = 0) -> int:
        """按过期时间、图片总字节数依次淘汰旧条目。文件回收由独立 GC 负责。"""
        if retention_days <= 0 and image_quota_mb <= 0:
            return 0
        removed = 0
        with self._write():
            if retention_days > 0:
                cutoff = time.time() - retention_days * 86400
                removed += self.conn.execute(
                    "DELETE FROM entries WHERE pinned=0 AND title='' AND captured_at<?",
                    (cutoff,)).rowcount
            if image_quota_mb > 0:
                # 同一路径可能被旧库多行引用，最后一个引用删除时才释放配额。
                remaining = image_quota_mb * 1024 * 1024
                sizes = {}
                candidates = []
                rows = self.conn.execute(
                    "SELECT id, content, pinned OR title!='' FROM entries WHERE kind='image' "
                    "ORDER BY captured_at, id")
                for entry_id, path, protected in rows:
                    if path not in sizes:
                        size = _file_size(path)
                        sizes[path] = [size, 0]
                        remaining -= size
                    sizes[path][1] += 1
                    if not protected and sizes[path][0]:
                        candidates.append((entry_id, path))
                for entry_id, path in candidates:
                    if remaining >= 0:
                        break
                    removed += self.conn.execute("DELETE FROM entries WHERE id=?", (entry_id,)).rowcount
                    sizes[path][1] -= 1
                    if not sizes[path][1]:
                        remaining += sizes[path][0]
        return removed

    def usage(self) -> dict:
        """统计数据库（含 WAL）及本库引用的图片，缺失的文件不占配额。"""
        total, pinned, snippets, images = self.conn.execute(
            "SELECT count(*), count(nullif(pinned,0)), count(nullif(title,'')), "
            "count(CASE WHEN kind='image' THEN 1 END) FROM entries").fetchone()
        db_bytes = 0 if self.path == ":memory:" else (
            _file_size(self.real_path) + _file_size(self.real_path + "-wal"))
        return dict(total=total, pinned=pinned, snippets=snippets, images=images,
                    db_bytes=db_bytes, image_bytes=sum(_file_size(p) for p in set(self.image_paths())))

    # ------------------------------------------------------------ 读取
    def get(self, entry_id: int) -> Optional[Entry]:
        row = self.conn.execute(
            "SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
        return Entry.from_row(row) if row else None

    def list(self, query: Optional[str] = None, limit: int = 0) -> List[Entry]:
        """按固定状态和时间倒序列出全文，限制条数在 SQL 侧生效。"""
        return self._select(self.conn, query, limit, previews=False)

    def list_previews(self, query: Optional[str] = None, limit: int = 0) -> List[Entry]:
        """只取文本预览，搜索仍匹配全文；图片路径必须完整，回贴用 get(id)。"""
        return self._select(self.conn, query, limit, previews=True)

    def search_previews(self, query: str, category: str = "all",
                        since: float = 0.0) -> List[Entry]:
        """组合检索在 SQL 侧过滤完整条目，只返回预览。"""
        return self._select(self.conn, query, 0, previews=True, category=category, since=since)

    @staticmethod
    def _select(conn: sqlite3.Connection, query: Optional[str], limit: int, *, previews: bool,
                category: Optional[str] = None, since: float = 0.0) -> List[Entry]:
        # SQLite 的文本 substr 会在 NUL 处提前结束。按 UTF-8 字节取有界前缀，
        # 每个字符最多 4 字节，避免旧记录的后半段从预览和小库搜索消失。
        content = ("CASE WHEN kind='image' THEN content ELSE substr(CAST(content AS BLOB), 1, ?) END"
                   if previews else "content")
        params = [4 * PREVIEW_CHARS] if previews else []
        sql = (f"SELECT id, kind, {content} AS content, pinned, captured_at,"
               " source_app, source_class, category, title, note, group_name, rank")
        show_hit = category is not None and query and any(not field for field, _ in query_terms(query))
        if show_hit:
            sql += ", CASE WHEN kind='image' THEN '' ELSE clipv_hit(content, ?) END AS hit_text"
            params.append(query)
        sql += " FROM entries"
        filters = []
        if category == "pinned":
            filters.append("pinned=1")
        elif category == "snippets":
            filters.append("title!=''")
        elif category == "text":
            filters.append("category IN ('text','sql','json','path','color')")
        elif category and category != "all":
            filters.append("category=?")
            params.append(category)
        if since:
            filters.append("captured_at>=?")
            params.append(since)
        # 无关键词是展开面板的热路径，不能为每行解码和 casefold 正文。
        if query:
            if category is None:
                filters.append("clipv_match(kind, content, ?)")
                params.append(query.casefold())
            else:
                filters.append("clipv_search(?,id,kind,content,pinned,captured_at,source_app,"
                               "source_class,category,title,note,group_name,rank)")
                params.append(query)
        if filters:
            sql += " WHERE " + " AND ".join(filters)
        if category == "snippets":
            sql += " ORDER BY group_name, rank, captured_at DESC, id DESC"
        else:
            sql += " ORDER BY pinned DESC, captured_at DESC, id DESC"
        if limit > 0:
            sql += " LIMIT ?"
            params.append(limit)
        result = []
        for row in conn.execute(sql, params):
            entry = Entry.from_row(row)
            if previews and entry.kind == "text":
                entry.content = entry.content.decode("utf-8", errors="ignore")[:PREVIEW_CHARS]
            if show_hit:
                entry.hit_text = row["hit_text"]
            result.append(entry)
        return result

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


def search_file(path: str, query: str, category: str = "all", since: float = 0.0,
                cancelled: Optional[Callable[[], bool]] = None) -> List[Entry]:
    """后台线程只读打开已迁移的库，不创建数据库或更改权限，允许中断查询。"""
    if cancelled is not None and cancelled():
        raise sqlite3.OperationalError("interrupted")
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as conn:
        _prepare_reader(conn)
        conn.execute("PRAGMA trusted_schema=OFF")
        if cancelled is not None:
            conn.set_progress_handler(cancelled, 100)
        return Store._select(conn, query, 0, previews=True, category=category, since=since)


def open_store(config: Config) -> Store:
    """按配置打开存储（daemon 与 CLI 共用入口）。"""
    return Store(path=config.db_path(), max_items=config.get("history.max_items"))
