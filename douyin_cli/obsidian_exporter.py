"""Export Douyin transcripts and raw artifacts to Obsidian vault following vault conventions."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .cleaner import sanitize_filename
from .config import AppConfig
from .transcriber import TranscriptResult


@dataclass
class ExportOutcome:
    exported: bool
    skipped: bool
    reason: str
    clipping_path: Path | None = None
    raw_dir: Path | None = None
    index_updated: bool = False
    log_updated: bool = False


def _yaml_quote(value: str) -> str:
    escaped = (value or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").strip()
    return f'"{escaped}"'


def find_existing_in_vault(vault_root: Path, video_id: str, config: AppConfig) -> Path | None:
    """Return existing artifact path if video_id already exists in raw/douyin or Clippings (incl. _archive)."""
    if not video_id:
        return None

    raw_dir = vault_root / config.paths.raw_douyin_dir / video_id
    if raw_dir.exists() and any(raw_dir.glob("transcript_*.json")):
        return raw_dir

    clippings_dir = vault_root / config.paths.clippings_dir
    if clippings_dir.exists():
        id_markers = (f'video_id: "{video_id}"', f"video_id: {video_id}", f"/video/{video_id}")
        for md_file in clippings_dir.rglob("*.md"):
            try:
                head = md_file.read_text(encoding="utf-8", errors="replace")[:2000]
            except OSError:
                continue
            if any(m in head for m in id_markers):
                return md_file
    return None


def _build_description(result: TranscriptResult) -> str:
    desc = (result.metadata.desc or "").strip()
    if desc:
        return desc[:160].replace("\n", " ")
    if result.transcript:
        joined = " ".join(result.transcript[:3])
        return joined[:140]
    return result.metadata.title


def render_clipping_markdown(
    result: TranscriptResult,
    raw_rel_dir: str,
    created_date: str | None = None,
) -> str:
    """Render Obsidian clipping Markdown matching the vault's latest Douyin convention."""
    meta = result.metadata
    today = created_date or datetime.now().strftime("%Y-%m-%d")
    author_name = (meta.author or "未知作者").lstrip("@").strip()
    engine_label = (
        "SiliconFlow SenseVoice" if result.engine == "siliconflow" else f"本地 Whisper ({result.model})"
    )
    trans_summary = (
        f"{engine_label}；{result.successful_chunks}/{result.total_chunks} 分段成功；未逐句人工听校"
    )
    description = _build_description(result)

    fm_lines = [
        "---",
        f"title: {_yaml_quote(meta.title)}",
        f"source: {_yaml_quote(meta.canonical_url)}",
    ]
    if meta.original_url and meta.original_url != meta.canonical_url:
        fm_lines.append(f"original_source: {_yaml_quote(meta.original_url)}")
    fm_lines.extend(
        [
            "author:",
            f'  - "[[@{author_name}]]"',
            f"published: {_yaml_quote(meta.published)}" if meta.published else "published:",
            f"created: {today}",
            f"description: {_yaml_quote(description)}",
            f"video_id: {_yaml_quote(meta.video_id)}",
            f"duration_sec: {round(result.duration_sec, 3)}",
            f"transcription: {_yaml_quote(trans_summary)}",
            "tags:",
            '  - "clippings"',
            '  - "douyin"',
            '  - "视频转录"',
            "---",
        ]
    )

    body_lines = [
        "",
        f"# {meta.title}",
        "",
        "## 转录文本",
        "",
        "> 以下为完整音频的自动转录。已移除模型输出的表情／音效标记和孤立标点，未改写识别措辞、未逐句人工听校；同音错字、英文混杂及分段断句仍可能存在。原始 JSON 和分段记录保留在下方链接中。",
        "",
    ]
    if result.transcript:
        body_lines.extend(result.transcript)
    else:
        body_lines.append("（未识别出有效语音文本）")

    body_lines.extend(
        [
            "",
            "## 视频描述",
            "",
            meta.desc.strip() if meta.desc.strip() else "（无）",
            "",
            "## 原始记录",
            "",
            f"- 原始目录：`{raw_rel_dir}/`",
            f"- 转录 JSON：`{raw_rel_dir}/transcript_{meta.video_id}.json`",
            f"- 分段记录：`{raw_rel_dir}/segments.json`",
            f"- 元信息：`{raw_rel_dir}/metadata.json`",
            "",
        ]
    )
    return "\n".join(fm_lines + body_lines)


def update_wiki_index_pending(index_path: Path, clipping_stem: str, short_desc: str = "") -> bool:
    """Idempotently append a pending clipping entry under `## 📋 待整理` in wiki/INDEX.md."""
    if not index_path.exists():
        return False

    content = index_path.read_text(encoding="utf-8")
    link_token = f"[[Clippings/{clipping_stem}]]"
    if link_token in content:
        return False

    entry_line = (
        f"- {link_token} — 待编译：{short_desc}"
        if short_desc
        else f"- {link_token} — 待编译"
    )

    heading_pattern = re.compile(r"(^##\s+.*?待整理[^\n]*\n)", re.MULTILINE)
    match = heading_pattern.search(content)
    if not match:
        return False

    section_start = match.end()
    next_heading = re.search(r"^##\s+", content[section_start:], re.MULTILINE)
    insert_at = section_start + next_heading.start() if next_heading else len(content)

    before = content[:insert_at].rstrip("\n")
    after = content[insert_at:]
    separator = "\n\n" if after.startswith("##") else "\n"
    updated = before + "\n" + entry_line + separator + after.lstrip("\n")

    index_path.write_text(updated, encoding="utf-8")
    return True


