"""Audio transcription engines: SiliconFlow SenseVoice (chunked + resumable) and local Whisper."""

from __future__ import annotations

import json
import math
import os
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

import requests

from .cleaner import clean_sensevoice_text
from .config import AppConfig, get_siliconflow_api_key
from .downloader import get_duration, get_ffmpeg, split_wav
from .extractor import VideoMetadata


@dataclass
class TranscriptSegment:
    index: int
    start_sec: float
    end_sec: float
    status: str  # ok | failed | skipped
    raw_text: str
    lines: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TranscriptResult:
    metadata: VideoMetadata
    duration_sec: float
    engine: str
    model: str
    chunk_sec: int
    total_chunks: int
    successful_chunks: int
    failed_chunks: int
    segments: list[TranscriptSegment]
    transcript: list[str]

    def to_transcript_json(self) -> dict[str, Any]:
        return {
            "video_id": self.metadata.video_id,
            "title": self.metadata.title,
            "author": self.metadata.author,
            "url": self.metadata.canonical_url,
            "original_url": self.metadata.original_url,
            "published": self.metadata.published,
            "description": self.metadata.desc,
            "duration_sec": round(self.duration_sec, 3),
            "engine": self.engine,
            "model": self.model,
            "chunk_sec": self.chunk_sec,
            "total_chunks": self.total_chunks,
            "successful_chunks": self.successful_chunks,
            "failed_chunks": self.failed_chunks,
            "transcript": self.transcript,
        }

    def to_segments_json(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in self.segments]


FATAL_API_STATUS_CODES = {401, 402, 403}


