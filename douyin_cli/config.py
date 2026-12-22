"""Configuration loading, credential lookup, and Playwright Chromium auto-detection."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class PathsConfig:
    obsidian_vault: str = ""
    clippings_dir: str = "Clippings"
    clippings_archive_dir: str = "Clippings/_archive"
    raw_douyin_dir: str = "raw/douyin"
    wiki_index_file: str = "wiki/INDEX.md"
    log_file: str = "log.md"
    work_dir: str = "tmp"
    cookies_file: str = "cookies.txt"
    browser_profile_dir: str = "browser_profile"
    chromium_executable: str = ""


@dataclass
class TranscriptionConfig:
    default_engine: str = "siliconflow"
    auto_fallback_to_whisper: bool = True
    chunk_seconds: int = 30
    max_retries: int = 3
    retry_backoff_seconds: list[int] = field(default_factory=lambda: [3, 6, 12])
    siliconflow_api_url: str = "https://api.siliconflow.cn/v1/audio/transcriptions"
    siliconflow_model: str = "FunAudioLLM/SenseVoiceSmall"
    whisper_model: str = "medium"
    whisper_download_root: str = ""
    whisper_initial_prompt: str = "以下是普通话的句子。"


@dataclass
class ObsidianConfig:
    sync_index_and_log: bool = True
    skip_existing: bool = True


@dataclass
class ExtractorConfig:
    page_timeout_ms: int = 60000
    render_wait_ms: int = 25000
    default_headed: bool = False
    auth_wait_ms: int = 120000
    cookie_refresh_url: str = "https://www.douyin.com/"


@dataclass
class AppConfig:
    project_root: Path = field(default_factory=lambda: PROJECT_ROOT)
    paths: PathsConfig = field(default_factory=PathsConfig)
    transcription: TranscriptionConfig = field(default_factory=TranscriptionConfig)
    obsidian: ObsidianConfig = field(default_factory=ObsidianConfig)
    extractor: ExtractorConfig = field(default_factory=ExtractorConfig)

    def resolve_path(self, raw_path: str) -> Path:
        p = Path(raw_path)
        if p.is_absolute():
            return p
        return (self.project_root / p).resolve()

    @property
    def work_dir_path(self) -> Path:
        return self.resolve_path(self.paths.work_dir)

    @property
    def cookies_file_path(self) -> Path:
        return self.resolve_path(self.paths.cookies_file)

    @property
    def browser_profile_path(self) -> Path:
        return self.resolve_path(self.paths.browser_profile_dir)

    @property
    def obsidian_vault_path(self) -> Path | None:
        raw = os.environ.get("DOUYIN_OBSIDIAN_VAULT", self.paths.obsidian_vault).strip()
        if not raw:
            return None
        return Path(raw).expanduser().resolve()


def _merge_dataclass(instance: Any, overrides: dict[str, Any] | None) -> Any:
    if not isinstance(overrides, dict):
        return instance
    for key, val in overrides.items():
        if hasattr(instance, key) and val is not None:
            setattr(instance, key, val)
    return instance


def load_config(config_path: str | Path | None = None, project_root: Path | None = None) -> AppConfig:
    root = (project_root or PROJECT_ROOT).resolve()
    cfg = AppConfig(project_root=root)

    candidates: list[Path] = []
    if config_path:
        candidates.append(Path(config_path).expanduser().resolve())
    else:
        candidates.append(root / "config.yaml")
        candidates.append(root / "config.example.yaml")

    chosen: Path | None = next((p for p in candidates if p.exists()), None)
    if chosen:
        raw_data = yaml.safe_load(chosen.read_text(encoding="utf-8")) or {}
        if isinstance(raw_data, dict):
            _merge_dataclass(cfg.paths, raw_data.get("paths"))
            _merge_dataclass(cfg.transcription, raw_data.get("transcription"))
            _merge_dataclass(cfg.obsidian, raw_data.get("obsidian"))
            _merge_dataclass(cfg.extractor, raw_data.get("extractor"))
    return cfg


def _parse_dotenv_key(dotenv_path: Path, key: str) -> str:
    if not dotenv_path.exists():
        return ""
    for line in dotenv_path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        if k.strip() == key:
            return v.strip().strip('"').strip("'")
    return ""


def get_siliconflow_api_key(project_root: Path | None = None) -> tuple[str, str]:
    """Return (api_key, source_label) without exposing key content in logs."""
    env_val = os.environ.get("SILICONFLOW_API_KEY", "").strip()
    if env_val:
        return env_val, "env:SILICONFLOW_API_KEY"

    root = (project_root or PROJECT_ROOT).resolve()
    dotenv_val = _parse_dotenv_key(root / ".env", "SILICONFLOW_API_KEY")
    if dotenv_val:
        return dotenv_val, ".env"

    claude_settings = root / ".claude" / "settings.local.json"
    if claude_settings.exists():
        try:
            data = json.loads(claude_settings.read_text(encoding="utf-8"))
            env_map = data.get("env") if isinstance(data, dict) else None
            if isinstance(env_map, dict):
                val = str(env_map.get("SILICONFLOW_API_KEY", "")).strip()
                if val:
                    return val, ".claude/settings.local.json"
        except (OSError, json.JSONDecodeError):
            pass

    return "", "missing"


def find_chromium_executable(explicit_path: str = "") -> Path | None:
    """Locate Playwright Chromium binary dynamically across platforms."""
    if explicit_path:
        p = Path(explicit_path).expanduser()
        if p.exists():
            return p.resolve()

    roots: list[Path] = []
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        roots.append(Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]))
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        roots.append(Path(os.environ["LOCALAPPDATA"]) / "ms-playwright")
    roots.append(Path.home() / "AppData" / "Local" / "ms-playwright")
    roots.append(Path.home() / ".cache" / "ms-playwright")

    rel_candidates = (
        [Path("chrome-win64/chrome.exe"), Path("chrome-win/chrome.exe")]
        if sys.platform == "win32"
        else [
            Path("chrome-linux/chrome"),
            Path("chrome-mac/Chromium.app/Contents/MacOS/Chromium"),
        ]
    )

    for root in roots:
        if not root.exists():
            continue
        chromium_dirs = [
            d for d in root.iterdir()
            if d.is_dir() and re.match(r"^chromium-\d+$", d.name)
        ]
        chromium_dirs.sort(key=lambda d: int(d.name.split("-")[1]), reverse=True)
        for d in chromium_dirs:
            for rel in rel_candidates:
                exe = d / rel
                if exe.exists():
                    return exe.resolve()

    return None
