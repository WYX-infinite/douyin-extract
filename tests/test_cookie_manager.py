"""Unit tests for Netscape cookie parsing and health evaluation."""

import tempfile
import time
import unittest
from pathlib import Path

from douyin_cli.cookie_manager import inspect_cookies


class CookieManagerTest(unittest.TestCase):
    def test_missing_cookie_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report = inspect_cookies(Path(tmp) / "missing.txt")
            self.assertEqual(report.status, "missing")
            self.assertFalse(report.exists)

    def test_healthy_cookies_with_login(self) -> None:
        now = 1_800_000_000
        future = now + 86400 * 30
        content = "\n".join(
            [
                "# Netscape HTTP Cookie File",
                f".douyin.com\tTRUE\t/\tTRUE\t{future}\tttwid\tval1",
                f".douyin.com\tTRUE\t/\tTRUE\t{future}\ts_v_web_id\tval2",
                f".douyin.com\tTRUE\t/\tTRUE\t{future}\tsessionid\tval3",
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cookies.txt"
            p.write_text(content, encoding="utf-8")
            # Set mtime to match simulated `now`
            import os

            os.utime(p, (now, now))
            report = inspect_cookies(p, now_ts=now)
            self.assertEqual(report.status, "ok")
            self.assertTrue(report.has_login_session)
            self.assertEqual(report.valid_cookies, 3)
            self.assertEqual(report.expired_cookies, 0)

    def test_expired_core_cookie_detected(self) -> None:
        now = time.time()
        past = int(now - 3600)
        future = int(now + 86400)
        content = "\n".join(
            [
                "# Netscape HTTP Cookie File",
                f".douyin.com\tTRUE\t/\tTRUE\t{past}\tttwid\toldval",
                f".douyin.com\tTRUE\t/\tTRUE\t{future}\ts_v_web_id\tval2",
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cookies.txt"
            p.write_text(content, encoding="utf-8")
            report = inspect_cookies(p, now_ts=now)
            self.assertEqual(report.status, "expired")
            self.assertIn("ttwid", report.expired_core_cookies)


if __name__ == "__main__":
    unittest.main()
