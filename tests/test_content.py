"""离线分类、检索和文本转换。"""
from types import SimpleNamespace
import unittest

from clipv.content import classify, matches, transform


class ClassifyTest(unittest.TestCase):
    def test_classify(self):
        for category, values in {
                "link": ["https://example.com/path?q=中文#here", "HTTP://localhost:8080/",
                         " http://[::1]/path \n", "https://例子.测试/搜索"],
                "path": ["/不存在/文件 名", "~/项目", "./source.py", "../目录", r"C:\work\a.txt",
                         "file:///tmp/clipv%20a"],
                "sql": ["SELECT 1;", "select id,\n name FROM table_a;", "Update t set a = 2",
                        "INSERT INTO t(a) VALUES ('x')", "WITH t AS (SELECT * FROM q) SELECT * FROM t"],
                "json": ["[1, null, true]", '{"key": "value"}', "{}"],
                "color": ["#fF4", "#1234", "#00aabb", "#ff112233"],
                "text": ["", "\t\n", "{} 备注", "#12345", "#abcg", "// 注释", "/* 注释 */",
                         "a/b", "~/one\n~/two", "select a file", "[NaN]", "[1,]", "123", "null",
                         "[" * 2048 + "]" * 2047],
        }.items():
            for value in values:
                with self.subTest(value=value[:80]):
                    self.assertEqual(classify(value), category)

    def test_full_url_not_preview(self):
        url = "https://example.com/" + "a" * 9000
        self.assertEqual(classify(url), "link")
        for value in (url + " 备注", url + "\n备注", url + "\t备注", "https://", "https:///p",
                      "http://[bad", "http://a:65536/p", "http://a:b/", "http://a/\x00",
                      "https://a https://b", "ftp://example.com", "javascript:alert(1)"):
            with self.subTest(value=value[-30:]):
                self.assertEqual(classify(value), "text")


class MatchesTest(unittest.TestCase):
    def test_combined_fields(self):
        entry = SimpleNamespace(kind="text", content="Straße\n北京", category="sql", title="报表",
                                source_app="Visual Studio Code", source_class="Code.Preview",
                                note="季度汇总", group_name="工作")
        self.assertTrue(matches(entry, " STRASSE  北京\t报表 季度 工作 app:preview TYPE:SQL visual"))
        self.assertTrue(matches(entry, "app:Visual app:Code"))
        for query in ("报表 年度", "app:北京", "type:文本", "type:未知", "type:sql type:json"):
            self.assertFalse(matches(entry, query))

    def test_legacy_entries_and_image_aliases(self):
        item = SimpleNamespace(kind="text", content="https://example.com")
        self.assertTrue(matches(item, "type:链接"))
        self.assertTrue(matches(item, "type:link example"))
        self.assertTrue(matches(item, "  "))
        item.kind = "image"
        self.assertTrue(matches(item, "type:图片 图片 IMAGE type:image"))
        self.assertFalse(matches(item, "example.com"))
        self.assertFalse(matches(item, "type:链接"))


class TransformTest(unittest.TestCase):
    def test_json_preserves_duplicate_keys_numbers_and_escapes(self):
        compact = r'{"大数":1.234567890123456789e+999,"大数":-0,"嵌套":[{},[],"a \",:}\\ b",false]}'
        pretty = transform(compact, "json_pretty")
        self.assertIn('\n  "嵌套": [\n    {},\n    [],', pretty)
        self.assertEqual(transform(pretty, "json_compact"), compact)
        huge = "[" + "9" * 6000 + "]"
        self.assertEqual(transform(huge, "json_compact"), huge)

    def test_invalid_json_fails_explicitly(self):
        for text in ("", "{x:1}", "[1,]", "[Infinity]", "[" * 2048 + "]" * 2048):
            with self.assertRaisesRegex(ValueError, "JSON"):
                transform(text, "json_pretty")
        with self.assertRaises(ValueError):
            transform("text", "unknown")

    def test_lines_and_case(self):
        self.assertEqual(transform("  a\r\n  \r\n b\r\n", "remove_blank"), "  a\r\n b\r\n")
        self.assertEqual(transform("a\nb\nA\na", "dedupe"), "a\nb\nA")
        self.assertEqual(transform("a\r\nb\r\na\r\n", "dedupe"), "a\r\nb\r\n")
        self.assertEqual(transform("  a\n  b \n", "trim"), "a\n  b")
        self.assertEqual(transform("ß中文", "upper"), "SS中文")
        self.assertEqual(transform("Ä文", "lower"), "ä文")
