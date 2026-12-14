"""Shared DQC file contract, schema validation, and append-only state merging.

Hard concurrency & zero-coupling invariants:
1. Quant-Platform is the SOLE writer of $QUANT_DATA_ROOT/dqc/issues.jsonl.
2. Quant-Harness is the SOLE writer of $QUANT_DATA_ROOT/dqc/issue_updates.jsonl
   (append-only, guarded by fcntl.flock).
3. monitor_state.json is a rebuildable derived cache, NOT a source of truth;
   if missing or corrupted it can be reconstructed from issues.jsonl history.
"""

from __future__ import annotations

import datetime as _dt
import fcntl
import hashlib
import os
import tempfile
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CATEGORIES = ("data_repair", "quality_tracking", "caliber_review", "coverage_alert")
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
SUGGESTED_ACTIONS = ("refetch", "backfill", "investigate", "monitor", "exempt")
STATUSES = ("open", "auto_resolved", "manually_resolved", "exempted")
TERMINAL_STATUSES = ("auto_resolved", "manually_resolved", "exempted")

REQUIRED_ISSUE_FIELDS = (
    "issue_id",
    "run_id",
    "created_at",
    "asset_type",
    "trade_date",
    "source",
    "category",
    "severity",
    "rule_id",
    "rule_name",
    "description",
    "suggested_action",
    "action_params",
    "status",
)


def dqc_dir(data_root: Path) -> Path:
    return data_root / "dqc"


def secure_dir(path: Path) -> Path:
    """Create a directory private to this user, whatever the umask.

    `mkdir(mode=...)` is masked by the process umask — under umask 0002 the
    DQC queue lands 0775 and `check_runtime` then refuses the directory this
    code just created. chmod after creation is the only umask-independent
    way. A directory that already existed is left alone: tightening someone
    else's directory is not this function's call, and `check_runtime` still
    refuses it with a message.
    """
    path = Path(path)
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    return path


def write_private(path: Path, text: str, encoding: str = "utf-8") -> Path:
    """Write a file 0600 without following a planted symlink.

    `write_text` takes its mode from the umask (0664 under 0002), which
    `check_runtime` rejects as writable by other users. Same O_NOFOLLOW,
    same 0600 as the append path — one trust posture for every queue file.
    """
    path = Path(path)
    secure_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)  # O_CREAT leaves an existing file's mode alone
    with os.fdopen(fd, "w", encoding=encoding) as fh:
        fh.write(text)
    return path


def check_runtime(data_root: Path, platform_root: Path | None):
    """Cron may run only from a trusted checkout, outside managed task shells."""
    here = Path(__file__).resolve()
    if ".quant-releases" in here.parts or os.environ.get("MULTICA_TASK_ID") or os.environ.get("MULTICA_AGENT_ID"):
        raise ValueError("live DQC requires the operator checkout outside an agent task")
    queue = dqc_dir(data_root)
    roots = [data_root, queue, here.parent, here.parent.parent]
    if platform_root is not None:
        roots.append(platform_root)
    for root in roots:
        if root.is_symlink() or not root.is_dir() or root.stat().st_mode & 0o022:
            raise ValueError(f"missing, linked or writable by other users: {root}")
        if root.stat().st_uid not in (0, os.geteuid()):
            raise ValueError(f"untrusted directory owner: {root}")
    protected = list(here.parent.glob("*.py"))
    if platform_root is not None:
        protected.extend(platform_root / rel for rel in ("scripts", "scripts/ingestion",
                          "scripts/ingestion/fetch_daily.py", "scripts/__init__.py",
                          "scripts/ingestion/__init__.py"))
    for path in protected:
        if path.is_symlink() or (path.exists() and (path.stat().st_mode & 0o022
                or path.stat().st_uid not in (0, os.geteuid()))):
            raise ValueError(f"unsafe DQC code path: {path}")
    for name in ("issues.jsonl", "issue_updates.jsonl", "exemptions_pending.jsonl",
                 "monitor_state.json", "reports", ".dispatch.lock"):
        path = queue / name
        if path.is_symlink() or (path.exists() and (path.stat().st_mode & 0o022
                or path.stat().st_uid not in (0, os.geteuid())
                or not (path.is_dir() if name == "reports" else path.is_file()))):
            raise ValueError(f"unsafe DQC path: {name}")
    if not issues_path(data_root).is_file():
        raise ValueError("missing DQC issues.jsonl")


