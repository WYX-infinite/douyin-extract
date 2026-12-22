"""Bridge to node_extractor/extract.js for Douyin metadata and CDN URL discovery."""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import AppConfig, find_chromium_executable
from .url_parser import ParsedDouyinInput, extract_video_id


class CookieAuthError(RuntimeError):
    """Raised when Douyin requires login or manual verification."""

    def __init__(self, auth_state: str, reason: str) -> None:
        super().__init__(reason or f"Douyin auth gate: {auth_state}")
        self.auth_state = auth_state
        self.reason = reason


@dataclass
class VideoMetadata:
    video_id: str
    original_url: str
    resolved_url: str
    canonical_url: str
    title: str
    desc: str = ""
    author: str = ""
    published: str = ""
    video_src: str = ""
    cdn_urls: list[str] = field(default_factory=list)
    auth_state: str = "ok"
    auth_reason: str = ""
    extracted_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "VideoMetadata":
        vid = str(data.get("video_id") or "")
        orig = str(data.get("original_url") or data.get("url") or "")
        resolved = str(data.get("resolved_url") or orig)
        canonical = str(
            data.get("canonical_url")
            or (f"https://www.douyin.com/video/{vid}" if vid else resolved)
        )
        return cls(
            video_id=vid,
            original_url=orig,
            resolved_url=resolved,
            canonical_url=canonical,
            title=str(data.get("title") or "未知标题"),
            desc=str(data.get("desc") or data.get("description") or ""),
            author=str(data.get("author") or ""),
            published=str(data.get("published") or ""),
            video_src=str(data.get("video_src") or ""),
            cdn_urls=list(data.get("cdn_urls") or data.get("media_urls") or []),
            auth_state=str(data.get("auth_state") or "ok"),
            auth_reason=str(data.get("auth_reason") or ""),
            extracted_at=str(data.get("extracted_at") or ""),
        )


import re


def _candidate_sort_key(url: str) -> tuple[int, int]:
    """Prefer muxed low-bitrate MP4s (same audio, much smaller download) over 1080p or video-only DASH."""
    low = url.lower()
    # Deprioritize video-only DASH tracks and standalone music (which may be BGM-only on some videos)
    if "media-video-" in low or "/play/dash/" in low:
        tier = 3
    elif low.endswith(".mp3") or "/ies-music/" in low:
        tier = 2
    elif "douyinvod.com" in low and "mime_type=video_mp4" in low:
        tier = 0
    else:
        tier = 1
    m = re.search(r"[?&]br=(\d+)", low)
    bitrate = int(m.group(1)) if m else 999999
    return (tier, bitrate)


def choose_download_candidates(meta: VideoMetadata) -> list[str]:
    """Return ordered list of downloadable non-blob media URLs, preferring small muxed MP4s."""
    candidates: list[str] = []
    seen: set[str] = set()
    for url in list(meta.cdn_urls) + ([meta.video_src] if meta.video_src else []):
        u = (url or "").strip()
        if not u or u.startswith("blob:") or "uuu_265" in u.lower() or u in seen:
            continue
        seen.add(u)
        candidates.append(u)
    candidates.sort(key=_candidate_sort_key)
    return candidates


def extract_video_metadata(
    parsed: ParsedDouyinInput,
    config: AppConfig,
    out_json: Path | None = None,
    headed: bool | None = None,
) -> VideoMetadata:
    """Invoke node_extractor/extract.js and return structured VideoMetadata."""
    script = config.project_root / "node_extractor" / "extract.js"
    target_fetch_url = parsed.canonical_url if (parsed.video_id and not parsed.is_short_link) else parsed.url
    use_headed = config.extractor.default_headed if headed is None else headed
    cmd = [
        "node",
        str(script),
        "--url",
        target_fetch_url,
        "--cookies",
        str(config.cookies_file_path),
        "--profile-dir",
        str(config.browser_profile_path),
        "--timeout",
        str(config.extractor.page_timeout_ms),
        "--wait",
        str(config.extractor.render_wait_ms),
    ]
    if use_headed:
        cmd.extend(["--headed", "--auth-wait", str(config.extractor.auth_wait_ms)])
    if parsed.video_id:
        cmd.extend(["--video-id", parsed.video_id])
    if out_json:
        cmd.extend(["--out", str(out_json)])

    chrome = find_chromium_executable(config.paths.chromium_executable)
    if chrome:
        cmd.extend(["--chrome", str(chrome)])

    extra_sec = int(config.extractor.auth_wait_ms / 1000) if use_headed else 0
    proc = subprocess.run(
        cmd,
        cwd=str(config.project_root),
        stdout=subprocess.PIPE,
        stderr=None if use_headed else subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(90, int(config.extractor.page_timeout_ms / 1000) + 45 + extra_sec),
    )

    payload: dict[str, Any] | None = None
    stdout = (proc.stdout or "").strip()
    if stdout:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            pass
    if payload is None and out_json and out_json.exists():
        payload = json.loads(out_json.read_text(encoding="utf-8"))

    if payload is None:
        err_msg = (proc.stderr or f"extract.js failed with exit code {proc.returncode}").strip()
        raise RuntimeError(f"视频元信息提取失败: {err_msg}")

    vid = str(payload.get("video_id") or parsed.video_id or extract_video_id(str(payload.get("resolved_url", ""))))
    resolved_url = str(payload.get("resolved_url") or parsed.url)
    canonical_url = f"https://www.douyin.com/video/{vid}" if vid else resolved_url
    payload["video_id"] = vid
    payload["original_url"] = parsed.url
    payload["resolved_url"] = resolved_url
    payload["canonical_url"] = canonical_url

    meta = VideoMetadata.from_dict(payload)
    if meta.auth_state in ("verification_required", "login_required"):
        raise CookieAuthError(meta.auth_state, meta.auth_reason)
    if proc.returncode != 0:
        raise RuntimeError(meta.auth_reason or f"extract.js exited with code {proc.returncode}")

    return meta
