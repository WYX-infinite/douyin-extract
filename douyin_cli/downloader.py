"""Video downloading and ffmpeg audio extraction / chunking."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Iterable

import requests

SAMPLE_RATE = 16000
MIN_VALID_VIDEO_BYTES = 10_000


def get_ffmpeg() -> str:
    """Locate ffmpeg executable, preferring imageio-ffmpeg then system PATH."""
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        pass

    for cmd in ("ffmpeg", "ffmpeg.exe"):
        try:
            subprocess.run([cmd, "-version"], capture_output=True, timeout=5, check=False)
            return cmd
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    raise RuntimeError("找不到 ffmpeg，请安装 `pip install imageio-ffmpeg` 或配置系统 ffmpeg。")


def has_audio_stream(media_path: Path, ffmpeg: str) -> bool:
    """Return True if ffmpeg container header probe detects at least one audio stream."""
    # Running `ffmpeg -i <file>` without outputs prints stream metadata immediately without decoding.
    cmd = [ffmpeg, "-hide_banner", "-i", str(media_path)]
    res = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
    stderr = res.stderr.decode(errors="replace")
    return bool(re.search(r"Stream #\d+:\d+.*Audio:", stderr))


def download_video(
    urls: Iterable[str],
    output_path: Path,
    timeout: tuple[int, int] | int = (10, 25),
    require_audio: bool = True,
    ffmpeg: str | None = None,
) -> str:
    """Try candidate CDN URLs in order until one downloads a valid media file (with audio if required)."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.douyin.com/",
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg_bin = ffmpeg or (get_ffmpeg() if require_audio else "")

    last_error = "未提供有效的可下载视频 URL"
    for idx, url in enumerate(urls, start=1):
        if not url or url.startswith("blob:") or "uuu_265" in url.lower():
            continue
        tmp_path = output_path.with_suffix(output_path.suffix + ".part")
        try:
            with requests.get(url, headers=headers, stream=True, timeout=timeout) as resp:
                resp.raise_for_status()
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype:
                    last_error = f"URL 返回了 HTML 页面而非视频 ({url[:80]})"
                    continue
                total_bytes = 0
                with tmp_path.open("wb") as fh:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if chunk:
                            fh.write(chunk)
                            total_bytes += len(chunk)
                if total_bytes < MIN_VALID_VIDEO_BYTES:
                    tmp_path.unlink(missing_ok=True)
                    last_error = f"下载文件过小 ({total_bytes} bytes)，疑似无效流"
                    continue
                if require_audio and ffmpeg_bin and not has_audio_stream(tmp_path, ffmpeg_bin):
                    tmp_path.unlink(missing_ok=True)
                    last_error = f"下载的流不包含音轨（可能是无声视频轨或探测流）: {url[:90]}"
                    continue
                tmp_path.replace(output_path)
                return url
        except requests.RequestException as exc:
            tmp_path.unlink(missing_ok=True)
            last_error = f"候选 #{idx} 失败: {exc}"

    raise RuntimeError(f"视频下载失败: {last_error}")


def extract_wav(video_path: Path, wav_path: Path, ffmpeg: str) -> Path:
    """Extract 16kHz mono PCM WAV from video."""
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-i",
        str(video_path),
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ar",
        str(SAMPLE_RATE),
        "-ac",
        "1",
        str(wav_path),
        "-y",
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=300, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg 提取音频失败: {res.stderr.decode(errors='replace')[-500:]}")
    return wav_path


def get_duration(audio_path: Path, ffmpeg: str) -> float:
    """Return audio duration in seconds (float) via fast container header probe."""
    cmd = [ffmpeg, "-hide_banner", "-i", str(audio_path)]
    res = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
    stderr = res.stderr.decode(errors="replace")
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
    if match:
        return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))
    return 0.0


def split_wav(
    wav_path: Path, start_sec: float, duration_sec: float, output_path: Path, ffmpeg: str
) -> bool:
    """Slice a WAV segment cleanly."""
    cmd = [
        ffmpeg,
        "-ss",
        f"{start_sec:.3f}",
        "-t",
        f"{duration_sec:.3f}",
        "-i",
        str(wav_path),
        "-acodec",
        "pcm_s16le",
        "-ar",
        str(SAMPLE_RATE),
        "-ac",
        "1",
        str(output_path),
        "-y",
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
    if res.returncode != 0:
        return False
    return output_path.exists() and output_path.stat().st_size > 500