def open_dispatch_lock(data_root):
    path = dqc_dir(data_root) / ".dispatch.lock"
    return os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+")


def reserve_repair(data_root: Path, issue_id: str) -> Path:
    """An interrupted forced fetch needs operator reconciliation before replay."""
    token = hashlib.sha256(issue_id.encode()).hexdigest()
    path = dqc_dir(data_root) / (".repair-" + token)
    try:
        stream = path.open("x", encoding="utf-8")
    except FileExistsError as exc:
        raise ValueError(f"unconfirmed repair, reconcile {path.name} before retry") from exc
    try:
        with stream:
            stream.write(json.dumps({"issue_id": issue_id}) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError:
        # We created this marker and no fetch has started yet.
        path.unlink(missing_ok=True)
        raise
    return path


def issues_path(data_root: Path) -> Path:
    return dqc_dir(data_root) / "issues.jsonl"


def updates_path(data_root: Path) -> Path:
    return dqc_dir(data_root) / "issue_updates.jsonl"


def monitor_state_path(data_root: Path) -> Path:
    return dqc_dir(data_root) / "monitor_state.json"


def exemptions_pending_path(data_root: Path) -> Path:
    return dqc_dir(data_root) / "exemptions_pending.jsonl"


@dataclass
class DQCIssue:
    issue_id: str
    run_id: str
    created_at: str
    asset_type: str
    trade_date: str
    source: str
    category: str
    severity: str
    rule_id: str
    rule_name: str
    description: str
    suggested_action: str
    action_params: dict[str, Any]
    status: str
    secondary_source: str | None = None
    failing_rate: float | None = None
    failing_count: int | None = None
    total_rows: int | None = None
    sample_tickers: list[str] = field(default_factory=list)
    max_abs_diff: float | None = None
    resolved_at: str | None = None
    resolution: str | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DQCIssue":
        if not isinstance(raw, dict):
            raise ValueError("DQCIssue payload must be a JSON object")
        missing = [k for k in REQUIRED_ISSUE_FIELDS if k not in raw or raw[k] is None]
        if missing:
            raise ValueError(f"DQCIssue missing required fields: {missing}")

        if not isinstance(raw["issue_id"], str) or not raw["issue_id"].strip():
            raise ValueError("issue_id must be a nonempty string")
        category = str(raw["category"])
        if category not in CATEGORIES:
            raise ValueError(f"Invalid category {category!r}; expected one of {CATEGORIES}")

        severity = str(raw["severity"])
        if severity not in SEVERITIES:
            raise ValueError(f"Invalid severity {severity!r}; expected one of {SEVERITIES}")

        action = str(raw["suggested_action"])
        if action not in SUGGESTED_ACTIONS:
            raise ValueError(
                f"Invalid suggested_action {action!r}; expected one of {SUGGESTED_ACTIONS}"
            )

        status = str(raw["status"])
        if status not in STATUSES:
            raise ValueError(f"Invalid status {status!r}; expected one of {STATUSES}")

        action_params = raw["action_params"]
        if not isinstance(action_params, dict):
            raise ValueError("action_params must be a JSON object")

        sample_tickers = raw.get("sample_tickers")
        if sample_tickers is None:
            sample_tickers = []
        elif not isinstance(sample_tickers, list):
            raise ValueError("sample_tickers must be a list")

        return cls(
            issue_id=str(raw["issue_id"]),
            run_id=str(raw["run_id"]),
            created_at=str(raw["created_at"]),
            asset_type=str(raw["asset_type"]),
            trade_date=str(raw["trade_date"]),
            source=str(raw["source"]),
            secondary_source=raw.get("secondary_source"),
            category=category,
            severity=severity,
            rule_id=str(raw["rule_id"]),
            rule_name=str(raw["rule_name"]),
            description=str(raw["description"]),
            failing_rate=raw.get("failing_rate"),
            failing_count=raw.get("failing_count"),
            total_rows=raw.get("total_rows"),
            sample_tickers=[str(t) for t in sample_tickers],
            max_abs_diff=raw.get("max_abs_diff"),
            suggested_action=action,
            action_params=dict(action_params),
            status=status,
            resolved_at=raw.get("resolved_at"),
            resolution=raw.get("resolution"),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DQCIssueUpdate:
    issue_id: str
    status: str
    updated_at: str
    resolved_at: str | None = None
    resolution: str | None = None
    dispatched_action: str | None = None
    dispatch_date: str | None = None
    detail: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.issue_id, str) or not self.issue_id.strip():
            raise ValueError("issue_id is required")
        if self.dispatched_action is not None and not isinstance(self.dispatched_action, str):
            raise ValueError("invalid dispatched_action")
        if self.status not in STATUSES:
            raise ValueError(f"Invalid status {self.status!r}; expected one of {STATUSES}")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DQCIssueUpdate":
        if not isinstance(raw, dict):
            raise ValueError("DQCIssueUpdate payload must be a JSON object")
        return cls(
            issue_id=raw["issue_id"],
            status=str(raw["status"]),
            updated_at=str(raw["updated_at"]),
            resolved_at=raw.get("resolved_at"),
            resolution=raw.get("resolution"),
            dispatched_action=raw.get("dispatched_action"),
            dispatch_date=raw.get("dispatch_date"),
            detail=raw.get("detail"),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_jsonl_lines(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    if path.is_symlink():
        raise ValueError(f"unsafe JSONL symlink: {path.name}")
    if not path.is_file():
        return [], [f"missing {path.name}"] if path.name == "issues.jsonl" else []
    records: list[dict[str, Any]] = []
    warnings: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for lineno, line in enumerate(fh, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                warnings.append(f"{path.name}:{lineno}: malformed JSON ({exc})")
                continue
            if not isinstance(obj, dict):
                warnings.append(f"{path.name}:{lineno}: expected JSON object")
                continue
            records.append(obj)
    return records, warnings


def load_effective_issues(data_root: Path) -> tuple[list[DQCIssue], list[str]]:
    """Read issues.jsonl and merge latest status per issue_id from issue_updates.jsonl."""
    raw_issues, warnings = _read_jsonl_lines(issues_path(data_root))
    raw_updates, update_warnings = _read_jsonl_lines(updates_path(data_root))
    warnings.extend(update_warnings)

    latest_updates: dict[str, DQCIssueUpdate] = {}
    for idx, raw in enumerate(raw_updates, start=1):
        try:
            upd = DQCIssueUpdate.from_dict(raw)
        except (KeyError, ValueError) as exc:
            warnings.append(f"issue_updates.jsonl#{idx}: invalid update ({exc})")
            continue
        latest_updates[upd.issue_id] = upd

    issues_by_id: dict[str, DQCIssue] = {}
    ordered_ids: list[str] = []
    for idx, raw in enumerate(raw_issues, start=1):
        try:
            issue = DQCIssue.from_dict(raw)
        except ValueError as exc:
            warnings.append(f"issues.jsonl#{idx}: invalid issue ({exc})")
            continue
        if issue.issue_id not in issues_by_id:
            ordered_ids.append(issue.issue_id)
        issues_by_id[issue.issue_id] = issue

    effective: list[DQCIssue] = []
    for iid in ordered_ids:
        issue = issues_by_id[iid]
        upd = latest_updates.get(iid)
        if upd is not None:
            issue.status = upd.status
            if upd.resolved_at is not None:
                issue.resolved_at = upd.resolved_at
            if upd.resolution is not None:
                issue.resolution = upd.resolution
        effective.append(issue)

    return effective, warnings


def pending_exemptions(data_root: Path) -> set[str]:
    rows, warnings = _read_jsonl_lines(exemptions_pending_path(data_root))
    if warnings or any(not isinstance(r.get("issue_id"), str) for r in rows):
        raise ValueError("invalid exemptions_pending.jsonl")
    return {row["issue_id"] for row in rows}


def load_dispatched_today(data_root: Path, today_str: str) -> set[str]:
    """Return issue_ids already dispatched on `today_str` (YYYY-MM-DD) for idempotency."""
    raw_updates, _ = _read_jsonl_lines(updates_path(data_root))
    dispatched: set[str] = set()
    for raw in raw_updates:
        try:
            upd = DQCIssueUpdate.from_dict(raw)
        except (KeyError, ValueError):
            continue
        if upd.dispatch_date == today_str and upd.dispatched_action:
            dispatched.add(upd.issue_id)
    return dispatched


def load_ever_dispatched(
    data_root: Path,
    actions: tuple[str, ...] | set[str],
) -> set[str]:
    """Return issue_ids that have ever been dispatched with one of `actions`."""
    raw_updates, _ = _read_jsonl_lines(updates_path(data_root))
    action_set = set(actions)
    dispatched: set[str] = set()
    for raw in raw_updates:
        try:
            upd = DQCIssueUpdate.from_dict(raw)
        except (KeyError, ValueError):
            continue
        if upd.dispatched_action in action_set:
            dispatched.add(upd.issue_id)
    return dispatched


def append_jsonl_locked(path: Path, payload: dict[str, Any]) -> None:
    """Append one JSON object line to `path` under an exclusive advisory flock."""
    secure_dir(path.parent)
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def append_issue_update(data_root: Path, update: DQCIssueUpdate) -> None:
    """Append a status/dispatch update to $QUANT_DATA_ROOT/dqc/issue_updates.jsonl."""
    append_jsonl_locked(updates_path(data_root), update.to_dict())


def rebuild_monitor_state(issues: list[DQCIssue]) -> dict[str, dict[str, Any]]:
    """Deterministically reconstruct monitor_state from issues.jsonl history.

    monitor_state.json is a derived cache, not a source of truth. Grouping is
    keyed by `f"{asset_type}:{rule_id}"` over issues with `suggested_action == "monitor"`.
    """
    grouped: dict[str, set[str]] = {}
    for issue in issues:
        if issue.suggested_action != "monitor":
            continue
        key = f"{issue.asset_type}:{issue.rule_id}"
        grouped.setdefault(key, set()).add(issue.trade_date)

    state: dict[str, dict[str, Any]] = {}
    for key, date_set in grouped.items():
        dates = sorted(date_set)
        streak = _compute_trailing_streak(dates)
        state[key] = {
            "dates": dates,
            "last_trade_date": dates[-1],
            "consecutive_days": streak,
        }
    return state


def _compute_trailing_streak(sorted_dates: list[str]) -> int:
    """Count trailing consecutive trigger days allowing up to 3-day weekend gaps."""
    if not sorted_dates:
        return 0
    streak = 1
    for i in range(len(sorted_dates) - 1, 0, -1):
        try:
            d_curr = _dt.date.fromisoformat(sorted_dates[i])
            d_prev = _dt.date.fromisoformat(sorted_dates[i - 1])
        except ValueError:
            break
        delta = (d_curr - d_prev).days
        # 1 = next calendar day; 3 = true weekend gap (Fri -> Mon)
        if delta == 1 or (delta == 3 and d_prev.weekday() == 4 and d_curr.weekday() == 0):
            streak += 1
        else:
            break
    return streak


class MonitorState:
    """Derived cache tracking consecutive trigger days per (asset_type, rule_id)."""

    def __init__(self, data_root: Path, state: dict[str, dict[str, Any]] | None = None):
        self.data_root = data_root
        self.path = monitor_state_path(data_root)
        self.state: dict[str, dict[str, Any]] = state if state is not None else {}

    @classmethod
    def load_or_rebuild(
        cls, data_root: Path, issues: list[DQCIssue]
    ) -> "MonitorState":
        # The scan already loaded the complete history. Even well-formed
        # cache contents may predate a crash between update and cache save.
        return cls(data_root, rebuild_monitor_state(issues))

    def record_trigger(self, asset_type: str, rule_id: str, trade_date: str) -> int:
        key = f"{asset_type}:{rule_id}"
        entry = self.state.get(key) or {"dates": [], "consecutive_days": 0}
        dates = sorted(set(entry.get("dates") or []) | {trade_date})
        dates_up_to = [d for d in dates if d <= trade_date]
        streak_as_of = _compute_trailing_streak(dates_up_to)
        self.state[key] = {
            "dates": dates,
            "last_trade_date": dates[-1],
            "consecutive_days": _compute_trailing_streak(dates),
        }
        return streak_as_of

    def save(self) -> None:
        secure_dir(self.path.parent)
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".monitor-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self.state, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)
