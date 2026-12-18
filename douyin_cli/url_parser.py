"""Parse Douyin URLs, share text snippets, modal_id links, and batch files."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

URL_REGEX = re.compile(r"https?://[^\s<>'\"）)】，。！？]+", re.IGNORECASE)
VIDEO_ID_PATTERNS = [
    re.compile(r"/video/(\d{10,25})"),
    re.compile(r"/note/(\d{10,25})"),
    re.compile(r"/article/(\d{10,25})"),
    re.compile(r"[?&]modal_id=(\d{10,25})"),
]
PURE_ID_REGEX = re.compile(r"^\d{10,25}$")
SHORT_LINK_REGEX = re.compile(r"https?://v\.douyin\.com/[A-Za-z0-9_-]+/?", re.IGNORECASE)


@dataclass(frozen=True)
class ParsedDouyinInput:
    raw_input: str
    url: str
    video_id: str
    canonical_url: str
    is_short_link: bool


def extract_video_id(url: str) -> str:
    for pattern in VIDEO_ID_PATTERNS:
        m = pattern.search(url)
        if m:
            return m.group(1)
    return ""


def parse_douyin_input(text: str) -> ParsedDouyinInput | None:
    """Extract a normalized Douyin target from a raw URL, share text, or numeric video ID."""
    cleaned = (text or "").strip()
    if not cleaned:
        return None

    if PURE_ID_REGEX.match(cleaned):
        canonical = f"https://www.douyin.com/video/{cleaned}"
        return ParsedDouyinInput(
            raw_input=cleaned,
            url=canonical,
            video_id=cleaned,
            canonical_url=canonical,
            is_short_link=False,
        )

    short_match = SHORT_LINK_REGEX.search(cleaned)
    if short_match:
        short_url = short_match.group(0).rstrip("/") + "/"
        return ParsedDouyinInput(
            raw_input=cleaned,
            url=short_url,
            video_id="",
            canonical_url=short_url,
            is_short_link=True,
        )

    url_match = URL_REGEX.search(cleaned)
    if not url_match:
        return None

    url = url_match.group(0).rstrip(".,;:!?")
    if "douyin.com" not in url.lower() and "iesdouyin.com" not in url.lower():
        return None

    vid = extract_video_id(url)
    canonical = f"https://www.douyin.com/video/{vid}" if vid else url
    return ParsedDouyinInput(
        raw_input=cleaned,
        url=url,
        video_id=vid,
        canonical_url=canonical,
        is_short_link=False,
    )


def parse_inputs_from_lines(lines: list[str]) -> list[ParsedDouyinInput]:
    """Parse multiple lines (URLs or share snippets), preserving order and deduplicating."""
    results: list[ParsedDouyinInput] = []
    seen_keys: set[str] = set()
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parsed = parse_douyin_input(line)
        if not parsed:
            continue
        dedup_key = parsed.video_id or parsed.url
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        results.append(parsed)
    return results


def parse_inputs_from_file(file_path: str | Path) -> list[ParsedDouyinInput]:
    path = Path(file_path)
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return parse_inputs_from_lines(lines)
