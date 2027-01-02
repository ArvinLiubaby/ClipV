"""备份只使用隔离目录；不访问桌面、配置库或真实剪贴板。"""
import hashlib
import io
import json
import os
import sqlite3
import struct
import sys
import tempfile
import unittest
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from clipv import backup, images
from clipv.store import Store, content_hash

_PASSWORD = "仅作单元测试的口令"
_WITH_IMAGES = unittest.skipUnless(find_spec("PIL"), "需要 Pillow")


class DependencyTest(unittest.TestCase):
    def test_short_password_and_missing_dependency(self):
        with self.assertRaisesRegex(backup.BackupError, "8 个字符"):
            backup.verify_backup("未打开", "七个字符也不够")
        with patch.dict(sys.modules, {"nacl": None}):
            with self.assertRaisesRegex(backup.BackupError, "python3-nacl"):
                backup.verify_backup("未打开", _PASSWORD)


@unittest.skipUnless(find_spec("nacl"), "需要 PyNaCl")
class BackupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {key: tmp.name for key in (
            "HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR",
            "XDG_STATE_HOME", "XDG_CACHE_HOME")})
        env.start()
        self.addCleanup(env.stop)
        self.root = Path(tmp.name)
        self.db = self.root / "旧#库?.db"
        self.archive = self.root / "备份.clipv"
        self.dest = self.root / "恢复.db"
        self.store = Store(self.db)
        self.addCleanup(self.store.close)

    def _image(self):
        from PIL import Image
        data = io.BytesIO()
        Image.new("RGB", (2, 3), "red").save(data, format="PNG")
        return Path(images.save_png_bytes(data.getvalue(), db_path=self.db))

    def test_wal_and_metadata_roundtrip(self):
        entry, _ = self.store.add("SQL 正文 '); DROP TABLE entries; --", "应用", "来源")
        self.store.set_snippet(entry.id, "片段标题", "私密备注", "组别", -7)
        self.store.add("普通文本")
        expected = self.store.list()
        self.assertTrue(Path(str(self.db) + "-wal").exists())
        self.assertEqual(backup.create_backup(self.db, self.archive, _PASSWORD), 2)
        self.assertEqual(backup.verify_backup(self.archive, _PASSWORD), 2)
        for secret in (entry.content, "私密备注", _PASSWORD):
            self.assertNotIn(secret.encode(), self.archive.read_bytes())
        self.assertEqual(backup.restore_backup(self.archive, self.dest, _PASSWORD), 2)
        for file in (self.archive, self.dest):
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        with closing(Store(self.dest)) as restored:
            self.assertEqual(restored.list(), expected)
            self.assertEqual(restored.add(entry.content)[1], "promoted")
        self.assertEqual(self.store.list(), expected)

    def test_snapshot_excludes_mid_backup_commit(self):
        self.store.add("第一条")
        self.store.add("第二条")
        expected = self.store.list()
        original = backup._Stream.write

        def write(stream, data, *, final=False):
            if not final and self.store.stats()[0] == 2:
                self.store.add("并发写入")
            original(stream, data, final=final)

        with patch.object(backup._Stream, "write", write):
            self.assertEqual(backup.create_backup(self.db, self.archive, _PASSWORD), 2)
        self.assertEqual(self.store.stats()[0], 3)
        backup.restore_backup(self.archive, self.dest, _PASSWORD)
        with closing(Store(self.dest)) as restored:
            self.assertEqual(restored.list(), expected)

    def test_empty_and_legacy_schema(self):
        self.assertEqual(backup.create_backup(self.db, self.archive, _PASSWORD), 0)
        self.assertEqual(backup.restore_backup(self.archive, self.dest, _PASSWORD), 0)
        old = self.root / "legacy.db"
        archive = self.root / "legacy.clipv"
        with closing(sqlite3.connect(old)) as conn:
            conn.execute("CREATE TABLE entries(id,kind,content,hash,pinned,captured_at,"
                         "source_app,source_class)")
            conn.execute("INSERT INTO entries VALUES (20,'text','{}',?,1,123.5,NULL,NULL)",
                         (content_hash("{}"),))
            conn.commit()
        before = old.read_bytes()
        backup.create_backup(old, archive, _PASSWORD)
        self.assertEqual(old.read_bytes(), before)
        restored = self.root / "legacy-restored.db"
        backup.restore_backup(archive, restored, _PASSWORD)
        with closing(Store(restored)) as store:
            entry = store.get(20)
            self.assertEqual((entry.category, entry.captured_at, entry.pinned), ("json", 123.5, True))

    def test_legacy_text_with_nul_roundtrips_without_truncation(self):
        old = self.root / "legacy-null.db"
        texts = ["旧版文本\x00", "前缀\x00不可丢失的结尾"]
        with closing(sqlite3.connect(old)) as conn:
            conn.execute("CREATE TABLE entries(id,kind,content,hash,pinned,captured_at,"
                         "source_app,source_class)")
            conn.executemany("INSERT INTO entries VALUES (?,'text',?,?,0,123.5,NULL,NULL)",
                             [(i, text, content_hash(text)) for i, text in enumerate(texts, 1)])
            conn.commit()
        original = old.read_bytes()
        self.assertEqual(backup.create_backup(old, self.archive, _PASSWORD), len(texts))
        self.assertEqual(backup.verify_backup(self.archive, _PASSWORD), len(texts))
        self.assertEqual(backup.restore_backup(self.archive, self.dest, _PASSWORD), len(texts))
        self.assertEqual(old.read_bytes(), original)
        with closing(Store(self.dest)) as restored:
            for i, text in enumerate(texts, 1):
                self.assertEqual(restored.get(i).content, text)
        for field in (5, 6, 8, 9, 10):
            row = [1, "text", "ok", 0, 100, None, None, "text", "", "", "", 0]
            row[field] = "bad\x00metadata"
            with self.assertRaises(backup.BackupError):
                backup._check_row(row, 0)
        with self.assertRaises(backup.BackupError):
            backup._check_row([1, "image", "0" * 64 + "\x00", 0, 100, None, None,
                               "image", "", "", "", 0], 0)

    def test_wrong_password_corruption_truncation_and_suffix(self):
        self.store.add("私密记录")
        backup.create_backup(self.db, self.archive, _PASSWORD)
        raw = self.archive.read_bytes()
        for data, password in ((raw, "这是不正确的口令"), (raw[:-1], _PASSWORD),
                               (raw + b"extra", _PASSWORD),
                               (raw[:-1] + bytes([raw[-1] ^ 1]), _PASSWORD),
                               (self.db.read_bytes(), _PASSWORD)):
            with self.subTest(size=len(data)):
                self.archive.write_bytes(data)
                before = set(self.root.iterdir())
                with self.assertRaises(backup.BackupError) as result:
                    backup.restore_backup(self.archive, self.dest, password)
                self.assertNotIn(password, str(result.exception))
                self.assertNotIn("私密记录", str(result.exception))
                with self.assertRaises(backup.BackupError):
                    backup.verify_backup(self.archive, password)
                self.assertEqual(set(self.root.iterdir()), before)
                self.assertFalse(self.dest.exists())

    def test_targets_and_limits(self):
        backup.create_backup(self.db, self.archive, _PASSWORD)
        before = self.archive.read_bytes()
        for path in (self.archive, self.db, "relative", str(self.db) + "-journal"):
            with self.assertRaises(backup.BackupError):
                backup.create_backup(self.db, path, _PASSWORD)
            with self.assertRaises(backup.BackupError):
                backup.restore_backup(self.archive, path, _PASSWORD)
        self.assertEqual(self.archive.read_bytes(), before)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(self.dest) + suffix)
            sidecar.write_bytes(b"existing")
            with self.assertRaises(backup.BackupError):
                backup.restore_backup(self.archive, self.dest, _PASSWORD)
            self.assertEqual(sidecar.read_bytes(), b"existing")
            sidecar.unlink()
        occupied = Path(images.images_dir(self.dest))
        occupied.mkdir(parents=True)
        with self.assertRaisesRegex(backup.BackupError, "图片目录已存在"):
            backup.restore_backup(self.archive, self.dest, _PASSWORD)
        self.assertTrue(occupied.is_dir())
        self.assertFalse(self.dest.exists())
        self.dest.symlink_to(self.root / "absent")
        with self.assertRaises(backup.BackupError):
            backup.restore_backup(self.archive, self.dest, _PASSWORD)
        with patch.object(backup, "_MAX_FILE", 1):
            with self.assertRaises(backup.BackupError):
                backup.verify_backup(self.archive, _PASSWORD)

    def test_typed_records_only(self):
        # 即使归档由知道口令的人构造，图片字段也只能是摘要，不能解释成路径。
        row = [1, "image", "../../untrusted.png", 0, 100, None, None, "image", "", "", "", 0]
        with backup._operation(_PASSWORD) as crypto, self.archive.open("wb") as file:
            stream = backup._Stream(file, crypto, _PASSWORD, writing=True)
            stream.write(json.dumps(row).encode())
            stream.write(struct.pack(">I", 1), final=True)
        with self.assertRaises(backup.BackupError):
            backup.restore_backup(self.archive, self.dest, _PASSWORD)
        self.assertFalse(self.dest.exists())

    def _set_image_path(self, entry_id, path):
        # 模拟旧库或损坏的引用，不经过 Store.add 的跨库图片复制逻辑。
        with self.store.conn:
            self.store.conn.execute(
                "UPDATE entries SET kind='image', category='image', content=?, hash=? WHERE id=?",
                (str(path), content_hash(str(path)), entry_id))

    @_WITH_IMAGES
    def test_managed_and_legacy_images(self):
        managed = self._image()
        legacy = managed.parent.parent / managed.name
        legacy.write_bytes(managed.read_bytes())
        self.store.add(str(managed), kind="image")
        entry, _ = self.store.add("旧版图片")
        self._set_image_path(entry.id, legacy)
        self.assertEqual(backup.create_backup(self.db, self.archive, _PASSWORD), 2)
        expected = managed.read_bytes()
        managed.unlink()
        legacy.unlink()
        self.assertEqual(backup.verify_backup(self.archive, _PASSWORD), 2)
        before = set(self.root.iterdir())
        self.assertEqual(backup.restore_backup(self.archive, self.dest, _PASSWORD), 2)
        self.assertEqual(set(self.root.iterdir()), before | {self.dest})
        with closing(Store(self.dest)) as store:
            path = Path(images.images_dir(self.dest)) / managed.name
            self.assertEqual(store.image_paths(), [str(path), str(path)])
            self.assertEqual(path.read_bytes(), expected)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.stat().st_nlink, 1)
            self.assertEqual(set(path.parent.parent.iterdir()), {path.parent, managed.parent})

    @_WITH_IMAGES
    def test_no_external_symlink_cross_library_or_corrupt_image(self):
        managed = self._image()
        raw = managed.read_bytes()
        external = self.root / managed.name
        external.write_bytes(raw)
        other = Path(images.save_png_bytes(raw, db_path=self.dest))
        managed.unlink()
        managed.symlink_to(external)
        broken = images.PNG_SIGNATURE + b"corrupt"
        damaged = managed.parent / (hashlib.sha256(broken).hexdigest() + ".png")
        damaged.write_bytes(broken)
        entry, _ = self.store.add("异常图片")
        for path in (external, other, managed, damaged):
            self._set_image_path(entry.id, path)
            with self.assertRaises(backup.BackupError):
                backup.create_backup(self.db, self.archive, _PASSWORD)
            self.assertFalse(self.archive.exists())
        self.assertEqual(external.read_bytes(), raw)

    @_WITH_IMAGES
    def test_rollback_never_removes_unowned_files(self):
        managed = self._image()
        self.store.add(str(managed), kind="image")
        backup.create_backup(self.db, self.archive, _PASSWORD)
        target = Path(images.images_dir(self.dest))
        retained = []

        def interrupt(src, dest):
            staged = Path(src).parent
            retained.append(staged / ("0" * 64 + ".png"))
            retained[0].write_bytes(b"unrelated")
            # 目标目录内本次写入的同名图片已被另一个文件原子替换。
            other = target / "other"
            other.write_bytes(b"replacement")
            other.replace(target / managed.name)
            raise OSError

        with patch.object(os, "link", interrupt), self.assertRaises(backup.BackupError):
            backup.restore_backup(self.archive, self.dest, _PASSWORD)
        self.assertFalse(self.dest.exists())
        self.assertEqual(retained[0].read_bytes(), b"unrelated")
        self.assertEqual(list(retained[0].parent.iterdir()), retained)
        self.assertEqual((target / managed.name).read_bytes(), b"replacement")

    @_WITH_IMAGES
    def test_late_failure_rolls_back_staged_images(self):
        managed = self._image()
        self.store.add(str(managed), kind="image")
        backup.create_backup(self.db, self.archive, _PASSWORD)
        raw = self.archive.read_bytes()
        before = set(managed.parent.parent.iterdir())
        original = set(self.root.iterdir())
        self.archive.write_bytes(raw[:-1])
        with self.assertRaises(backup.BackupError):
            backup.restore_backup(self.archive, self.dest, _PASSWORD)
        self.assertEqual(set(managed.parent.parent.iterdir()), before)
        self.assertEqual(set(self.root.iterdir()), original)
        self.archive.write_bytes(raw)
        link = os.link

        def concurrent_create(src, dest):
            if dest == str(self.dest):
                self.dest.write_bytes(b"existing")
            link(src, dest)

        with patch.object(os, "link", concurrent_create), self.assertRaises(backup.BackupError):
            backup.restore_backup(self.archive, self.dest, _PASSWORD)
        self.assertEqual(self.dest.read_bytes(), b"existing")
        self.assertEqual(set(managed.parent.parent.iterdir()), before)
        self.assertTrue(managed.exists())
