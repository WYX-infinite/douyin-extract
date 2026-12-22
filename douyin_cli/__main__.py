"""CLI entry point for douyin-extract (`python -m douyin_cli` or `dy.cmd`)."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .batch_runner import ItemRunResult, load_cached_result, process_single_video, run_batch
from .config import AppConfig, find_chromium_executable, get_siliconflow_api_key, load_config
from .cookie_manager import inspect_cookies, probe_cookies, refresh_cookies
from .downloader import get_ffmpeg
from .extractor import CookieAuthError
from .obsidian_exporter import export_to_obsidian
from .url_parser import parse_douyin_input, parse_inputs_from_file, parse_inputs_from_lines


def _configure_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _print_summary_table(results: list[ItemRunResult]) -> None:
    try:
        from rich.console import Console
        from rich.table import Table

        table = Table(title="Douyin Extract 汇总")
        table.add_column("状态", style="bold")
        table.add_column("Video ID")
        table.add_column("标题")
        table.add_column("结果 / 说明")

        for r in results:
            table.add_row(r.status, r.video_id or "-", (r.title or "-")[:32], r.message)
        Console(stderr=False).print(table)
    except Exception:
        for r in results:
            print(f"[{r.status}] {r.video_id or '-'} | {r.title or '-'} | {r.message}")


def _cmd_doctor(cfg: AppConfig, as_json: bool) -> int:
    checks: dict[str, Any] = {
        "version": __version__,
        "python": sys.version.split()[0],
        "node": "",
        "playwright_installed": (cfg.project_root / "node_modules" / "playwright").exists(),
        "chromium_executable": "",
        "ffmpeg": "",
        "siliconflow_api_key_source": "",
        "obsidian_vault": str(cfg.obsidian_vault_path) if cfg.obsidian_vault_path else "",
        "obsidian_vault_exists": bool(cfg.obsidian_vault_path and cfg.obsidian_vault_path.exists()),
        "cookies": inspect_cookies(cfg.cookies_file_path).to_dict(),
    }

    node_bin = shutil.which("node")
    if node_bin:
        res = subprocess.run([node_bin, "-v"], capture_output=True, text=True, timeout=5, check=False)
        checks["node"] = res.stdout.strip()

    chrome = find_chromium_executable(cfg.paths.chromium_executable)
    checks["chromium_executable"] = str(chrome) if chrome else ""

    try:
        checks["ffmpeg"] = get_ffmpeg()
    except RuntimeError as exc:
        checks["ffmpeg"] = f"MISSING: {exc}"

    _, key_src = get_siliconflow_api_key(cfg.project_root)
    checks["siliconflow_api_key_source"] = key_src

    ok = bool(
        checks["node"]
        and checks["playwright_installed"]
        and checks["chromium_executable"]
        and not str(checks["ffmpeg"]).startswith("MISSING")
    )
    checks["healthy"] = ok

    if as_json:
        _print_json(checks)
    else:
        print(f"douyin-extract v{__version__} 环境自检")
        print(f"  Python          : {checks['python']}")
        print(f"  Node.js         : {checks['node'] or 'MISSING'}")
        print(f"  Playwright pkg  : {'OK' if checks['playwright_installed'] else 'MISSING'}")
        print(f"  Chromium        : {checks['chromium_executable'] or 'MISSING'}")
        print(f"  ffmpeg          : {checks['ffmpeg']}")
        print(f"  SiliconFlow Key : {checks['siliconflow_api_key_source']}")
        print(
            f"  Obsidian Vault  : {checks['obsidian_vault'] or '(未配置)'} "
            f"({'OK' if checks['obsidian_vault_exists'] else 'NOT FOUND'})"
        )
        ck = checks["cookies"]
        print(
            f"  Cookies         : {ck['status']} "
            f"(douyin={ck['total_douyin_cookies']}, valid={ck['valid_cookies']}, login={ck['has_login_session']})"
        )
        for issue in ck.get("issues", []):
            print(f"    - {issue}")
    return 0 if ok else 1


def _cmd_cookie(args: argparse.Namespace, cfg: AppConfig) -> int:
    if args.cookie_action == "check":
        report = inspect_cookies(cfg.cookies_file_path)
        if args.probe:
            report.probe = probe_cookies(cfg, url=args.url)
            probe_state = report.probe.get("auth_state")
            if probe_state in ("verification_required", "login_required"):
                report.status = "expired"
                report.issues.append(f"在线探测结果: {report.probe.get('auth_reason') or probe_state}")

        if args.json:
            _print_json(report.to_dict())
        else:
            print(f"Cookie 状态: {report.status}")
            print(f"文件路径   : {report.cookies_file}")
            print(
                f"条数统计   : douyin={report.total_douyin_cookies}, "
                f"valid={report.valid_cookies}, expired={report.expired_cookies}, "
                f"session={report.session_cookies}, login={report.has_login_session}"
            )
            if report.file_age_days is not None:
                print(f"文件距今   : {report.file_age_days} 天")
            for issue in report.issues:
                print(f"  ! {issue}")
            if report.probe:
                print(f"在线探测   : {report.probe.get('auth_state')} ({report.probe.get('title', '')})")
        return 0 if report.status in ("ok", "warning") else 2

    if args.cookie_action == "refresh":
        summary = refresh_cookies(
            cfg,
            headed=args.headed,
            url=args.url,
            wait_seconds=args.wait_seconds,
        )
        if args.json:
            _print_json(summary)
        else:
            print(
                f"Cookie 已更新 -> {summary.get('cookies_file')} "
                f"(douyin={summary.get('douyin_cookies')}, page_status={summary.get('page_status')})"
            )
            if summary.get("page_reason"):
                print(f"提示: {summary['page_reason']}")
        return 0

    return 2


def _cmd_run(args: argparse.Namespace, cfg: AppConfig) -> int:
    targets = list(args.targets)
    parsed_items = []
    for t in targets:
        p = Path(t)
        if p.exists() and p.is_file():
            parsed_items.extend(parse_inputs_from_file(p))
        else:
            parsed = parse_douyin_input(t)
            if parsed:
                parsed_items.append(parsed)

    if not parsed_items:
        print("错误: 未从输入中识别出有效的抖音链接或视频 ID。", file=sys.stderr)
        return 2

    export_obsidian = not args.no_obsidian
    sync_vault = False if args.no_vault_sync else None
    headed_override = True if args.headed else (False if args.headless else None)

    if len(parsed_items) == 1:
        try:
            res = process_single_video(
                parsed=parsed_items[0],
                config=cfg,
                engine=args.engine,
                export_obsidian=export_obsidian,
                sync_vault=sync_vault,
                force=args.force,
                skip_download=args.skip_download,
                chunk_sec=args.chunk_sec,
                headed=headed_override,
            )
        except CookieAuthError as exc:
            res = ItemRunResult(
                input_url=parsed_items[0].url,
                video_id=parsed_items[0].video_id,
                title="",
                status="auth_required",
                message=exc.reason,
            )
        except Exception as exc:
            res = ItemRunResult(
                input_url=parsed_items[0].url,
                video_id=parsed_items[0].video_id,
                title="",
                status="failed",
                message=str(exc),
            )
        if args.json:
            _print_json(res.to_dict())
        else:
            _print_summary_table([res])
        if res.status == "auth_required":
            return 3
        return 0 if res.status in ("ok", "skipped") else 1

    results = run_batch(
        items=parsed_items,
        config=cfg,
        engine=args.engine,
        export_obsidian=export_obsidian,
        sync_vault=sync_vault,
        force=args.force,
        chunk_sec=args.chunk_sec,
        delay_seconds=args.delay,
        headed=headed_override,
    )
    if args.json:
        _print_json([r.to_dict() for r in results])
    else:
        _print_summary_table(results)

    if any(r.status == "auth_required" for r in results):
        return 3
    return 0 if all(r.status in ("ok", "skipped") for r in results) else 1


def _cmd_batch(args: argparse.Namespace, cfg: AppConfig) -> int:
    source_path = Path(args.file)
    if not source_path.exists():
        print(f"错误: 链接文件不存在: {source_path}", file=sys.stderr)
        return 2
    items = parse_inputs_from_file(source_path)
    if not items:
        print(f"错误: {source_path} 中未解析出任何有效抖音链接。", file=sys.stderr)
        return 2

    headed_override = True if args.headed else (False if args.headless else None)
    results = run_batch(
        items=items,
        config=cfg,
        engine=args.engine,
        export_obsidian=not args.no_obsidian,
        sync_vault=False if args.no_vault_sync else None,
        force=args.force,
        chunk_sec=args.chunk_sec,
        delay_seconds=args.delay,
        failed_out_path=Path(args.failed_out) if args.failed_out else None,
        headed=headed_override,
    )
    if args.json:
        _print_json([r.to_dict() for r in results])
    else:
        _print_summary_table(results)

    if any(r.status == "auth_required" for r in results):
        return 3
    return 0 if all(r.status in ("ok", "skipped") for r in results) else 1


def _cmd_export(args: argparse.Namespace, cfg: AppConfig) -> int:
    work_dir = cfg.work_dir_path / args.video_id
    result = load_cached_result(work_dir, args.video_id)
    outcome = export_to_obsidian(
        result=result,
        config=cfg,
        force=args.force,
        sync_vault=False if args.no_vault_sync else None,
    )
    payload = {
        "exported": outcome.exported,
        "skipped": outcome.skipped,
        "reason": outcome.reason,
        "clipping_path": str(outcome.clipping_path) if outcome.clipping_path else "",
        "raw_dir": str(outcome.raw_dir) if outcome.raw_dir else "",
        "index_updated": outcome.index_updated,
        "log_updated": outcome.log_updated,
    }
    if args.json:
        _print_json(payload)
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if (outcome.exported or outcome.skipped) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dy",
        description="抖音视频提取、语音转录与 Obsidian 知识库落盘 CLI",
    )
    parser.add_argument("--config", default="", help="指定自定义 config.yaml 路径")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="检查 Python/Node/Playwright/ffmpeg/API Key/Obsidian 配置")
    p_doc.add_argument("--json", action="store_true", help="输出 JSON 格式")

    # cookie
    p_ck = sub.add_parser("cookie", help="检测或刷新抖音 Cookie")
    ck_sub = p_ck.add_subparsers(dest="cookie_action", required=True)

    p_ck_check = ck_sub.add_parser("check", help="检查 cookies.txt 有效性与关键字段")
    p_ck_check.add_argument("--probe", action="store_true", help="通过无头页面探测当前 Cookie 是否触发验证")
    p_ck_check.add_argument("--url", default="", help="探测目标 URL（默认首页）")
    p_ck_check.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_ck_ref = ck_sub.add_parser("refresh", help="刷新 cookies.txt")
    p_ck_ref.add_argument("--headed", action="store_true", help="弹出可见浏览器窗口，手动登录/验证后按回车保存")
    p_ck_ref.add_argument("--url", default="", help="打开的目标页面 URL")
    p_ck_ref.add_argument("--wait-seconds", type=int, default=None, help="自动等待秒数（非交互模式）")
    p_ck_ref.add_argument("--json", action="store_true", help="输出 JSON 格式")

    # run
    p_run = sub.add_parser("run", help="处理单条或多条抖音链接（支持分享口令/短链/txt文件）")
    p_run.add_argument("targets", nargs="+", help="抖音链接、分享文案、视频 ID 或链接列表文件")
    p_run.add_argument("--engine", choices=["siliconflow", "whisper"], default=None, help="转录引擎")
    p_run.add_argument("--chunk-sec", type=int, default=None, help="分段时长（秒）")
    p_run.add_argument("--no-obsidian", action="store_true", help="仅本地转录，不写入 Obsidian 知识库")
    p_run.add_argument("--no-vault-sync", action="store_true", help="写入 Clippings 但不更新 INDEX.md 和 log.md")
    p_run.add_argument("--force", action="store_true", help="强制覆盖知识库中已存在的同一视频")
    p_run.add_argument("--skip-download", action="store_true", help="复用本地 tmp 中已下载的视频")
    p_run.add_argument("--headed", action="store_true", help="弹出可见浏览器，遇验证时原地等待手动完成后自动继续")
    p_run.add_argument("--headless", action="store_true", help="强制使用无头模式（覆盖 config.yaml 中的 default_headed）")
    p_run.add_argument("--delay", type=float, default=2.0, help="多条链接之间的间隔秒数")
    p_run.add_argument("--json", action="store_true", help="输出 JSON 格式")

    # batch
    p_bat = sub.add_parser("batch", help="批量处理 txt 文件中的抖音链接列表")
    p_bat.add_argument("file", help="包含抖音链接或分享文案的文本文件")
    p_bat.add_argument("--engine", choices=["siliconflow", "whisper"], default=None, help="转录引擎")
    p_bat.add_argument("--chunk-sec", type=int, default=None, help="分段时长（秒）")
    p_bat.add_argument("--no-obsidian", action="store_true", help="仅本地转录，不写入 Obsidian 知识库")
    p_bat.add_argument("--no-vault-sync", action="store_true", help="不更新 INDEX.md 和 log.md")
    p_bat.add_argument("--force", action="store_true", help="强制覆盖已存在的记录")
    p_bat.add_argument("--headed", action="store_true", help="弹出可见浏览器，遇验证时原地等待手动完成后自动继续")
    p_bat.add_argument("--headless", action="store_true", help="强制使用无头模式")
    p_bat.add_argument("--delay", type=float, default=2.0, help="每条之间的间隔秒数")
    p_bat.add_argument("--failed-out", default="", help="失败链接导出路径（默认 failed_urls.txt）")
    p_bat.add_argument("--json", action="store_true", help="输出 JSON 格式")

    # export
    p_exp = sub.add_parser("export", help="将本地已转录缓存重新导出到 Obsidian")
    p_exp.add_argument("video_id", help="抖音视频 ID（需在 tmp/<video_id>/ 中已有转录缓存）")
    p_exp.add_argument("--no-vault-sync", action="store_true", help="不更新 INDEX.md 和 log.md")
    p_exp.add_argument("--force", action="store_true", help="覆盖已存在的剪藏")
    p_exp.add_argument("--json", action="store_true", help="输出 JSON 格式")

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config(args.config or None)

    if args.command == "doctor":
        return _cmd_doctor(cfg, as_json=args.json)
    if args.command == "cookie":
        return _cmd_cookie(args, cfg)
    if args.command == "run":
        return _cmd_run(args, cfg)
    if args.command == "batch":
        return _cmd_batch(args, cfg)
    if args.command == "export":
        return _cmd_export(args, cfg)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
