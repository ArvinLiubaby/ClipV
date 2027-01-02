"""存储层单元测试（纯 stdlib，不依赖 GUI/显示环境）。"""
import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

from clipv.store import Store, content_hash, search_file


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "history.db")
        self.store = Store(path=self.path, max_items=3)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_add_and_list_order(self):
        self.store.add("第一个")
        self.store.add("第二个")
        entries = self.store.list()
        self.assertEqual([e.content for e in entries], ["第二个", "第一个"])

    def test_dedupe_promotes_to_top(self):
        self.store.add("A")
        self.store.add("B")
        self.store.add("A")  # 去重并置顶（F-03）
        entries = self.store.list()
        self.assertEqual([e.content for e in entries], ["A", "B"])
        self.assertEqual(len(entries), 2)

    def test_prune_keeps_only_unpinned_limit(self):
        for i in range(5):
            self.store.add(f"item-{i}")
        entries = self.store.list()
        contents = [e.content for e in entries]
        self.assertEqual(len(entries), 3)
        self.assertEqual(contents, ["item-4", "item-3", "item-2"])

    def test_pinned_exempt_from_prune_and_clear(self):
        first, _ = self.store.add("固定条目")
        self.store.set_pinned(first.id, True)
        for i in range(5):
            self.store.add(f"item-{i}")
        entries = self.store.list()
        self.assertTrue(entries[0].pinned)
        self.assertEqual(entries[0].content, "固定条目")  # 固定组置顶
        removed = self.store.clear_unpinned()
        self.assertEqual(removed, 3)
        remaining = self.store.list()
        self.assertEqual([e.content for e in remaining], ["固定条目"])

    def test_dedupe_of_pinned_entry_keeps_pinned(self):
        entry, _ = self.store.add("密码片段")
        self.store.set_pinned(entry.id, True)
        again, action = self.store.add("密码片段")
        self.assertEqual(action, "promoted")
        self.assertTrue(again.pinned)
        total, pinned = self.store.stats()
        self.assertEqual((total, pinned), (1, 1))

    def test_delete_and_clear_all(self):
        e1, _ = self.store.add("x")
        self.store.add("y")
        self.assertTrue(self.store.delete(e1.id))
        self.store.add("z")
        total, _ = self.store.stats()
        self.assertEqual(total, 2)
        self.assertEqual(self.store.clear_all(), 2)

    def test_query_filter(self):
        self.store.add("Hello World")
        self.store.add("你好，世界")
        hits = self.store.list(query="hello")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].content, "Hello World")
        self.assertEqual(len(self.store.list(query="世界")), 1)

    def test_kind_preserved_on_promote(self):
        path = "/tmp/pic.png"
        entry, action = self.store.add(path, kind="image")
        self.assertEqual(action, "created")
        self.assertEqual(entry.kind, "image")
        again, action = self.store.add(path, kind="image")
        self.assertEqual(action, "promoted")
        self.assertEqual(again.kind, "image")  # 置顶后 kind 不丢失

    def test_image_search_alias(self):
        self.store.add("/tmp/pic.png", kind="image")
        self.store.add("hello world")
        self.assertEqual(len(self.store.list(query="图片")), 1)
        self.assertEqual(len(self.store.list(query="image")), 1)
        self.assertEqual(self.store.list(query="图片")[0].kind, "image")
        self.assertEqual(len(self.store.list(query="png")), 0)  # 路径不参与匹配
        self.assertEqual(len(self.store.list(query="hello")), 1)

    def test_content_hash_stable(self):
        self.assertEqual(content_hash("abc"), content_hash("abc"))
        self.assertNotEqual(content_hash("abc"), content_hash("abd"))

    def test_list_previews_matches_list_semantics(self):
        self.store.add("Hello World")
        self.store.add("你好，世界")
        self.store.add("/tmp/pic.png", kind="image")
        for q in ("hello", "HELLO", "世界", "图片", "image", "png", ""):
            full = [e.id for e in self.store.list(query=q or None)]
            prev = [e.id for e in self.store.list_previews(q)]
            self.assertEqual(full, prev, f"query={q!r}")

    def test_preview_preserves_nul_and_unicode_boundary(self):
        for text in ("𠮷" * 900, "a" + "𠮷" * 900, "汉字" * 900, "前\x00后"):
            self.store.add(text)
            self.assertEqual(self.store.list_previews()[0].content, text[:800])
        self.assertEqual(self.store.search_previews("后")[0].content, "前\x00后")

    def test_list_previews_truncates_but_matches_full(self):
        text = "a" * 1500 + "needle" + "b" * 500
        entry, _ = self.store.add(text)
        previews = self.store.list_previews()
        self.assertEqual(len(previews[0].content), 800)
        # 命中位置超出预览截断长度仍能匹配（SQL 侧对全文匹配）
        hits = self.store.list_previews("needle")
        self.assertEqual([e.id for e in hits], [entry.id])
        self.assertEqual(len(hits[0].content), 800)
        self.assertEqual(self.store.get(entry.id).content, text)

    def test_image_paths(self):
        self.store.add("text")
        self.store.add("/tmp/a.png", kind="image")
        self.store.add("/tmp/b.png", kind="image")
        self.assertEqual(set(self.store.image_paths()),
                         {"/tmp/a.png", "/tmp/b.png"})

    def test_no_query_skips_full_text_callback_and_limit_is_sql(self):
        self.store.add("A" * 3000)
        self.store.add("B")
        self.store.add("a new item")
        self.assertEqual([r.content for r in self.store.list("a", limit=1)], ["a new item"])
        def fail(*_):
            self.fail("无搜索词不应触发全文匹配")
        self.store.conn.create_function("clipv_match", 3, fail)
        self.assertEqual(len(self.store.list_previews()), 3)
        self.assertEqual(len(self.store.list(limit=2)), 2)

    def test_promotion_preserves_id_and_separates_kinds(self):
        path = "/tmp/" + "z" * 850 + ".png"
        img, _ = self.store.add(path, kind="image")
        self.store.set_pinned(img.id, True)
        note, action = self.store.add(path)
        self.assertEqual(action, "created")
        self.assertFalse(note.pinned)
        updated, action = self.store.add(path, source_app="editor", kind="image")
        self.assertEqual((updated.id, action), (img.id, "promoted"))
        self.assertEqual(self.store.get(img.id).source_app, "editor")
        self.assertEqual(self.store.list_previews()[0].content, path)
        self.assertEqual(self.store.stats(), (2, 1))

    def test_revision_detects_external_and_local_changes(self):
        start = self.store.revision()
        other = Store(self.path)
        self.addCleanup(other.close)
        other.add("external")
        before = self.store.revision()
        self.assertNotEqual(before, start)
        self.assertEqual(before, self.store.revision())
        self.store.add("local")
        self.assertNotEqual(before, self.store.revision())

    def test_byte_budget_includes_marker_and_is_idempotent(self):
        from clipv.util import truncate_text
        text = truncate_text("剪贴板" * 700, 1024)
        self.assertLessEqual(len(text.encode()), 1024)
        self.assertTrue(text.endswith("[内容过长已截断]"))
        self.assertEqual(truncate_text(text, 1024), text)

    def test_migrate_legacy_data_and_reopen_without_reclassifying(self):
        path = os.path.join(self.tmp.name, "old.db")
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE entries(id INTEGER PRIMARY KEY AUTOINCREMENT, "
                   "kind TEXT NOT NULL DEFAULT 'text', content TEXT NOT NULL, hash TEXT NOT NULL, "
                   "pinned INTEGER NOT NULL DEFAULT 0, captured_at REAL NOT NULL, "
                   "source_app TEXT, source_class TEXT)")
        text = '{"key":"' + 'a' * 3000 + '"}'
        image = os.path.join(self.tmp.name, "legacy.png")
        db.executemany("INSERT INTO entries VALUES(?,?,?,?,?,?,?,?)", [
            (20, "text", text, content_hash(text), 1, 12.5, "App", "Window"),
            (21, "image", image, content_hash(image), 0, 13, None, None)])
        db.commit()
        db.close()
        old = Store(path)
        self.addCleanup(old.close)
        item, picture = old.list_previews()
        self.assertEqual((item.id, item.pinned, item.captured_at, item.category),
                         (20, True, 12.5, "json"))
        self.assertEqual((item.source_app, item.source_class, len(item.content)), ("App", "Window", 800))
        self.assertEqual((picture.category, picture.content), ("image", image))
        self.assertEqual(old.get(20).content, text)
        old.set_snippet(20, "保留")
        with patch("clipv.store.classify", side_effect=AssertionError):
            reopened = Store(path)
            self.addCleanup(reopened.close)
            self.assertEqual(reopened.list(), old.list())
            self.assertEqual(reopened.get(20).title, "保留")

    @patch("clipv.store.time.time", return_value=100)
    def test_unpin_at_capacity_promotes_even_on_tied_clock(self, _time):
        first, _ = self.store.add("固定")
        self.store.set_pinned(first.id, True)
        for text in ("a", "b", "c"):
            self.store.add(text)
        self.assertTrue(self.store.set_pinned(first.id, False))
        self.assertEqual([e.content for e in self.store.list()], ["固定", "c", "b"])
        self.assertGreater(self.store.get(first.id).captured_at, 100)

    def test_snippet_promotion_protection_order_and_release(self):
        for text, group, rank in [("A", "B", 1), ("B", "A", 5), ("C", "A", 0)]:
            e, _ = self.store.add(text)
            self.assertTrue(self.store.set_snippet(e.id, text, "备注", group, rank))
        promoted, action = self.store.add("B", "App")
        self.assertEqual(action, "promoted")
        self.assertEqual((promoted.title, promoted.note, promoted.group_name, promoted.rank),
                         ("B", "备注", "A", 5))
        self.assertEqual(promoted, self.store.get(promoted.id))
        self.assertFalse(self.store.set_pinned(promoted.id, False))
        self.assertEqual(self.store.clear_unpinned(), 0)
        for i in range(5):
            self.store.add(str(i))
        self.assertEqual([e.content for e in self.store.search_previews("", "snippets")],
                         ["C", "B", "A"])
        self.assertEqual(len(self.store.search_previews("", "pinned")), 3)
        self.assertTrue(self.store.set_snippet(promoted.id, ""))
        self.assertTrue(self.store.get(promoted.id).pinned)
        self.assertTrue(self.store.set_pinned(promoted.id, False))
        self.assertFalse(self.store.get(promoted.id).pinned)

    def test_match_full_text_source_metadata_and_category(self):
        self.store.max_items = 10
        e, _ = self.store.add("a" * 2000 + "STRASSE", "Editor", "Qt")
        self.store.set_snippet(e.id, "模板", "备注", "常用")
        for text in ("#abc", "select 1", "[]", "/tmp/file", "https://example.com"):
            self.store.add(text)
        self.store.add("/tmp/file.png", kind="image")
        result = self.store.search_previews("模板 常用 备注 app:qt straße type:text", "text", e.captured_at)
        self.assertEqual([r.id for r in result], [e.id])
        self.assertEqual(len(result[0].content), 800)
        self.assertEqual(self.store.search_previews("模板", since=e.captured_at + 1), [])
        self.assertEqual({r.category for r in self.store.search_previews("", "text")},
                         {"text", "json", "color", "path", "sql"})
        self.assertEqual(len(self.store.search_previews("", "link")), 1)
        self.assertEqual(len(self.store.search_previews("图片", "image")), 1)
        self.assertEqual(self.store.search_previews(".png"), [])
        with patch("clipv.store.matches", side_effect=AssertionError):
            self.assertEqual(self.store.search_previews(""), self.store.list_previews())

    def test_search_file_read_only_exact_uri_and_hit_excerpt(self):
        path = os.path.join(self.tmp.name, "查询?#.db")
        store = Store(path)
        self.addCleanup(store.close)
        e, _ = store.add("ß" * 1700 + "命中 Straße" + "a" * 500, "测试")
        os.chmod(path, 0o640)
        before = store.revision()
        hits = search_file(path, "app:测试 strasse", "text", e.captured_at)
        self.assertEqual(hits, store.search_previews("app:测试 strasse", "text", e.captured_at))
        self.assertEqual(len(hits[0].content), 800)
        self.assertIn("命中 Straße", hits[0].hit_text)
        self.assertLessEqual(len(hits[0].hit_text), 160)
        self.assertEqual(search_file(path, "ß")[0].hit_text, "")
        self.assertEqual(search_file(path, "app:测试")[0].hit_text, "")
        self.assertEqual(store.get(e.id).hit_text, "")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)
        self.assertEqual(store.revision(), before)
        with self.assertRaises(sqlite3.OperationalError):
            search_file(path + "-missing", "")
        self.assertFalse(os.path.exists(path + "-missing"))

    def test_search_file_supports_progress_cancellation(self):
        self.store.max_items = 100
        for i in range(100):
            self.store.add(f"记录 {i}")
        calls = []

        def cancel():
            calls.append(1)
            return len(calls) > 1

        with self.assertRaisesRegex(sqlite3.OperationalError, "interrupted"):
            search_file(self.path, "记录", cancelled=cancel)
        self.assertGreater(len(calls), 1)
        self.assertEqual(len(search_file(self.path, "记录")), 100)

    def test_delete_many_restores_originals_and_skips_collisions(self):
        a, _ = self.store.add("x" * 3000, "App", "Win")
        self.store.set_snippet(a.id, "标题", "备注", "组", -1)
        b, _ = self.store.add("b")
        c, _ = self.store.add("c")
        before = self.store.list()
        deleted = self.store.delete_many([a.id, b.id, b.id, c.id, 123456])
        self.assertEqual(len(deleted), 3)
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.store.restore_entries(deleted), 3)
        self.assertEqual(self.store.list(), before)
        self.assertEqual(self.store.restore_entries(deleted), 0)
        self.store.delete_many([a.id, b.id, c.id])
        newer, _ = self.store.add("b")
        occupied = replace(c, content="新内容")
        self.assertEqual(self.store.restore_entries([occupied]), 1)
        self.assertEqual(self.store.restore_entries(deleted), 1)
        self.assertEqual(self.store.get(a.id), before[0])
        self.assertEqual(self.store.get(newer.id), newer)
        self.assertEqual(self.store.get(c.id), occupied)

    def test_delete_many_rolls_back_on_failure(self):
        a, _ = self.store.add("a")
        b, _ = self.store.add("b")
        self.store.conn.execute("CREATE TRIGGER blocked BEFORE DELETE ON entries "
                                "WHEN old.content='b' BEGIN SELECT RAISE(ABORT,'blocked'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.delete_many([a.id, b.id])
        self.assertEqual(self.store.list(), [b, a])

    def test_age_and_image_quota_prune_oldest_unprotected_only(self):
        self.store.max_items = 20
        with patch("clipv.store.time.time", return_value=1):
            self.store.add("过期")
            pinned, _ = self.store.add("保留")
            self.store.set_pinned(pinned.id, True)
        for number, size in enumerate((256, 512, 512)):
            path = os.path.join(self.tmp.name, f"{number}.png")
            with open(path, "wb") as file:
                file.truncate(size * 1024)
            item, _ = self.store.add(path, kind="image")
            if number == 0:
                self.store.set_snippet(item.id, "保留图片")
        self.store.add(os.path.join(self.tmp.name, "missing.png"), kind="image")
        self.assertEqual(self.store.maintain(), 0)
        usage = self.store.usage()
        self.assertGreater(usage.pop("db_bytes"), 0)
        self.assertEqual(usage, dict(total=6, pinned=2, snippets=1, images=4, image_bytes=1280 * 1024))
        self.assertEqual(self.store.maintain(retention_days=1, image_quota_mb=1), 2)
        self.assertEqual(self.store.usage()["image_bytes"], 768 * 1024)
        self.assertIn(item.content, self.store.image_paths())
        self.assertEqual(self.store.get(pinned.id).content, "保留")
        self.assertEqual(self.store.maintain(1, 1), 0)

    def test_file_permissions(self):
        mode = os.stat(self.path).st_mode & 0o777
        self.assertEqual(mode, 0o600)  # F-73


if __name__ == "__main__":
    unittest.main()
