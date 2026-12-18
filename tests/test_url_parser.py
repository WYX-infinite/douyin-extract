"""Unit tests for Douyin URL / share-text parsing and batch deduplication."""

import tempfile
import unittest
from pathlib import Path

from douyin_cli.url_parser import (
    parse_douyin_input,
    parse_inputs_from_file,
    parse_inputs_from_lines,
)


class UrlParserTest(unittest.TestCase):
    def test_standard_video_url(self) -> None:
        p = parse_douyin_input("https://www.douyin.com/video/7660875303849583035")
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p.video_id, "7660875303849583035")
        self.assertEqual(p.canonical_url, "https://www.douyin.com/video/7660875303849583035")
        self.assertFalse(p.is_short_link)

    def test_modal_id_favorite_url(self) -> None:
        raw = "https://www.douyin.com/user/self?modal_id=7653383456415583526&showTab=favorite_collection"
        p = parse_douyin_input(raw)
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p.video_id, "7653383456415583526")
        self.assertEqual(p.url, raw)
        self.assertEqual(p.canonical_url, "https://www.douyin.com/video/7653383456415583526")

    def test_mobile_share_snippet_short_link(self) -> None:
        raw = "4.12 复制打开抖音，看看【某博主的作品】 https://v.douyin.com/iRNB2X5/ 03/12 K@j.cA"
        p = parse_douyin_input(raw)
        self.assertIsNotNone(p)
        assert p is not None
        self.assertTrue(p.is_short_link)
        self.assertEqual(p.url, "https://v.douyin.com/iRNB2X5/")
        self.assertEqual(p.video_id, "")

    def test_numeric_id_only(self) -> None:
        p = parse_douyin_input("7665892854485090634")
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p.video_id, "7665892854485090634")
        self.assertEqual(p.canonical_url, "https://www.douyin.com/video/7665892854485090634")

    def test_reject_non_douyin_url(self) -> None:
        self.assertIsNone(parse_douyin_input("https://example.com/video/1234567890123"))
        self.assertIsNone(parse_douyin_input("just plain text"))

    def test_batch_dedup_and_comments(self) -> None:
        lines = [
            "# comment line",
            "",
            "https://www.douyin.com/video/7660875303849583035",
            "https://www.douyin.com/user/self?modal_id=7660875303849583035&foo=1",
            "分享 https://v.douyin.com/abc123/ 复制打开",
            "https://v.douyin.com/abc123/",
        ]
        items = parse_inputs_from_lines(lines)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].video_id, "7660875303849583035")
        self.assertEqual(items[1].url, "https://v.douyin.com/abc123/")

    def test_parse_from_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "urls.txt"
            p.write_text("# list\n7660875303849583035\n7665892854485090634\n", encoding="utf-8")
            items = parse_inputs_from_file(p)
            self.assertEqual([i.video_id for i in items], ["7660875303849583035", "7665892854485090634"])


if __name__ == "__main__":
    unittest.main()
