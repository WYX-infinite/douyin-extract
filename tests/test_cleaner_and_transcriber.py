"""Unit tests for SenseVoice cleanup, safe filenames, and resumable chunk retry ordering."""

import json
import tempfile
import unittest
from pathlib import Path

from douyin_cli.cleaner import clean_sensevoice_text, sanitize_filename
from douyin_cli.config import AppConfig
from douyin_cli.extractor import VideoMetadata
from douyin_cli.transcriber import FatalTranscriptionAPIError, _call_siliconflow_chunk, transcribe_with_siliconflow


class CleanerAndTranscriberTest(unittest.TestCase):
    def test_clean_sensevoice_tags_and_punct(self) -> None:
        raw = "<|zh|><|NEUTRAL|><|Speech|>🎼你好世界！  <|Laughter|> 。 第二句？...😡"
        lines = clean_sensevoice_text(raw)
        self.assertEqual(lines, ["你好世界！", "第二句？"])

    def test_sanitize_filename_removes_hashtags_and_illegal_chars(self) -> None:
        name = sanitize_filename('如何做好:后端/面试? #程序员 #求职', fallback_id="123456")
        self.assertEqual(name, "如何做好后端面试")

    def test_resumable_transcriber_retries_failed_chunk_and_preserves_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wav_path = tmp_path / "audio.wav"
            wav_path.write_bytes(b"RIFF" + b"\x00" * 1024)
            work_dir = tmp_path / "work"
            work_dir.mkdir()

            meta = VideoMetadata(
                video_id="7660875303849583035",
                original_url="https://www.douyin.com/video/7660875303849583035",
                resolved_url="https://www.douyin.com/video/7660875303849583035",
                canonical_url="https://www.douyin.com/video/7660875303849583035",
                title="测试视频",
                author="测试作者",
            )
            cfg = AppConfig(project_root=tmp_path)

            def fake_split(_wav: Path, _start: float, _dur: float, out: Path) -> bool:
                out.write_bytes(b"0" * 600)
                return True

            # Run 1: chunk 1 fails, chunks 0 and 2 succeed
            run1_calls: list[str] = []

            def chunk_fn_run1(chunk_path: Path):
                run1_calls.append(chunk_path.name)
                if chunk_path.name == "chunk_1.wav":
                    return False, "", []
                idx = chunk_path.stem.split("_")[1]
                return True, f"第{idx}段内容。", [f"第{idx}段内容。"]

            res1 = transcribe_with_siliconflow(
                wav_path=wav_path,
                metadata=meta,
                work_dir=work_dir,
                config=cfg,
                chunk_sec=30,
                chunk_fn=chunk_fn_run1,
                duration_override=85.0,  # 3 chunks: 0, 1, 2
                split_fn=fake_split,
            )
            self.assertEqual(res1.total_chunks, 3)
            self.assertEqual(res1.successful_chunks, 2)
            self.assertEqual(res1.failed_chunks, 1)
            self.assertTrue((work_dir / "progress.json").exists())

            # Run 2: ONLY chunk 1 should be retried, and final lines must be strictly [0, 1, 2]
            run2_calls: list[str] = []

            def chunk_fn_run2(chunk_path: Path):
                run2_calls.append(chunk_path.name)
                return True, "第1段补全。", ["第1段补全。"]

            res2 = transcribe_with_siliconflow(
                wav_path=wav_path,
                metadata=meta,
                work_dir=work_dir,
                config=cfg,
                chunk_sec=30,
                chunk_fn=chunk_fn_run2,
                duration_override=85.0,
                split_fn=fake_split,
            )
            self.assertEqual(run2_calls, ["chunk_1.wav"])
            self.assertEqual(res2.failed_chunks, 0)
            self.assertEqual(res2.successful_chunks, 3)
            self.assertEqual(res2.transcript, ["第0段内容。", "第1段补全。", "第2段内容。"])
            self.assertFalse((work_dir / "progress.json").exists())

    def test_siliconflow_fails_fast_on_402(self) -> None:
        from unittest.mock import patch

        class Fake402:
            status_code = 402
            text = '{"message":"Insufficient balance"}'

        call_count = 0

        def fake_post(*_args, **_kwargs):
            nonlocal call_count
            call_count += 1
            return Fake402()

        with tempfile.TemporaryDirectory() as tmp:
            chunk = Path(tmp) / "c.wav"
            chunk.write_bytes(b"0" * 100)
            with patch("douyin_cli.transcriber.requests.post", side_effect=fake_post):
                with self.assertRaises(FatalTranscriptionAPIError) as ctx:
                    _call_siliconflow_chunk(chunk, "k", "https://example.com", "m", 3, [1, 2])
            self.assertEqual(ctx.exception.status_code, 402)
            self.assertEqual(call_count, 1)

    def test_whisper_passes_simplified_chinese_initial_prompt(self) -> None:
        import sys
        import types
        from unittest.mock import patch
        from douyin_cli.transcriber import transcribe_with_whisper

        captured: dict = {}

        class FakeModel:
            def transcribe(self, _path, **kwargs):
                captured.update(kwargs)
                return {"segments": [{"start": 0.0, "end": 2.5, "text": "你好，这是简体测试。"}]}

        fake_whisper = types.SimpleNamespace(load_model=lambda *_a, **_kw: FakeModel())
        meta = VideoMetadata(
            video_id="7615164661280951552",
            original_url="https://www.douyin.com/video/7615164661280951552",
            resolved_url="https://www.douyin.com/video/7615164661280951552",
            canonical_url="https://www.douyin.com/video/7615164661280951552",
            title="简体测试",
        )
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "a.wav"
            wav.write_bytes(b"0" * 100)
            with (
                patch.dict(sys.modules, {"whisper": fake_whisper}),
                patch("douyin_cli.transcriber.get_ffmpeg", return_value="ffmpeg"),
                patch("douyin_cli.transcriber.get_duration", return_value=2.5),
            ):
                res = transcribe_with_whisper(wav, meta, AppConfig(project_root=Path(tmp)))

        self.assertEqual(captured.get("language"), "Chinese")
        self.assertEqual(captured.get("initial_prompt"), "以下是普通话的句子。")
        self.assertEqual(res.transcript, ["你好，这是简体测试。"])


if __name__ == "__main__":
    unittest.main()
