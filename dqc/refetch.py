#!/usr/bin/env python3
"""DQC refetch & fallback backfill executor.

Invokes Quant-Platform's CLI (`python -m scripts.ingestion.fetch_daily ... --force`)
via subprocess. Zero Python imports from Quant-Platform.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import fcntl
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

if __name__ == "__main__":
    _repo_root = str(Path(__file__).resolve().parent.parent)
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from dqc.contract import (  # noqa: E402
    DQCIssue,
    DQCIssueUpdate,
    append_issue_update,
    check_runtime,
    reserve_repair,
    open_dispatch_lock,
    load_effective_issues,
)

DEFAULT_TIMEOUT_SEC = 300


@dataclass
class RefetchResult:
    issue_id: str
    final_status: str
    resolution: str
    primary_source: str
    primary_exit_code: int | None
    fallback_source: str | None = None
    fallback_exit_code: int | None = None
    fallback_used: bool = False
    needs_critical_alert: bool = False
    error_summary: str | None = None
    dry_run: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def build_fetch_cmd(
    asset_type: str,
    trade_date: str,
    source: str,
    python_exe: str | None = None,
) -> list[str]:
    return [
        python_exe or sys.executable,
        "-m",
        "scripts.ingestion.fetch_daily",
        "--asset-type",
        asset_type,
        "--date",
        trade_date,
        "--source",
        source,
        "--force",
    ]


def _run_fetch(
    cmd: list[str],
    platform_root: Path,
    timeout: int,
    runner: Callable[..., subprocess.CompletedProcess],
    data_root: Path | None,
) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items()
           if k in ("HOME", "PATH", "LANG", "LC_ALL", "TZ", "QUANT_DATA_ROOT",
                    "VIRTUAL_ENV", "SSL_CERT_FILE")}
    env["QUANT_PLATFORM_ROOT"] = str(platform_root.resolve())
    if data_root is not None:
        env["QUANT_DATA_ROOT"] = str(data_root.resolve())
    try:
        proc = runner(
            cmd,
            cwd=str(platform_root),
            timeout=timeout,
            # Platform credentials are provisioned separately from task and
            # notification credentials. Do not copy the parent environment.
            env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            text=True,
        )
        return proc.returncode, f"fetch_daily exit {proc.returncode}"
    except subprocess.TimeoutExpired:
        return 124, f"timeout after {timeout}s"
    except OSError:
        return 127, "fetch_daily could not start"


def validate_refetch(issue: DQCIssue, timeout: int) -> tuple[str, str, str, str | None]:
    """Validate all request fields before reserving or starting a fetch."""
    params = issue.action_params or {}
    asset_type = str(params.get("asset_type") or issue.asset_type)
    trade_date = str(params.get("trade_date") or issue.trade_date)
    retry_source = str(params.get("retry_source") or issue.source)
    fallback_source = params.get("fallback_source") or issue.secondary_source
    if fallback_source is not None:
        fallback_source = str(fallback_source)

    if asset_type != issue.asset_type or trade_date != issue.trade_date:
        raise ValueError("repair parameters disagree with issue asset/date")
    if _dt.date.fromisoformat(trade_date).isoformat() != trade_date:
        raise ValueError("invalid trade date")
    for identifier in (asset_type, retry_source, fallback_source):
        if identifier is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", identifier):
            raise ValueError("invalid asset or source identifier")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    return asset_type, trade_date, retry_source, fallback_source


def execute_refetch(
    issue: DQCIssue,
    platform_root: Path,
    *,
    timeout: int = DEFAULT_TIMEOUT_SEC,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    python_exe: str | None = None,
    data_root: Path | None = None,
) -> RefetchResult:
    """Execute primary refetch and optional fallback backfill for one DQCIssue."""
    asset_type, trade_date, retry_source, fallback_source = validate_refetch(issue, timeout)

    # Direct backfill action targets fallback_source immediately when specified.
    if issue.suggested_action == "backfill" and fallback_source:
        cmd = build_fetch_cmd(asset_type, trade_date, fallback_source, python_exe)
        if dry_run:
            return RefetchResult(
                issue_id=issue.issue_id,
                final_status="auto_resolved",
                resolution=f"dry_run:backfill_from_{fallback_source}",
                primary_source=fallback_source,
                primary_exit_code=0,
                fallback_source=fallback_source,
                fallback_used=True,
                dry_run=True,
            )
        rc, err = _run_fetch(cmd, platform_root, timeout, runner, data_root)
        if rc == 0:
            return RefetchResult(
                issue_id=issue.issue_id,
                final_status="auto_resolved",
                resolution=f"backfill_from_{fallback_source}",
                primary_source=fallback_source,
                primary_exit_code=0,
                fallback_source=fallback_source,
                fallback_exit_code=0,
                fallback_used=True,
            )
        return RefetchResult(
            issue_id=issue.issue_id,
            final_status="open",
            resolution="backfill_failed",
            primary_source=fallback_source,
            primary_exit_code=rc,
            fallback_source=fallback_source,
            fallback_exit_code=rc,
            fallback_used=True,
            needs_critical_alert=True,
            error_summary=err or f"exit {rc}",
        )

    primary_cmd = build_fetch_cmd(asset_type, trade_date, retry_source, python_exe)
    if dry_run:
        return RefetchResult(
            issue_id=issue.issue_id,
            final_status="auto_resolved",
            resolution="dry_run:refetch_success",
            primary_source=retry_source,
            primary_exit_code=0,
            fallback_source=fallback_source,
            dry_run=True,
        )

    rc_primary, err_primary = _run_fetch(primary_cmd, platform_root, timeout, runner, data_root)
    if rc_primary == 0:
        return RefetchResult(
            issue_id=issue.issue_id,
            final_status="auto_resolved",
            resolution="refetch_success",
            primary_source=retry_source,
            primary_exit_code=0,
            fallback_source=fallback_source,
        )

    if fallback_source and fallback_source != retry_source:
        fb_cmd = build_fetch_cmd(asset_type, trade_date, fallback_source, python_exe)
        rc_fb, err_fb = _run_fetch(fb_cmd, platform_root, timeout, runner, data_root)
        if rc_fb == 0:
            return RefetchResult(
                issue_id=issue.issue_id,
                final_status="auto_resolved",
                resolution=f"backfill_from_{fallback_source}",
                primary_source=retry_source,
                primary_exit_code=rc_primary,
                fallback_source=fallback_source,
                fallback_exit_code=0,
                fallback_used=True,
            )
        return RefetchResult(
            issue_id=issue.issue_id,
            final_status="open",
            resolution="refetch_failed_both_sources",
            primary_source=retry_source,
            primary_exit_code=rc_primary,
            fallback_source=fallback_source,
            fallback_exit_code=rc_fb,
            fallback_used=True,
            needs_critical_alert=True,
            error_summary=f"primary({retry_source})={rc_primary}: {err_primary}; "
                          f"fallback({fallback_source})={rc_fb}: {err_fb}",
        )

    return RefetchResult(
        issue_id=issue.issue_id,
        final_status="open",
        resolution="refetch_failed_no_fallback",
        primary_source=retry_source,
        primary_exit_code=rc_primary,
        fallback_source=fallback_source,
        needs_critical_alert=True,
        error_summary=err_primary or f"exit {rc_primary}",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dqc-refetch",
        description="Execute refetch/backfill for a single open DQC issue.",
    )
    parser.add_argument("--issue-id", required=True, help="Target DQC issue_id")
    parser.add_argument(
        "--data-root",
        default=os.environ.get("QUANT_DATA_ROOT", ""),
        help="Path to $QUANT_DATA_ROOT",
    )
    parser.add_argument(
        "--platform-root",
        default=os.environ.get("QUANT_PLATFORM_ROOT", ""),
        help="Path to Quant-Platform checkout",
    )
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SEC)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if not args.data_root or not args.platform_root:
        print(
            "dqc-refetch: --data-root (or QUANT_DATA_ROOT) and "
            "--platform-root (or QUANT_PLATFORM_ROOT) are required",
            file=sys.stderr,
        )
        return 2

    data_root = Path(args.data_root)
    platform_root = Path(args.platform_root)

    lock_fh = None
    try:
        if not args.dry_run:
            check_runtime(data_root, platform_root)
            lock_fh = open_dispatch_lock(data_root)
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("dqc-refetch: busy (another dispatch/refetch instance is running)",
                      file=sys.stderr)
                return 2

        issues, warnings = load_effective_issues(data_root)
        if warnings:
            print("dqc-refetch: invalid queue, inspect issues and updates", file=sys.stderr)
            return 2
        target = next((i for i in issues if i.issue_id == args.issue_id), None)
        if target is None:
            print(f"dqc-refetch: issue not found: {args.issue_id}", file=sys.stderr)
            return 2
        if target.status != "open":
            print(
                f"dqc-refetch: issue {args.issue_id} is {target.status}, not open",
                file=sys.stderr,
            )
            return 2

        if not args.dry_run:
            validate_refetch(target, args.timeout)
            reservation = reserve_repair(data_root, target.issue_id)
        res = execute_refetch(
            target, platform_root, timeout=args.timeout, dry_run=args.dry_run, data_root=data_root
        )
        if not args.dry_run:
            now_dt = _dt.datetime.now(_dt.timezone.utc).astimezone()
            now_iso = now_dt.isoformat(timespec="seconds")
            today_str = now_dt.date().isoformat()
            resolved_at = now_iso if res.final_status == "auto_resolved" else None
            append_issue_update(
                data_root,
                DQCIssueUpdate(
                    issue_id=target.issue_id,
                    status=res.final_status,
                    updated_at=now_iso,
                    resolved_at=resolved_at,
                    resolution=res.resolution,
                    dispatched_action=("backfill" if res.fallback_used else "refetch"),
                    dispatch_date=today_str,
                    detail=dict(res.to_dict(), manual=True, suggested_action=target.suggested_action),
                ),
            )
            reservation.unlink()
    except (OSError, ValueError) as exc:
        print(f"dqc-refetch: {exc}", file=sys.stderr)
        return 2
    finally:
        if lock_fh is not None:
            lock_fh.close()  # Closing also releases the advisory lock.

    if args.json:
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"{res.issue_id}: status={res.final_status} resolution={res.resolution}")

    return 0 if res.final_status == "auto_resolved" else 1


if __name__ == "__main__":
    raise SystemExit(main())
