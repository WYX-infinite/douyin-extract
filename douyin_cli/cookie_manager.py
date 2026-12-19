"""Netscape cookie health inspection and Playwright-backed cookie refresh."""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import AppConfig, find_chromium_executable

CORE_DOUYIN_COOKIES = ("ttwid", "s_v_web_id")
AUTH_SESSION_COOKIES = ("sessionid", "sessionid_ss", "sid_tt")
STALE_FILE_AGE_DAYS = 7


@dataclass
class CookieEntry:
    domain: str
    include_subdomains: bool
    path: str
    secure: bool
    expires: int
    name: str
    value: str

    def is_expired(self, now_ts: float | None = None) -> bool:
        if self.expires <= 0:
            return False  # session cookie
        now = time.time() if now_ts is None else now_ts
        return self.expires <= now


@dataclass
class CookieHealthReport:
    cookies_file: str
    exists: bool
    status: str  # ok | warning | expired | missing
    total_douyin_cookies: int = 0
    valid_cookies: int = 0
    expired_cookies: int = 0
    session_cookies: int = 0
    has_login_session: bool = False
    missing_core_cookies: list[str] = field(default_factory=list)
    expired_core_cookies: list[str] = field(default_factory=list)
    file_age_days: float | None = None
    issues: list[str] = field(default_factory=list)
    probe: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_netscape_cookies(file_path: Path) -> list[CookieEntry]:
    if not file_path.exists():
        return []
    entries: list[CookieEntry] = []
    for raw_line in file_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = raw_line.split("\t")
        if len(parts) < 7:
            continue
        domain, inc_sub, cpath, secure, exp_str, name = parts[:6]
        value = "\t".join(parts[6:]).rstrip("\r")
        if not name or not domain:
            continue
        try:
            expires = int(exp_str)
        except ValueError:
            expires = 0
        entries.append(
            CookieEntry(
                domain=domain,
                include_subdomains=inc_sub.upper() == "TRUE",
                path=cpath or "/",
                secure=secure.upper() == "TRUE",
                expires=expires,
                name=name,
                value=value,
            )
        )
    return entries


def inspect_cookies(file_path: Path, now_ts: float | None = None) -> CookieHealthReport:
    now = time.time() if now_ts is None else now_ts
    if not file_path.exists():
        return CookieHealthReport(
            cookies_file=str(file_path),
            exists=False,
            status="missing",
            issues=["cookies.txt 不存在，请运行 `dy cookie refresh --headed` 生成。"],
        )

    all_entries = parse_netscape_cookies(file_path)
    douyin_entries = [c for c in all_entries if "douyin.com" in c.domain.lower()]
    file_age_days = round(max(0.0, (now - file_path.stat().st_mtime) / 86400.0), 2)

    if not douyin_entries:
        return CookieHealthReport(
            cookies_file=str(file_path),
            exists=True,
            status="expired",
            file_age_days=file_age_days,
            issues=["cookies.txt 中未包含有效的 douyin.com cookie。"],
        )

    valid = [c for c in douyin_entries if not c.is_expired(now)]
    expired = [c for c in douyin_entries if c.is_expired(now)]
    sessions = [c for c in douyin_entries if c.expires <= 0]

    by_name: dict[str, list[CookieEntry]] = {}
    for c in douyin_entries:
        by_name.setdefault(c.name, []).append(c)

    missing_core: list[str] = []
    expired_core: list[str] = []
    for core_name in CORE_DOUYIN_COOKIES:
        matches = by_name.get(core_name, [])
        if not matches:
            missing_core.append(core_name)
        elif all(m.is_expired(now) for m in matches):
            expired_core.append(core_name)

    has_login_session = any(
        any(not c.is_expired(now) for c in by_name.get(auth_name, []))
        for auth_name in AUTH_SESSION_COOKIES
    )

    issues: list[str] = []
    if expired_core:
        issues.append(f"核心 cookie 已过期: {', '.join(expired_core)}")
    if missing_core:
        issues.append(f"缺少核心 cookie: {', '.join(missing_core)}")
    if file_age_days > STALE_FILE_AGE_DAYS:
        issues.append(f"cookies.txt 已 {file_age_days:.1f} 天未更新，建议刷新。")
    if not has_login_session:
        issues.append("未检测到登录态 sessionid（仅匿名 cookie，遇到高风控或受限视频时需 --headed 登录）。")

    if not valid or expired_core or len(missing_core) == len(CORE_DOUYIN_COOKIES):
        status = "expired"
    elif missing_core or file_age_days > STALE_FILE_AGE_DAYS:
        status = "warning"
    else:
        status = "ok"

    return CookieHealthReport(
        cookies_file=str(file_path),
        exists=True,
        status=status,
        total_douyin_cookies=len(douyin_entries),
        valid_cookies=len(valid),
        expired_cookies=len(expired),
        session_cookies=len(sessions),
        has_login_session=has_login_session,
        missing_core_cookies=missing_core,
        expired_core_cookies=expired_core,
        file_age_days=file_age_days,
        issues=issues,
    )


def refresh_cookies(
    config: AppConfig,
    headed: bool = False,
    url: str | None = None,
    wait_seconds: int | None = None,
) -> dict[str, Any]:
    script = config.project_root / "node_extractor" / "refresh_cookies.js"
    cmd = [
        "node",
        str(script),
        "--url",
        url or config.extractor.cookie_refresh_url,
        "--cookies",
        str(config.cookies_file_path),
        "--profile-dir",
        str(config.browser_profile_path),
        "--timeout",
        str(config.extractor.page_timeout_ms),
    ]
    chrome = find_chromium_executable(config.paths.chromium_executable)
    if chrome:
        cmd.extend(["--chrome", str(chrome)])
    if headed:
        cmd.append("--headed")
    if wait_seconds is not None:
        cmd.extend(["--wait-seconds", str(wait_seconds)])

    proc = subprocess.run(
        cmd,
        cwd=str(config.project_root),
        stdout=subprocess.PIPE,
        stderr=None if headed else subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300 if headed else 120,
    )
    if proc.returncode != 0:
        err = (proc.stderr or "").strip() if proc.stderr else f"exit code {proc.returncode}"
        raise RuntimeError(f"刷新 Cookie 失败: {err}")

    stdout = (proc.stdout or "").strip()
    return json.loads(stdout) if stdout else {"cookies_file": str(config.cookies_file_path)}


def probe_cookies(config: AppConfig, url: str | None = None) -> dict[str, Any]:
    script = config.project_root / "node_extractor" / "extract.js"
    cmd = [
        "node",
        str(script),
        "--url",
        url or config.extractor.cookie_refresh_url,
        "--cookies",
        str(config.cookies_file_path),
        "--timeout",
        str(config.extractor.page_timeout_ms),
        "--wait",
        "4000",
        "--probe-only",
    ]
    chrome = find_chromium_executable(config.paths.chromium_executable)
    if chrome:
        cmd.extend(["--chrome", str(chrome)])

    proc = subprocess.run(
        cmd,
        cwd=str(config.project_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    stdout = (proc.stdout or "").strip()
    if stdout:
        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            pass
    return {
        "auth_state": "error",
        "auth_reason": (proc.stderr or f"probe failed with exit code {proc.returncode}").strip(),
    }
