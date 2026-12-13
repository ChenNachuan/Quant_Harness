"""Quant-Harness DQC (Data Quality Control) deterministic issue governance.

Zero-coupling contract layer: this package MUST NOT import any module from
Quant-Platform. All communication with Quant-Platform happens strictly via
$QUANT_DATA_ROOT/dqc/issues.jsonl (read-only), issue_updates.jsonl (append-only),
and subprocess CLI invocations.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dqc.contract import (
        CATEGORIES,
        SEVERITIES,
        STATUSES,
        SUGGESTED_ACTIONS,
        TERMINAL_STATUSES,
        DQCIssue,
        DQCIssueUpdate,
        MonitorState,
        append_issue_update,
        load_dispatched_today,
        load_effective_issues,
        load_ever_dispatched,
        rebuild_monitor_state,
    )
    from dqc.dispatcher import DispatchSummary, dispatch_issues
    from dqc.investigate import InvestigationResult, run_investigation
    from dqc.refetch import RefetchResult, execute_refetch

_EXPORTS: dict[str, tuple[str, str]] = {
    "CATEGORIES": ("dqc.contract", "CATEGORIES"),
    "SEVERITIES": ("dqc.contract", "SEVERITIES"),
    "STATUSES": ("dqc.contract", "STATUSES"),
    "SUGGESTED_ACTIONS": ("dqc.contract", "SUGGESTED_ACTIONS"),
    "TERMINAL_STATUSES": ("dqc.contract", "TERMINAL_STATUSES"),
    "DQCIssue": ("dqc.contract", "DQCIssue"),
    "DQCIssueUpdate": ("dqc.contract", "DQCIssueUpdate"),
    "MonitorState": ("dqc.contract", "MonitorState"),
    "append_issue_update": ("dqc.contract", "append_issue_update"),
    "load_dispatched_today": ("dqc.contract", "load_dispatched_today"),
    "load_effective_issues": ("dqc.contract", "load_effective_issues"),
    "load_ever_dispatched": ("dqc.contract", "load_ever_dispatched"),
    "rebuild_monitor_state": ("dqc.contract", "rebuild_monitor_state"),
    "DispatchSummary": ("dqc.dispatcher", "DispatchSummary"),
    "dispatch_issues": ("dqc.dispatcher", "dispatch_issues"),
    "InvestigationResult": ("dqc.investigate", "InvestigationResult"),
    "run_investigation": ("dqc.investigate", "run_investigation"),
    "RefetchResult": ("dqc.refetch", "RefetchResult"),
    "execute_refetch": ("dqc.refetch", "execute_refetch"),
}


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val

__all__ = [
    "CATEGORIES",
    "SEVERITIES",
    "STATUSES",
    "SUGGESTED_ACTIONS",
    "TERMINAL_STATUSES",
    "DQCIssue",
    "DQCIssueUpdate",
    "MonitorState",
    "DispatchSummary",
    "InvestigationResult",
    "RefetchResult",
    "append_issue_update",
    "load_dispatched_today",
    "load_effective_issues",
    "load_ever_dispatched",
    "rebuild_monitor_state",
    "dispatch_issues",
    "execute_refetch",
    "run_investigation",
]