class FatalTranscriptionAPIError(RuntimeError):
    """Raised on non-retryable API billing/auth errors (401/402/403)."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _call_siliconflow_chunk(
    chunk_path: Path,
    api_key: str,
    api_url: str,
    model: str,
    max_retries: int,
    backoff: list[int],
) -> tuple[bool, str, list[str]]:
    headers = {"Authorization": f"Bearer {api_key}"}
    for attempt in range(max_retries):
        try:
            with chunk_path.open("rb") as fh:
                resp = requests.post(
                    api_url,
                    headers=headers,
                    files={"file": (chunk_path.name, fh, "audio/wav")},
                    data={"model": model},
                    timeout=120,
                )
            if resp.status_code == 200:
                raw_text = str(resp.json().get("text", ""))
                return True, raw_text, clean_sensevoice_text(raw_text)
            if resp.status_code in FATAL_API_STATUS_CODES:
                detail = (resp.text or "").strip()[:200]
                raise FatalTranscriptionAPIError(
                    resp.status_code,
                    f"SiliconFlow API 返回不可重试错误 HTTP {resp.status_code}（请检查 Key 或账户余额）: {detail}",
                )
            _log(f"    API 返回 {resp.status_code}（第 {attempt + 1}/{max_retries} 次）")
        except requests.RequestException as exc:
            _log(f"    请求异常: {exc}（第 {attempt + 1}/{max_retries} 次）")

        if attempt < max_retries - 1:
            wait = backoff[min(attempt, len(backoff) - 1)] if backoff else 3
            time.sleep(wait)

    return False, "", []


def _load_progress(progress_path: Path) -> dict[str, dict[str, Any]]:
    if not progress_path.exists():
        return {}
    try:
        data = json.loads(progress_path.read_text(encoding="utf-8"))
        chunks = data.get("chunks") if isinstance(data, dict) else None
        if isinstance(chunks, dict):
            return chunks
        # Backwards compatibility with legacy progress.json shape
        legacy = data.get("completed_chunks") if isinstance(data, dict) else None
        if isinstance(legacy, dict):
            return legacy
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_progress(progress_path: Path, chunks: dict[str, dict[str, Any]]) -> None:
    progress_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = progress_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"chunks": chunks}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(progress_path)


def transcribe_with_siliconflow(
    wav_path: Path,
    metadata: VideoMetadata,
    work_dir: Path,
    config: AppConfig,
    chunk_sec: int | None = None,
    chunk_fn: Callable[[Path], tuple[bool, str, list[str]]] | None = None,
    duration_override: float | None = None,
    split_fn: Callable[[Path, float, float, Path], bool] | None = None,
) -> TranscriptResult:
    """Chunked SiliconFlow transcription with true failure retry and deterministic ordering."""
    tcfg = config.transcription
    effective_chunk_sec = chunk_sec or tcfg.chunk_seconds
    api_key = ""
    if chunk_fn is None:
        api_key, _ = get_siliconflow_api_key(config.project_root)
        if not api_key:
            raise RuntimeError(
                "未找到 SILICONFLOW_API_KEY。请在环境变量、.env 或 .claude/settings.local.json 中配置，或改用 --engine whisper。"
            )

    ffmpeg = "" if (duration_override is not None and split_fn is not None) else get_ffmpeg()
    total_sec = duration_override if duration_override is not None else get_duration(wav_path, ffmpeg)
    if total_sec <= 0:
        raise RuntimeError(f"无法获取音频时长: {wav_path}")

    total_chunks = max(1, math.ceil(total_sec / effective_chunk_sec))
    progress_path = work_dir / "progress.json"
    saved_chunks = _load_progress(progress_path)

    already_ok = sum(1 for v in saved_chunks.values() if isinstance(v, dict) and v.get("status") == "ok")
    _log(f"[transcribe] SiliconFlow {total_chunks} 段（每段 {effective_chunk_sec}s，已成功 {already_ok} 段）")

    for i in range(total_chunks):
        key = str(i)
        prev = saved_chunks.get(key)
        # Only skip chunks that previously SUCCEEDED; failed chunks are automatically retried!
        if isinstance(prev, dict) and prev.get("status") == "ok":
            continue

        start_sec = float(i * effective_chunk_sec)
        end_sec = float(min(start_sec + effective_chunk_sec, total_sec))
        actual_dur = max(0.1, end_sec - start_sec)
        chunk_path = work_dir / f"chunk_{i}.wav"

        sliced = (
            split_fn(wav_path, start_sec, actual_dur, chunk_path)
            if split_fn is not None
            else split_wav(wav_path, start_sec, actual_dur, chunk_path, ffmpeg)
        )
        if not sliced:
            saved_chunks[key] = {
                "index": i,
                "start_sec": start_sec,
                "end_sec": end_sec,
                "status": "skipped",
                "raw_text": "",
                "lines": [],
            }
            _save_progress(progress_path, saved_chunks)
            continue

        try:
            if chunk_fn is not None:
                ok, raw_text, lines = chunk_fn(chunk_path)
            else:
                ok, raw_text, lines = _call_siliconflow_chunk(
                    chunk_path=chunk_path,
                    api_key=api_key,
                    api_url=tcfg.siliconflow_api_url,
                    model=tcfg.siliconflow_model,
                    max_retries=tcfg.max_retries,
                    backoff=tcfg.retry_backoff_seconds,
                )
        finally:
            chunk_path.unlink(missing_ok=True)

        saved_chunks[key] = {
            "index": i,
            "start_sec": start_sec,
            "end_sec": end_sec,
            "status": "ok" if ok else "failed",
            "raw_text": raw_text if ok else "",
            "lines": lines if ok else [],
        }
        _save_progress(progress_path, saved_chunks)
        _log(f"  段 {i + 1}/{total_chunks} ({start_sec:.0f}s-{end_sec:.0f}s): {'✓ ' + str(len(lines)) + ' 行' if ok else '✗ 失败'}")

    # Deterministically rebuild ordered segments and lines by chunk index
    segments: list[TranscriptSegment] = []
    ordered_lines: list[str] = []
    for i in range(total_chunks):
        entry = saved_chunks.get(str(i), {})
        seg = TranscriptSegment(
            index=i,
            start_sec=float(entry.get("start_sec", i * effective_chunk_sec)),
            end_sec=float(entry.get("end_sec", min((i + 1) * effective_chunk_sec, total_sec))),
            status=str(entry.get("status", "failed")),
            raw_text=str(entry.get("raw_text", "")),
            lines=list(entry.get("lines", [])),
        )
        segments.append(seg)
        if seg.status == "ok":
            ordered_lines.extend(seg.lines)

    ok_count = sum(1 for s in segments if s.status == "ok")
    fail_count = sum(1 for s in segments if s.status == "failed")
    if fail_count == 0 and progress_path.exists():
        progress_path.unlink(missing_ok=True)

    return TranscriptResult(
        metadata=metadata,
        duration_sec=total_sec,
        engine="siliconflow",
        model=tcfg.siliconflow_model,
        chunk_sec=effective_chunk_sec,
        total_chunks=total_chunks,
        successful_chunks=ok_count,
        failed_chunks=fail_count,
        segments=segments,
        transcript=ordered_lines,
    )


def transcribe_with_whisper(
    audio_path: Path,
    metadata: VideoMetadata,
    config: AppConfig,
) -> TranscriptResult:
    """Local openai-whisper fallback returning the same TranscriptResult contract."""
    try:
        import whisper
    except ImportError as exc:
        raise RuntimeError("未安装 openai-whisper，请运行 `pip install openai-whisper`。") from exc

    ffmpeg = get_ffmpeg()
    ffmpeg_dir = str(Path(ffmpeg).resolve().parent) if Path(ffmpeg).exists() else ""
    if ffmpeg_dir and ffmpeg_dir not in os.environ.get("PATH", ""):
        os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")

    total_sec = get_duration(audio_path, ffmpeg)
    model_name = config.transcription.whisper_model
    download_root = config.transcription.whisper_download_root or None

    _log(f"[transcribe] 加载本地 Whisper 模型 ({model_name})...")
    model = whisper.load_model(model_name, download_root=download_root)
    use_fp16 = False
    try:
        import torch

        use_fp16 = bool(torch.cuda.is_available())
    except Exception:
        use_fp16 = False
    transcribe_kwargs: dict[str, Any] = {"language": "Chinese", "fp16": use_fp16}
    if config.transcription.whisper_initial_prompt:
        transcribe_kwargs["initial_prompt"] = config.transcription.whisper_initial_prompt
    raw = model.transcribe(str(audio_path), **transcribe_kwargs)

    segments: list[TranscriptSegment] = []
    ordered_lines: list[str] = []
    for idx, seg in enumerate(raw.get("segments", [])):
        raw_text = str(seg.get("text", "")).strip()
        lines = clean_sensevoice_text(raw_text)
        segments.append(
            TranscriptSegment(
                index=idx,
                start_sec=float(seg.get("start", 0.0)),
                end_sec=float(seg.get("end", 0.0)),
                status="ok",
                raw_text=raw_text,
                lines=lines,
            )
        )
        ordered_lines.extend(lines)

    return TranscriptResult(
        metadata=metadata,
        duration_sec=total_sec,
        engine="whisper",
        model=f"whisper-{model_name}",
        chunk_sec=0,
        total_chunks=len(segments),
        successful_chunks=len(segments),
        failed_chunks=0,
        segments=segments,
        transcript=ordered_lines,
    )
