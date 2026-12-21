"""Transcript text cleanup (SenseVoice tags, sentence splitting) and safe filenames."""

from __future__ import annotations

import re

SENSEVOICE_TAG_RE = re.compile(r"<\|[^|>]+?\|>")
SENSEVOICE_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]+")
ISOLATED_PUNCT_RE = re.compile(r"^[\s\.,!?;:，。！？；：、…—\-~·`'\"()（）\[\]【】]+$")
SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？.!?\n])")
FORBIDDEN_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')
HASHTAG_RE = re.compile(r"#[^\s#]+")
MULTI_SPACE_RE = re.compile(r"\s+")


def clean_sensevoice_text(raw_text: str) -> list[str]:
    """Strip SenseVoice control/emotion tags and emoji markers, split into sentences, drop isolated punctuation."""
    if not raw_text:
        return []
    text = SENSEVOICE_TAG_RE.sub("", raw_text)
    text = SENSEVOICE_EMOJI_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    raw_sentences = SENTENCE_SPLIT_RE.split(text)

    cleaned_lines: list[str] = []
    for seg in raw_sentences:
        line = MULTI_SPACE_RE.sub(" ", seg).strip()
        if not line:
            continue
        if ISOLATED_PUNCT_RE.match(line):
            continue
        cleaned_lines.append(line)
    return cleaned_lines


def sanitize_filename(title: str, fallback_id: str = "douyin_video", max_len: int = 60) -> str:
    """Create a clean, Windows-safe, Obsidian-friendly filename stem without hashtags/illegal chars."""
    base = (title or "").strip()
    # Prefer the main title before hashtags if non-empty
    without_tags = HASHTAG_RE.sub("", base).strip()
    candidate = without_tags if len(without_tags) >= 2 else base.replace("#", "")

    candidate = FORBIDDEN_FILENAME_RE.sub("", candidate)
    candidate = MULTI_SPACE_RE.sub(" ", candidate).strip(" ._-")
    if len(candidate) > max_len:
        candidate = candidate[:max_len].rstrip(" ._-")

    return candidate or f"douyin_{fallback_id}"
