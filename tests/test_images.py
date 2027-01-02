"""图片存储模块单元测试（仅需 GdkPixbuf，无显示环境要求）。"""
import os
import tempfile
import unittest
from unittest.mock import patch

from clipv.config import Config, data_dir, default_db_path
from clipv.images import (PNG_SIGNATURE, gc_orphan_images, images_dir, is_image_path,
                          png_size, save_image_file, save_pixbuf_as_png,
                          save_png_bytes, uri_to_path)
from clipv.store import Store

try:
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    _HAS_PIXBUF = True
except (ImportError, ValueError):
    _HAS_PIXBUF = False


def _make_pixbuf(width=8, height=6, rgba=0xFF0000FF):
    pixbuf = GdkPixbuf.Pixbuf.new(
        GdkPixbuf.Colorspace.RGB, True, 8, width, height)
    pixbuf.fill(rgba)
    return pixbuf


class UriTest(unittest.TestCase):
    def test_file_uri_and_plain_path(self):
        with tempfile.NamedTemporaryFile(suffix=".png") as fh:
            self.assertEqual(uri_to_path("file://" + fh.name), fh.name)
            self.assertEqual(uri_to_path(fh.name), fh.name)

    def test_rejects_non_local(self):
        self.assertIsNone(uri_to_path("https://example.com/a.png"))
        self.assertIsNone(uri_to_path("relative/path.png"))
        self.assertIsNone(uri_to_path(""))
        self.assertIsNone(uri_to_path("line1\nline2"))

    def test_missing_file(self):
        self.assertIsNone(uri_to_path("file:///nonexistent/x.png"))

    def test_percent_encoded_uri(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = os.path.join(directory.name, "a b.png")
        with open(path, "wb") as fh:
            fh.write(b"x")
        uri = "file://" + path.replace(" ", "%20")
        self.assertEqual(uri_to_path(uri), path)


class ImagePathTest(unittest.TestCase):
    def test_extensions(self):
        self.assertTrue(is_image_path("/a/b.PNG"))
        self.assertTrue(is_image_path("/a/b.jpeg"))
        self.assertTrue(is_image_path("/a/b.webp"))
        self.assertFalse(is_image_path("/a/b.txt"))
        self.assertFalse(is_image_path(""))


class PngSizeTest(unittest.TestCase):
    def test_invalid_or_missing(self):
        with tempfile.NamedTemporaryFile(suffix=".png") as fh:
            fh.write(b"hello world" * 4)
            fh.flush()
            self.assertIsNone(png_size(fh.name))
        self.assertIsNone(png_size(fh.name))


class ImageTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, HOME=self.tmp.name,
                         XDG_DATA_HOME=os.path.join(self.tmp.name, "data"),
                         XDG_CONFIG_HOME=os.path.join(self.tmp.name, "cfg"))
        env.start()
        self.addCleanup(env.stop)
        self.store = Store()
        self.addCleanup(self.store.close)


