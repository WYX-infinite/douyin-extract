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

    def test_extractor_uses_canonical_video_url_for_modal_id(self) -> None:
        from unittest.mock import patch
        from douyin_cli.config import AppConfig
        from douyin_cli.extractor import extract_video_metadata

        raw = "https://www.douyin.com/user/self?from_tab_name=main&modal_id=7716110865052880147&showTab=favorite_collection"
        parsed = parse_douyin_input(raw)
        assert parsed is not None
        captured_cmd = []

        class FakeProc:
            returncode = 0
            stderr = ""
            stdout = (
                '{"video_id":"7716110865052880147","resolved_url":"https://www.douyin.com/video/7716110865052880147",'
                '"title":"ok","auth_state":"ok","cdn_urls":["https://v.douyinvod.com/a.mp4"]}'
            )

        def fake_run(cmd, **_kwargs):
            captured_cmd.extend(cmd)
            return FakeProc()

        with patch("douyin_cli.extractor.subprocess.run", side_effect=fake_run):
            meta = extract_video_metadata(parsed, AppConfig())

        url_idx = captured_cmd.index("--url")
        self.assertEqual(captured_cmd[url_idx + 1], "https://www.douyin.com/video/7716110865052880147")
        self.assertEqual(meta.original_url, raw)
        self.assertEqual(meta.canonical_url, "https://www.douyin.com/video/7716110865052880147")

    def test_choose_download_candidates_prefers_lowest_bitrate_muxed_mp4(self) -> None:
        from douyin_cli.extractor import VideoMetadata, choose_download_candidates

        meta = VideoMetadata(
            video_id="1",
            original_url="u",
            resolved_url="u",
            canonical_url="u",
            title="t",
            cdn_urls=[
                "https://v26-web.douyinvod.com/a/media-video-hvc1/?mime_type=video_mp4&br=100",
                "https://v26-web.douyinvod.com/b/?mime_type=video_mp4&br=765",
                "https://sf6-cdn-tos.douyinstatic.com/obj/ies-music/1.mp3",
                "https://v26-web.douyinvod.com/c/?mime_type=video_mp4&br=168",
            ],
        )
        ordered = choose_download_candidates(meta)
        self.assertIn("br=168", ordered[0])
        self.assertIn("br=765", ordered[1])
        self.assertTrue(ordered[2].endswith(".mp3"))
        self.assertIn("media-video-hvc1", ordered[3])

    def test_extractor_passes_headed_and_auth_wait_flags(self) -> None:
        from unittest.mock import patch
        from douyin_cli.config import AppConfig
        from douyin_cli.extractor import extract_video_metadata

        parsed = parse_douyin_input("https://www.douyin.com/video/7659992168413486207")
        assert parsed is not None
        captured_cmd = []

        class FakeProc:
            returncode = 0
            stderr = ""
            stdout = (
                '{"video_id":"7659992168413486207","resolved_url":"https://www.douyin.com/video/7659992168413486207",'
                '"title":"ok","auth_state":"ok","cdn_urls":["https://v.douyinvod.com/a.mp4"]}'
            )

        def fake_run(cmd, **_kwargs):
            captured_cmd.extend(cmd)
            return FakeProc()

        with patch("douyin_cli.extractor.subprocess.run", side_effect=fake_run):
            extract_video_metadata(parsed, AppConfig(), headed=True)

        self.assertIn("--headed", captured_cmd)
        self.assertIn("--auth-wait", captured_cmd)


if __name__ == "__main__":
    unittest.main()