def append_vault_log(
    log_path: Path,
    changed_files: list[str],
    summary: str,
    action: str = "采集",
    timestamp: str | None = None,
) -> bool:
    """Append a standardized audit row to vault log.md."""
    if not log_path.exists():
        return False
    ts = timestamp or datetime.now().strftime("%Y-%m-%d %H:%M")
    files_cell = ", ".join(changed_files)
    clean_summary = summary.replace("|", "｜").replace("\n", " ").strip()
    row = f"| {ts} | {action} | {files_cell} | {clean_summary} |\n"

    existing = log_path.read_text(encoding="utf-8")
    prefix = "" if existing.endswith("\n") or not existing else "\n"
    log_path.write_text(existing + prefix + row, encoding="utf-8")
    return True


def _unique_clipping_path(clippings_dir: Path, stem: str, video_id: str, force: bool) -> Path:
    candidate = clippings_dir / f"{stem}.md"
    if force or not candidate.exists():
        return candidate
    return clippings_dir / f"{stem}_{video_id[-6:]}.md"


def export_to_obsidian(
    result: TranscriptResult,
    config: AppConfig,
    force: bool = False,
    sync_vault: bool | None = None,
) -> ExportOutcome:
    """Write raw/douyin/<video_id>/ artifacts, Clippings/<title>.md, and optionally sync INDEX & log."""
    vault_root = config.obsidian_vault_path
    if not vault_root:
        return ExportOutcome(
            exported=False,
            skipped=True,
            reason="未配置 obsidian_vault 路径（可在 config.yaml 或 DOUYIN_OBSIDIAN_VAULT 中设置）。",
        )
    if not vault_root.exists():
        return ExportOutcome(
            exported=False,
            skipped=True,
            reason=f"Obsidian 知识库目录不存在: {vault_root}",
        )

    vid = result.metadata.video_id or "unknown"
    if not force and config.obsidian.skip_existing:
        existing = find_existing_in_vault(vault_root, vid, config)
        if existing is not None:
            return ExportOutcome(
                exported=False,
                skipped=True,
                reason=f"知识库已存在该视频记录: {existing}",
                clipping_path=existing if existing.is_file() else None,
                raw_dir=existing if existing.is_dir() else None,
            )

    raw_rel_dir = f"{config.paths.raw_douyin_dir.rstrip('/')}/{vid}"
    raw_dir = vault_root / raw_rel_dir
    raw_dir.mkdir(parents=True, exist_ok=True)

    (raw_dir / "metadata.json").write_text(
        json.dumps(result.metadata.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (raw_dir / "segments.json").write_text(
        json.dumps(result.to_segments_json(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (raw_dir / f"transcript_{vid}.json").write_text(
        json.dumps(result.to_transcript_json(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    clippings_dir = vault_root / config.paths.clippings_dir
    clippings_dir.mkdir(parents=True, exist_ok=True)
    stem = sanitize_filename(result.metadata.title, fallback_id=vid)
    clipping_path = _unique_clipping_path(clippings_dir, stem, vid, force=force)
    clipping_md = render_clipping_markdown(result, raw_rel_dir=raw_rel_dir)
    clipping_path.write_text(clipping_md, encoding="utf-8")

    should_sync = config.obsidian.sync_index_and_log if sync_vault is None else sync_vault
    index_updated = False
    log_updated = False
    if should_sync:
        index_path = vault_root / config.paths.wiki_index_file
        index_updated = update_wiki_index_pending(
            index_path=index_path,
            clipping_stem=clipping_path.stem,
            short_desc=f"抖音视频（@{result.metadata.author or '未知'}）",
        )
        changed = [
            f"{config.paths.clippings_dir.rstrip('/')}/{clipping_path.name}",
            f"{raw_rel_dir}/",
        ]
        if index_updated:
            changed.append(config.paths.wiki_index_file)
        summary = (
            f"采集抖音视频《{clipping_path.stem}》完整转录"
            f"（{result.successful_chunks}/{result.total_chunks}段成功，{result.engine}），已入待编译队列"
        )
        log_updated = append_vault_log(
            log_path=vault_root / config.paths.log_file,
            changed_files=changed,
            summary=summary,
            action="采集",
        )

    return ExportOutcome(
        exported=True,
        skipped=False,
        reason="ok",
        clipping_path=clipping_path,
        raw_dir=raw_dir,
        index_updated=index_updated,
        log_updated=log_updated,
    )
