"""DQC investigation report skeleton generator (Phase 1-2 deterministic layer).

Generates timestamped Markdown reports at:
  $QUANT_DATA_ROOT/dqc/reports/{issue_id}_{YYYYMMDDTHHMMSS}.md

Never overwrites prior reports so repeated investigations (e.g. after monitor
escalation) preserve full history. Leaves the 3-way root-cause conclusion blank
for Phase 3 (data-diagnostician agent) or human triage.
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass
from pathlib import Path

from dqc.contract import DQCIssue, dqc_dir

_UNSAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_issue_id(issue_id: str) -> str:
    """Sanitize an issue_id so it is safe to embed in a report filename."""
    cleaned = _UNSAFE_ID_RE.sub("_", issue_id).replace("..", "_").lstrip(".")
    return cleaned or "issue"


@dataclass
class InvestigationResult:
    issue_id: str
    report_path: Path
    dry_run: bool = False


def render_investigation_markdown(issue: DQCIssue, generated_at: str) -> str:
    params = issue.action_params or {}
    field = params.get("field", "-")
    primary = params.get("primary") or issue.source
    secondary = params.get("secondary") or issue.secondary_source or "-"
    max_abs_diff = (
        params.get("max_abs_diff")
        if params.get("max_abs_diff") is not None
        else issue.max_abs_diff
    )
    raw_tickers = params.get("sample_tickers")
    if raw_tickers is None:
        tickers = issue.sample_tickers or []
    elif isinstance(raw_tickers, (list, tuple)):
        tickers = list(raw_tickers)
    else:
        tickers = [raw_tickers]
    tickers_str = ", ".join(str(t) for t in tickers) if tickers else "(none)"

    lines = [
        f"# DQC Investigation Report: {issue.issue_id}",
        "",
        f"- **Generated At**: {generated_at}",
        f"- **Run ID**: {issue.run_id}",
        f"- **Asset Type**: {issue.asset_type}",
        f"- **Trade Date**: {issue.trade_date}",
        f"- **Category / Severity**: {issue.category} / {issue.severity}",
        f"- **Rule**: {issue.rule_id} (`{issue.rule_name}`)",
        f"- **Description**: {issue.description}",
        "",
        "## Cross-Source & Metric Snapshot",
        "",
        f"- **Primary Source**: `{primary}`",
        f"- **Secondary Source**: `{secondary}`",
        f"- **Field**: `{field}`",
        f"- **Max Abs Diff**: `{max_abs_diff}`",
        f"- **Failing Rate / Count**: `{issue.failing_rate}` ({issue.failing_count} / {issue.total_rows})",
        f"- **Sample Tickers**: {tickers_str}",
        "",
        "## Root-Cause Triage (Phase 3 / Human Decision)",
        "",
        "- [ ] **真错需升级**（上游数据异常或规则命中真实缺陷，需修复）",
        "- [ ] **口径差异建议加入豁免**（双源合理口径差异，更新豁免清单后标记 `exempted`）",
        "- [ ] **临时抖动可关闭**（已自愈或偶发噪声，标记 `manually_resolved`）",
        "",
        "### Notes",
        "",
        "_Pending diagnosis._",
        "",
    ]
    return "\n".join(lines)


def run_investigation(
    issue: DQCIssue,
    data_root: Path,
    *,
    dry_run: bool = False,
    now: _dt.datetime | None = None,
) -> InvestigationResult:
    now_dt = now or _dt.datetime.now(_dt.timezone.utc).astimezone()
    ts_slug = now_dt.strftime("%Y%m%dT%H%M%S")
    reports_dir = dqc_dir(data_root) / "reports"
    safe_id = sanitize_issue_id(issue.issue_id)
    report_path = reports_dir / f"{safe_id}_{ts_slug}.md"

    if not dry_run:
        reports_dir.mkdir(parents=True, exist_ok=True)
        content = render_investigation_markdown(
            issue, now_dt.isoformat(timespec="seconds")
        )
        idx = 0
        while True:
            suffix = "" if idx == 0 else f"_{idx}"
            candidate = reports_dir / f"{safe_id}_{ts_slug}{suffix}.md"
            try:
                with candidate.open("x", encoding="utf-8") as fh:
                    fh.write(content)
                report_path = candidate
                break
            except FileExistsError:
                idx += 1

    return InvestigationResult(
        issue_id=issue.issue_id,
        report_path=report_path,
        dry_run=dry_run,
    )