class ImageNamespaceTest(ImageTestCase):
    def test_default_and_custom_databases_never_collect_each_other(self):
        raw = PNG_SIGNATURE + b"sample"
        path = save_png_bytes(raw)
        self.assertEqual(os.path.dirname(path), images_dir(default_db_path()))
        self.store.add(path, kind="image")
        other = Store(os.path.join(self.tmp.name, "history.db"))
        self.addCleanup(other.close)
        Config().set("storage.path", other.path)
        copied = save_png_bytes(raw)
        self.assertEqual(copied, save_png_bytes(raw, db_path=other.path))
        self.assertEqual(images_dir(), images_dir(other.path))
        self.assertNotEqual(path, copied)
        other.add(copied, kind="image")
        self.store.clear_all()
        self.assertEqual(gc_orphan_images(self.store), 1)
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(copied))
        Config().set("storage.path", "")
        self.assertEqual(gc_orphan_images(self.store), 0)
        self.assertTrue(os.path.exists(copied))
        other.clear_all()
        self.assertEqual(gc_orphan_images(other), 1)

    def test_explicit_cross_library_reference_copies_only_verified_png(self):
        raw = PNG_SIGNATURE + b"shared"
        path = save_png_bytes(raw)
        other = Store(os.path.join(self.tmp.name, "other.db"))
        self.addCleanup(other.close)
        entry, _ = other.add(path, kind="image")
        self.assertEqual(os.path.dirname(entry.content), images_dir(other.path))
        self.assertNotEqual(os.stat(path).st_ino, os.stat(entry.content).st_ino)
        self.assertEqual(os.listdir(images_dir()), [os.path.basename(path)])
        self.assertEqual(other.add(entry.content, kind="image")[1], "promoted")
        with open(path, "wb") as file:
            file.write(PNG_SIGNATURE + b"corrupt")
        with self.assertRaises(ValueError):
            other.add(path, kind="image")
        self.assertEqual(gc_orphan_images(self.store), 1)
        with open(entry.content, "rb") as file:
            self.assertEqual(file.read(), raw)
        self.assertEqual(other.image_paths(), [entry.content])

    def test_legacy_root_and_absolute_paths_untouched(self):
        save_png_bytes(PNG_SIGNATURE + b"new")
        legacy = os.path.join(data_dir(), "images", "a" * 64 + ".png")
        with open(legacy, "wb") as fh:
            fh.write(PNG_SIGNATURE + b"old")
        entry, _ = self.store.add(legacy, kind="image")
        self.assertEqual(self.store.get(entry.id).content, legacy)
        self.store.clear_all()
        self.assertEqual(gc_orphan_images(self.store), 1)
        self.assertTrue(os.path.isfile(legacy))

    def test_symlinked_namespace_cannot_target_another_library(self):
        path = save_png_bytes(PNG_SIGNATURE + b"sample")
        alias = os.path.join(self.tmp.name, "alias.db")
        os.symlink(self.store.path, alias)
        self.assertEqual(images_dir(alias), images_dir())
        other = Store(os.path.join(self.tmp.name, "other.db"))
        self.addCleanup(other.close)
        os.symlink(images_dir(), images_dir(other.path))
        self.assertEqual(gc_orphan_images(other), 0)
        with self.assertLogs("clipv.images", level="WARNING"):
            self.assertIsNone(save_png_bytes(PNG_SIGNATURE, other.path))
        self.assertTrue(os.path.exists(path))

    def test_private_directory_and_deduplicated_file(self):
        raw = PNG_SIGNATURE + b"private"
        path = save_png_bytes(raw, self.store.path)
        os.chmod(images_dir(), 0o755)
        os.chmod(path, 0o644)
        self.assertEqual(save_png_bytes(raw), path)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(images_dir()).st_mode & 0o777, 0o700)


@unittest.skipUnless(_HAS_PIXBUF, "需要 GdkPixbuf")
class ImageStoreTest(ImageTestCase):

    def test_save_dedupe_and_size(self):
        pixbuf = _make_pixbuf(16, 12)
        path1 = save_pixbuf_as_png(pixbuf)
        self.assertTrue(path1)
        self.assertTrue(path1.startswith(images_dir()))
        self.assertEqual(png_size(path1), (16, 12))
        path2 = save_pixbuf_as_png(pixbuf)  # 相同内容 → 同一文件
        self.assertEqual(path1, path2)

    def test_save_image_file(self):
        pixbuf = _make_pixbuf(10, 8, 0x0080FFFF)
        src = os.path.join(self.tmp.name, "source.png")
        pixbuf.savev(src, "png", [], [])
        saved = save_image_file(src)
        self.assertTrue(saved)
        self.assertNotEqual(saved, src)  # 转存到图片仓库
        self.assertEqual(png_size(saved), (10, 8))

    def test_save_image_file_rejects_broken(self):
        broken = os.path.join(self.tmp.name, "broken.png")
        with open(broken, "wb") as fh:
            fh.write(b"not an image")
        self.assertIsNone(save_image_file(broken))
        self.assertIsNone(save_image_file(os.path.join(self.tmp.name, "no.png")))

    def test_private_atomic_writes_and_gc_grace(self):
        path = save_pixbuf_as_png(_make_pixbuf(9, 5))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        extra = os.path.join(images_dir(), "unmanaged.png")
        with open(extra, "wb") as f:
            f.write(b"unrelated")
        gc_orphan_images(self.store, grace_seconds=15)
        self.assertTrue(os.path.exists(path))
        gc_orphan_images(self.store)
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(extra))

    def test_gc_orphan_images(self):
        referenced = save_pixbuf_as_png(_make_pixbuf(8, 8, 0xFF0000FF))
        orphan = save_pixbuf_as_png(_make_pixbuf(8, 8, 0x0000FFFF))
        self.assertNotEqual(referenced, orphan)
        self.store.add(referenced, kind="image")

        removed = gc_orphan_images(self.store)
        self.assertGreaterEqual(removed, 1)
        self.assertTrue(os.path.exists(referenced))
        self.assertFalse(os.path.exists(orphan))

        # 清空历史后原引用文件也成孤儿
        self.store.clear_all()
        gc_orphan_images(self.store)
        self.assertFalse(os.path.exists(referenced))


if __name__ == "__main__":
    unittest.main()
