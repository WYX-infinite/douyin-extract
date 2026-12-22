"""Single-video and batch orchestration with deduplication, cookie preflight, and failure reports."""

from __future__ import annotations

import json
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .config import AppConfig
from .cookie_manager import inspect_cookies
from .downloader import download_video, extract_wav, get_ffmpeg
from .extractor import CookieAuthError, VideoMetadata, choose_download_candidates, extract_video_metadata
from .obsidian_exporter import export_to_obsidian, find_existing_in_vault
from .transcriber import (
    FatalTranscriptionAPIError,
    TranscriptResult,
    TranscriptSegment,
    transcribe_with_siliconflow,
    transcribe_with_whisper,
)
from .url_parser import ParsedDouyinInput


@dataclass
class ItemRunResult:
    input_url: str
    video_id: str
    title: str
    status: str  # ok | skipped | partial | auth_required | failed
    message: str
    transcript_json: str = ""
    clipping_path: str = ""
    raw_dir: str = ""
    failed_chunks: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def save_local_artifacts(work_dir: Path, result: TranscriptResult) -> Path:
    work_dir.mkdir(parents=True, exist_ok=True)
    vid = result.metadata.video_id or "result"
    (work_dir / "metadata.json").write_text(
        json.dumps(result.metadata.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (work_dir / "segments.json").write_text(
        json.dumps(result.to_segments_json(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    transcript_path = work_dir / f"transcript_{vid}.json"
    transcript_path.write_text(
        json.dumps(result.to_transcript_json(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return transcript_path


def load_cached_result(work_dir: Path, video_id: str) -> TranscriptResult:
    transcript_path = work_dir / f"transcript_{video_id}.json"
    if not transcript_path.exists():
        raise FileNotFoundError(f"未找到本地缓存转录文件: {transcript_path}")
    tdata = json.loads(transcript_path.read_text(encoding="utf-8"))
    meta_path = work_dir / "metadata.json"
    if meta_path.exists():
        mdata = json.loads(meta_path.read_text(encoding="utf-8"))
        meta = VideoMetadata.from_dict(mdata)
    else:
        meta = VideoMetadata.from_dict(tdata)

    segments: list[TranscriptSegment] = []
    seg_path = work_dir / "segments.json"
    if seg_path.exists():
        for raw in json.loads(seg_path.read_text(encoding="utf-8")):
            segments.append(
                TranscriptSegment(
                    index=int(raw.get("index", 0)),
                    start_sec=float(raw.get("start_sec", 0.0)),
                    end_sec=float(raw.get("end_sec", 0.0)),
                    status=str(raw.get("status", "ok")),
                    raw_text=str(raw.get("raw_text", "")),
                    lines=list(raw.get("lines", [])),
                )
            )

    return TranscriptResult(
        metadata=meta,
        duration_sec=float(tdata.get("duration_sec", 0.0)),
        engine=str(tdata.get("engine", "siliconflow")),
        model=str(tdata.get("model", "")),
        chunk_sec=int(tdata.get("chunk_sec", 30)),
        total_chunks=int(tdata.get("total_chunks", len(segments))),
        successful_chunks=int(tdata.get("successful_chunks", len(segments))),
        failed_chunks=int(tdata.get("failed_chunks", 0)),
        segments=segments,
        transcript=list(tdata.get("transcript", [])),
    )


def process_single_video(
    parsed: ParsedDouyinInput,
    config: AppConfig,
    engine: str | None = None,
    export_obsidian: bool = True,
    sync_vault: bool | None = None,
    force: bool = False,
    skip_download: bool = False,
    chunk_sec: int | None = None,
    headed: bool | None = None,
) -> ItemRunResult:
    """Run full pipeline for a single Douyin link: precheck -> extract -> download -> transcribe -> export."""
    vault_root = config.obsidian_vault_path
    if export_obsidian and not force and config.obsidian.skip_existing and parsed.video_id and vault_root and vault_root.exists():
        existing = find_existing_in_vault(vault_root, parsed.video_id, config)
        if existing is not None:
            return ItemRunResult(
                input_url=parsed.url,
                video_id=parsed.video_id,
                title="",
                status="skipped",
                message=f"知识库已存在记录，跳过（加 --force 可覆盖）: {existing}",
                clipping_path=str(existing) if existing.is_file() else "",
                raw_dir=str(existing) if existing.is_dir() else "",
            )

    cookie_report = inspect_cookies(config.cookies_file_path)
    if cookie_report.status in ("missing", "expired"):
        _log(f"[warn] Cookie 状态为 {cookie_report.status}: {'; '.join(cookie_report.issues)}")

    probe_dir = config.work_dir_path / (parsed.video_id or "pending")
    probe_dir.mkdir(parents=True, exist_ok=True)
    meta = extract_video_metadata(parsed, config, out_json=probe_dir / "video_info.json", headed=headed)
    vid = meta.video_id or parsed.video_id or "unknown"

    work_dir = config.work_dir_path / vid
    work_dir.mkdir(parents=True, exist_ok=True)
    if probe_dir != work_dir and (probe_dir / "video_info.json").exists():
        (work_dir / "video_info.json").write_text(
            (probe_dir / "video_info.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )

    # Check vault dedup again after short link resolved to real video_id
    if export_obsidian and not force and config.obsidian.skip_existing and vid != "unknown" and vault_root and vault_root.exists():
        existing = find_existing_in_vault(vault_root, vid, config)
        if existing is not None:
            return ItemRunResult(
                input_url=parsed.url,
                video_id=vid,
                title=meta.title,
                status="skipped",
                message=f"知识库已存在记录，跳过: {existing}",
                clipping_path=str(existing) if existing.is_file() else "",
                raw_dir=str(existing) if existing.is_dir() else "",
            )

    video_path = work_dir / "video.mp4"
    wav_path = work_dir / "audio.wav"

    if skip_download and video_path.exists() and video_path.stat().st_size > 10_000:
        _log(f"[1/3] 复用已下载视频: {video_path}")
    else:
        candidates = choose_download_candidates(meta)
        if not candidates:
            raise RuntimeError("未能获取到可下载的视频直链（可能是风控或页面结构变化）。")
        _log(f"[1/3] 下载视频（候选直链 {len(candidates)} 条）...")
        download_video(candidates, video_path)

    ffmpeg = get_ffmpeg()
    if wav_path.exists() and wav_path.stat().st_size > 10_000:
        _log(f"[2/3] 复用已提取音频: {wav_path}")
    else:
        _log("[2/3] 提取 16kHz 单声道 WAV...")
        extract_wav(video_path, wav_path, ffmpeg)

    chosen_engine = (engine or config.transcription.default_engine).lower()
    if chosen_engine == "whisper":
        result = transcribe_with_whisper(wav_path, meta, config)
    else:
        try:
            result = transcribe_with_siliconflow(
                wav_path=wav_path,
                metadata=meta,
                work_dir=work_dir,
                config=config,
                chunk_sec=chunk_sec,
            )
        except FatalTranscriptionAPIError as exc:
            if config.transcription.auto_fallback_to_whisper and engine is None:
                _log(f"[warn] {exc}")
                _log("[fallback] 自动切换到本地 Whisper 进行转录...")
                result = transcribe_with_whisper(wav_path, meta, config)
            else:
                raise

    transcript_json = save_local_artifacts(work_dir, result)

    clipping_str = ""
    raw_dir_str = ""
    export_msg = ""
    if export_obsidian:
        outcome = export_to_obsidian(result, config, force=force, sync_vault=sync_vault)
        if outcome.clipping_path:
            clipping_str = str(outcome.clipping_path)
        if outcome.raw_dir:
            raw_dir_str = str(outcome.raw_dir)
        if not outcome.exported:
            export_msg = f"（未导出 Obsidian: {outcome.reason}）"

    status = "ok" if result.failed_chunks == 0 else "partial"
    msg = (
        f"转录 {len(result.transcript)} 行（{result.successful_chunks}/{result.total_chunks} 段成功）{export_msg}"
    )
    return ItemRunResult(
        input_url=parsed.url,
        video_id=vid,
        title=meta.title,
        status=status,
        message=msg,
        transcript_json=str(transcript_json),
        clipping_path=clipping_str,
        raw_dir=raw_dir_str,
        failed_chunks=result.failed_chunks,
    )


def run_batch(
    items: list[ParsedDouyinInput],
    config: AppConfig,
    engine: str | None = None,
    export_obsidian: bool = True,
    sync_vault: bool | None = None,
    force: bool = False,
    chunk_sec: int | None = None,
    delay_seconds: float = 2.0,
    failed_out_path: Path | None = None,
    processor=None,
    headed: bool | None = None,
) -> list[ItemRunResult]:
    """Process a batch of Douyin inputs with error isolation, auth-gate early stop, and failed URL export."""
    fn = processor or process_single_video
    results: list[ItemRunResult] = []
    failed_urls: list[str] = []

    for idx, item in enumerate(items):
        _log(f"\n=== [{idx + 1}/{len(items)}] {item.url} ===")
        try:
            call_kwargs: dict[str, Any] = {
                "parsed": item,
                "config": config,
                "engine": engine,
                "export_obsidian": export_obsidian,
                "sync_vault": sync_vault,
                "force": force,
                "chunk_sec": chunk_sec,
            }
            if headed is not None:
                call_kwargs["headed"] = headed
            res = fn(**call_kwargs)
            results.append(res)
            if res.status in ("failed", "partial", "auth_required"):
                failed_urls.append(item.url)
        except CookieAuthError as exc:
            _log(f"[auth] 触发登录/验证，中止剩余批量任务: {exc.reason}")
            results.append(
                ItemRunResult(
                    input_url=item.url,
                    video_id=item.video_id,
                    title="",
                    status="auth_required",
                    message=exc.reason,
                )
            )
            failed_urls.append(item.url)
            # Mark remaining URLs so user can re-run them cleanly after refreshing cookies
            for rem in items[idx + 1 :]:
                results.append(
                    ItemRunResult(
                        input_url=rem.url,
                        video_id=rem.video_id,
                        title="",
                        status="auth_required",
                        message="因前序视频触发验证而暂停，刷新 Cookie 后可重跑 failed_urls.txt",
                    )
                )
                failed_urls.append(rem.url)
            break
        except Exception as exc:
            _log(f"[error] 处理失败: {exc}")
            results.append(
                ItemRunResult(
                    input_url=item.url,
                    video_id=item.video_id,
                    title="",
                    status="failed",
                    message=str(exc),
                )
            )
            failed_urls.append(item.url)

        if idx < len(items) - 1 and delay_seconds > 0:
            time.sleep(delay_seconds)

    if failed_urls:
        out_file = failed_out_path or (config.project_root / "failed_urls.txt")
        out_file.write_text("\n".join(failed_urls) + "\n", encoding="utf-8")
        _log(f"\n[batch] 共 {len(failed_urls)} 条失败/待重跑链接已写入: {out_file}")

    return results
