"""Unit tests for Obsidian vault exporting (isolated temp vault) and batch runner fault tolerance."""

import json
import tempfile
import unittest
from pathlib import Path

from douyin_cli.batch_runner import ItemRunResult, run_batch
from douyin_cli.config import AppConfig, PathsConfig
from douyin_cli.extractor import CookieAuthError, VideoMetadata
from douyin_cli.obsidian_exporter import export_to_obsidian, find_existing_in_vault
from douyin_cli.transcriber import TranscriptResult, TranscriptSegment
from douyin_cli.url_parser import parse_inputs_from_lines


def _make_sample_result(video_id: str = "7660875303849583035") -> TranscriptResult:
    meta = VideoMetadata(
        video_id=video_id,
        original_url=f"https://www.douyin.com/user/self?modal_id={video_id}",
        resolved_url=f"https://www.douyin.com/video/{video_id}",
        canonical_url=f"https://www.douyin.com/video/{video_id}",
        title="如何写出清晰代码#编程 #工程",
        desc="讲清楚模块拆分和边界设计。",
        author="测试工程师",
        published="2026-10-01 18:00",
    )
    return TranscriptResult(
        metadata=meta,
        duration_sec=65.5,
        engine="siliconflow",
        model="FunAudioLLM/SenseVoiceSmall",
        chunk_sec=30,
        total_chunks=3,
        successful_chunks=3,
        failed_chunks=0,
        segments=[
            TranscriptSegment(0, 0.0, 30.0, "ok", "第一句。", ["第一句。"]),
            TranscriptSegment(1, 30.0, 60.0, "ok", "第二句。", ["第二句。"]),
            TranscriptSegment(2, 60.0, 65.5, "ok", "第三句。", ["第三句。"]),
        ],
        transcript=["第一句。", "第二句。", "第三句。"],
    )


class ObsidianExporterAndBatchTest(unittest.TestCase):
    def _create_temp_vault(self, root: Path) -> Path:
        vault = root / "vault"
        (vault / "Clippings" / "_archive").mkdir(parents=True)
        (vault / "wiki" / "articles").mkdir(parents=True)
        (vault / "raw" / "douyin").mkdir(parents=True)
        (vault / "wiki" / "INDEX.md").write_text(
            "# 知识库索引\n\n## 技术\n- [[wiki/articles/旧文章]] — 摘要\n\n## 📋 待整理\n- [[Clippings/已有剪藏]] — 待编译\n\n## 🛠 系统文件\n- [[CLAUDE.md]]\n",
            encoding="utf-8",
        )
        (vault / "log.md").write_text(
            "# 知识库变更日志\n\n| 时间 | 操作 | 变更文件 | 摘要 |\n|------|------|---------|------|\n",
            encoding="utf-8",
        )
        return vault

    def test_export_creates_raw_clipping_and_syncs_index_and_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault = self._create_temp_vault(root)
            cfg = AppConfig(
                project_root=root,
                paths=PathsConfig(obsidian_vault=str(vault)),
            )
            result = _make_sample_result()

            outcome = export_to_obsidian(result, cfg)
            self.assertTrue(outcome.exported)
            self.assertFalse(outcome.skipped)
            self.assertTrue(outcome.index_updated)
            self.assertTrue(outcome.log_updated)

            assert outcome.clipping_path is not None
            assert outcome.raw_dir is not None
            self.assertTrue(outcome.clipping_path.exists())
            self.assertEqual(outcome.clipping_path.name, "如何写出清晰代码.md")

            md = outcome.clipping_path.read_text(encoding="utf-8")
            self.assertIn('video_id: "7660875303849583035"', md)
            self.assertIn('original_source: "https://www.douyin.com/user/self?modal_id=7660875303849583035"', md)
            self.assertIn("第一句。", md)

            self.assertTrue((outcome.raw_dir / "metadata.json").exists())
            self.assertTrue((outcome.raw_dir / "segments.json").exists())
            self.assertTrue((outcome.raw_dir / "transcript_7660875303849583035.json").exists())
            segs = json.loads((outcome.raw_dir / "segments.json").read_text(encoding="utf-8"))
            self.assertEqual(len(segs), 3)

            index_text = (vault / "wiki" / "INDEX.md").read_text(encoding="utf-8")
            self.assertIn("[[Clippings/如何写出清晰代码]]", index_text)
            self.assertIn("## 🛠 系统文件", index_text)

            log_text = (vault / "log.md").read_text(encoding="utf-8")
            self.assertIn("| 采集 |", log_text)

            # Second run without --force should skip cleanly
            outcome2 = export_to_obsidian(result, cfg)
            self.assertFalse(outcome2.exported)
            self.assertTrue(outcome2.skipped)

            # Forced run should not duplicate INDEX entry
            outcome3 = export_to_obsidian(result, cfg, force=True)
            self.assertTrue(outcome3.exported)
            self.assertFalse(outcome3.index_updated)
            self.assertEqual(
                (vault / "wiki" / "INDEX.md").read_text(encoding="utf-8").count("[[Clippings/如何写出清晰代码]]"),
                1,
            )

    def test_detects_existing_in_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault = self._create_temp_vault(root)
            archived = vault / "Clippings" / "_archive" / "旧笔记.md"
            archived.write_text('---\nvideo_id: "9999999999999999999"\n---\n', encoding="utf-8")
            cfg = AppConfig(project_root=root, paths=PathsConfig(obsidian_vault=str(vault)))
            found = find_existing_in_vault(vault, "9999999999999999999", cfg)
            self.assertEqual(found, archived)

    def test_batch_runner_isolates_failure_and_pauses_on_auth_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(project_root=root)
            items = parse_inputs_from_lines(
                [
                    "https://www.douyin.com/video/1111111111111111111",
                    "https://www.douyin.com/video/2222222222222222222",
                    "https://www.douyin.com/video/3333333333333333333",
                    "https://www.douyin.com/video/4444444444444444444",
                ]
            )

            def fake_processor(parsed, **_kwargs):
                if parsed.video_id == "1111111111111111111":
                    return ItemRunResult(parsed.url, parsed.video_id, "ok1", "ok", "done")
                if parsed.video_id == "2222222222222222222":
                    raise RuntimeError("transient network error")
                if parsed.video_id == "3333333333333333333":
                    raise CookieAuthError("verification_required", "需要人工验证")
                raise AssertionError("4th item should not execute after auth gate")

            failed_file = root / "failed.txt"
            results = run_batch(
                items=items,
                config=cfg,
                delay_seconds=0,
                failed_out_path=failed_file,
                processor=fake_processor,
            )
            self.assertEqual([r.status for r in results], ["ok", "failed", "auth_required", "auth_required"])
            self.assertTrue(failed_file.exists())
            saved_failed = failed_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(saved_failed), 3)


if __name__ == "__main__":
    unittest.main()
