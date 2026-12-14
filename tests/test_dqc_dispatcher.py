"""Unit tests for dqc.dispatcher, dqc.refetch, dqc.investigate, and zero-coupling."""

from __future__ import annotations

import ast
import datetime as _dt
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from dqc.contract import DQCIssue, issues_path, load_effective_issues, secure_dir, updates_path, write_private  # noqa: E402
from dqc.dispatcher import dispatch_issues, send_webhook  # noqa: E402
from dqc.investigate import run_investigation  # noqa: E402


def _make_issue(issue_id: str, action: str, **overrides) -> dict:
    base = {
        "issue_id": issue_id,
        "run_id": "run-1",
        "created_at": "2026-11-30T16:10:00+08:00",
        "asset_type": "bars_daily",
        "trade_date": "2026-11-30",
        "source": "straightflush",
        "secondary_source": "qdc",
        "category": "data_repair",
        "severity": "CRITICAL",
        "rule_id": "L01",
        "rule_name": "price_positive",
        "description": "test issue",
        "sample_tickers": ["600519.SH"],
        "suggested_action": action,
        "action_params": {
            "asset_type": "bars_daily",
            "trade_date": "2026-11-30",
            "retry_source": "straightflush",
            "fallback_source": "qdc",
            "field": "amount",
            "primary": "straightflush",
            "secondary": "qdc",
            "max_abs_diff": 12500.5,
        },
        "status": "open",
    }
    base.update(overrides)
    return base


def _write_issues(root: Path, rows: list[dict]) -> None:
    p = issues_path(root)
    secure_dir(p.parent)
    write_private(
        p,
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
    )


class TestDQCDispatcher(unittest.TestCase):
    def test_zero_coupling_no_quant_platform_imports(self) -> None:
        for py_file in (REPO_ROOT / "dqc").glob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name.startswith("quant_platform"),
                            f"{py_file} imports {alias.name}",
                        )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(
                        node.module.startswith("quant_platform"),
                        f"{py_file} imports from {node.module}",
                    )

    def test_utc_and_missing_or_corrupt_queue_are_visible(self):
        from dqc.dispatcher import main, _parse_iso_datetime
        utc = _parse_iso_datetime("2026-11-30T16:10:00Z")
        self.assertEqual(utc.utcoffset(), _dt.timedelta(0))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(main(["--data-root", td, "--dry-run"]), 2)
            _write_issues(root, [_make_issue("DQC-1", "refetch")])
            write_private(updates_path(root), "{")
            result = dispatch_issues(root, root, runner=lambda *a, **kw: self.fail("replayed"))
            self.assertTrue(result.warnings)
            self.assertFalse(result.dispatch_errors)
            self.assertEqual(updates_path(root).read_text(), "{")

    def test_invalid_repair_requests_leave_both_entry_points_retryable(self):
        from unittest import mock
        from dqc.refetch import main as refetch_main
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cli = ["--data-root", td, "--platform-root", td, "--issue-id", "DQC-1"]
            runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
            for timeout, params in ((0, {}), (60, {"trade_date": "2026-11-29"})):
                _write_issues(root, [_make_issue("DQC-1", "refetch", action_params=params)])
                with mock.patch("dqc.refetch._run_fetch") as fetch:
                    self.assertEqual(refetch_main(cli + ["--timeout", str(timeout)]), 2)
                    fetch.assert_not_called()
                self.assertFalse(list((root / "dqc").glob(".repair-*")))
                result = dispatch_issues(root, root, timeout=timeout, runner=runner)
                self.assertEqual(result.dispatch_errors, 1)
                self.assertFalse(list((root / "dqc").glob(".repair-*")))
                runner.assert_not_called()
            _write_issues(root, [_make_issue("DQC-1", "refetch")])
            self.assertEqual(dispatch_issues(root, root, runner=runner).auto_resolved, 1)
            runner.assert_called_once()

    def test_reservation_syncs_file_then_directory_and_cleans_failed_creations(self):
        import os
        import stat
        from unittest import mock
        from dqc.contract import reserve_repair
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_issues(root, [])
            for fail_at in (1, 2):
                synced = []

                def sync(fd):
                    synced.append(stat.S_ISDIR(os.fstat(fd).st_mode))
                    if len(synced) == fail_at:
                        raise OSError("disk error")

                with mock.patch("dqc.contract.os.fsync", side_effect=sync):
                    with self.assertRaisesRegex(OSError, "disk error"):
                        reserve_repair(root, "DQC-1")
                self.assertEqual(synced, [False, True][:fail_at])
                self.assertFalse(list((root / "dqc").glob(".repair-*")))
            path = reserve_repair(root, "DQC-1")
            with self.assertRaisesRegex(ValueError, "unconfirmed repair"):
                reserve_repair(root, "DQC-1")
            self.assertTrue(path.is_file())

    def test_manual_refetch_reports_lock_open_failure(self):
        from unittest import mock
        from dqc.refetch import main as refetch_main
        with tempfile.TemporaryDirectory() as td:
            _write_issues(Path(td), [_make_issue("DQC-1", "refetch")])
            with mock.patch("dqc.refetch.open_dispatch_lock", side_effect=OSError("lock denied")), \
                    mock.patch("sys.stderr") as err:
                rc = refetch_main(["--data-root", td, "--platform-root", td, "--issue-id", "DQC-1"])
                self.assertEqual(rc, 2)
                err.write.assert_any_call("dqc-refetch: lock denied")

    def test_repair_crash_is_not_replayed_and_child_receives_no_task_secrets(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_issues(root, [_make_issue("DQC-1", "refetch")])
            run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", "SECRET"))
            with mock.patch.dict("os.environ", MULTICA_TOKEN="SECRET", DQC_WEBHOOK_URL="SECRET",
                                 QUANT_DATA_ROOT="wrong"), mock.patch(
                    "dqc.dispatcher.append_issue_update", side_effect=OSError("SECRET")):
                first = dispatch_issues(root, root, runner=run)
            self.assertEqual(first.dispatch_errors, 1)
            self.assertNotIn("SECRET", str(first))
            env = run.call_args.kwargs["env"]
            self.assertNotIn("SECRET", env.values())
            self.assertEqual(env["QUANT_DATA_ROOT"], str(root.resolve()))
            second = dispatch_issues(root, root, runner=run)
            self.assertEqual(second.dispatch_errors, 1)
            self.assertIn("reconcile .repair-", str(second.warnings))
            run.assert_called_once()

    def test_runtime_rejects_task_shells_and_linked_update_paths(self):
        from unittest import mock
        from dqc.contract import check_runtime
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_issues(root, [])
            with mock.patch.dict("os.environ", MULTICA_TASK_ID="task"):
                with self.assertRaises(ValueError):
                    check_runtime(root, root)
            updates_path(root).symlink_to(root / "outside")
            with self.assertRaises(ValueError):
                check_runtime(root, root)

    def test_pending_exemption_is_not_appended_twice(self):
        from dqc.contract import exemptions_pending_path
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_issues(root, [_make_issue("DQC-1", "exempt")])
            pending = exemptions_pending_path(root)
            write_private(pending, '{"issue_id":"DQC-1"}\n')
            result = dispatch_issues(root, root)
            self.assertEqual(result.exempted, 1)
            self.assertEqual(len(pending.read_text().splitlines()), 1)

    def test_refetch_primary_success_and_same_day_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plat = root / "platform"
            secure_dir(plat)
            _write_issues(root, [_make_issue("DQC-R1", "refetch")])

            calls: list[list[str]] = []

            def fake_runner(cmd, **kwargs):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            now = _dt.datetime.fromisoformat("2026-11-30T16:15:00+08:00")
            s1 = dispatch_issues(root, plat, now=now, runner=fake_runner)
            self.assertEqual(s1.auto_resolved, 1)
            self.assertEqual(len(calls), 1)
            self.assertIn("straightflush", calls[0])
            self.assertIn("--force", calls[0])

            # Second run same day: must not re-run fetch_daily
            s2 = dispatch_issues(root, plat, now=now, runner=fake_runner)
            self.assertEqual(s2.open_count, 0)
            self.assertEqual(len(calls), 1)

    def test_refetch_fallback_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plat = root / "platform"
            secure_dir(plat)
            _write_issues(root, [_make_issue("DQC-R2", "refetch")])

            sources_called: list[str] = []

            def fake_runner(cmd, **kwargs):
                src = cmd[cmd.index("--source") + 1]
                sources_called.append(src)
                rc = 1 if src == "straightflush" else 0
                return subprocess.CompletedProcess(cmd, rc, "", "primary err" if rc else "")

            now = _dt.datetime.fromisoformat("2026-11-30T16:15:00+08:00")
            s = dispatch_issues(root, plat, now=now, runner=fake_runner)
            self.assertEqual(sources_called, ["straightflush", "qdc"])
            self.assertEqual(s.auto_resolved, 1)
            eff, _ = load_effective_issues(root)
            self.assertEqual(eff[0].resolution, "backfill_from_qdc")

    def test_refetch_double_fail_alerts_and_skips_repeat_same_day(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plat = root / "platform"
            secure_dir(plat)
            _write_issues(root, [_make_issue("DQC-R3", "refetch")])

            calls = 0
            alerts: list[tuple[str, str, str]] = []

            def fake_runner(cmd, **kwargs):
                nonlocal calls
                calls += 1
                return subprocess.CompletedProcess(cmd, 1, "", "boom")

            def fake_notify(url, title, text):
                alerts.append((url, title, text))
                return True, "ok"

            now = _dt.datetime.fromisoformat("2026-11-30T16:15:00+08:00")
            s1 = dispatch_issues(
                root,
                plat,
                webhook_url="https://hook.invalid/test",
                now=now,
                runner=fake_runner,
                notifier=fake_notify,
            )
            self.assertEqual(s1.refetch_failed, 1)
            self.assertEqual(calls, 2)
            self.assertEqual(len(alerts), 1)
            self.assertIn("DQC CRITICAL", alerts[0][1])

            # Repeated cron run on same day stays open and does NOT re-hammer CLI
            s2 = dispatch_issues(
                root,
                plat,
                webhook_url="https://hook.invalid/test",
                now=now,
                runner=fake_runner,
                notifier=fake_notify,
            )
            self.assertEqual(s2.skipped_same_day, 1)
            self.assertEqual(calls, 2)

    def test_monitor_3day_escalation_and_timestamped_reports(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plat = root / "platform"
            secure_dir(plat)
            _write_issues(
                root,
                [
                    _make_issue(
                        "DQC-M1",
                        "monitor",
                        trade_date="2026-11-26",
                        created_at="2026-11-26T16:10:00+08:00",
                        rule_id="cross_check",
                    ),
                    _make_issue(
                        "DQC-M2",
                        "monitor",
                        trade_date="2026-11-27",
                        created_at="2026-11-27T16:10:00+08:00",
                        rule_id="cross_check",
                    ),
                    _make_issue(
                        "DQC-M3",
                        "monitor",
                        trade_date="2026-11-30",
                        created_at="2026-11-30T16:10:00+08:00",
                        rule_id="cross_check",
                    ),
                ],
            )
            now = _dt.datetime.fromisoformat("2026-11-30T16:05:00+08:00")
            s = dispatch_issues(root, plat, now=now)
            # First two days monitor, 3rd day escalates to investigate + report
            self.assertEqual(s.monitored, 2)
            self.assertEqual(s.monitor_escalated, 1)
            # DQC-M1 is > 3 days old (2026-11-26 -> 2026-11-30)
            self.assertEqual(s.overdue_issue_ids, ["DQC-M1"])
            reports = list((root / "dqc" / "reports").glob("DQC-M3_*.md"))
            self.assertEqual(len(reports), 1)
            content = reports[0].read_text(encoding="utf-8")
            self.assertIn("真错需升级", content)

    def test_dry_run_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plat = root / "platform"
            secure_dir(plat)
            _write_issues(
                root,
                [
                    _make_issue("DQC-D1", "refetch"),
                    _make_issue("DQC-D2", "investigate"),
                    _make_issue("DQC-D3", "exempt"),
                ],
            )
            now = _dt.datetime.fromisoformat("2026-11-30T16:15:00+08:00")
            s = dispatch_issues(root, plat, dry_run=True, now=now)
            self.assertTrue(s.dry_run)
            self.assertEqual(s.auto_resolved, 1)
            self.assertEqual(s.investigated, 1)
            self.assertEqual(s.exempted, 1)
            self.assertFalse(updates_path(root).exists())
            self.assertFalse((root / "dqc" / "reports").exists())

    def test_investigate_sanitizes_issue_id_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            issue = DQCIssue.from_dict(_make_issue("../../evil/id", "investigate"))
            now = _dt.datetime.fromisoformat("2026-11-30T16:15:00+08:00")
            res = run_investigation(issue, root, now=now)
            reports_dir = (root / "dqc" / "reports").resolve()
            self.assertEqual(res.report_path.resolve().parent, reports_dir)
            self.assertTrue(res.report_path.is_file())
            self.assertNotIn("/", res.report_path.name)
            self.assertNotIn("..", res.report_path.name)

    def test_investigate_same_second_no_overwrite_and_scalar_tickers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            issue = DQCIssue.from_dict(
                _make_issue(
                    "DQC-DUP",
                    "investigate",
                    action_params={"sample_tickers": "600519.SH"},
                )
            )
            now = _dt.datetime.fromisoformat("2026-11-30T16:15:00+08:00")
            r1 = run_investigation(issue, root, now=now)
            r2 = run_investigation(issue, root, now=now)
            self.assertNotEqual(r1.report_path, r2.report_path)
            self.assertTrue(r1.report_path.is_file())
            self.assertTrue(r2.report_path.is_file())
            self.assertIn("600519.SH", r1.report_path.read_text(encoding="utf-8"))
            self.assertNotIn("6, 0, 0", r1.report_path.read_text(encoding="utf-8"))

    def test_send_webhook_malformed_url_and_platform_errors(self) -> None:
        from unittest import mock

        ok, detail = send_webhook("not-a-url", "t", "m")
        self.assertFalse(ok)
        self.assertTrue(detail)

        class _FakeResp:
            def __init__(self, status: int, body: str) -> None:
                self.status = status
                self._body = body.encode("utf-8")

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args) -> None:
                return None

        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeResp(200, json.dumps({"errcode": 310000, "errmsg": "bad sign"})),
        ):
            ok, detail = send_webhook("https://example.invalid/hook", "t", "m")
            self.assertFalse(ok)
            self.assertIn("310000", detail)

        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeResp(200, json.dumps({"code": 19001, "msg": "invalid param"})),
        ):
            ok, detail = send_webhook("https://example.invalid/hook", "t", "m")
            self.assertFalse(ok)
            self.assertIn("19001", detail)

        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeResp(200, json.dumps({"code": 0, "msg": "ok"})),
        ):
            ok, _ = send_webhook("https://example.invalid/hook", "t", "m")
            self.assertTrue(ok)

    def test_per_issue_error_isolation(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plat = root / "platform"
            secure_dir(plat)
            _write_issues(
                root,
                [
                    _make_issue("DQC-BAD", "refetch"),
                    _make_issue("DQC-OK", "investigate"),
                ],
            )

            now = _dt.datetime.fromisoformat("2026-11-30T16:15:00+08:00")
            with mock.patch("dqc.dispatcher.execute_refetch", side_effect=RuntimeError("disk full")):
                s = dispatch_issues(root, plat, now=now)
            self.assertEqual(s.investigated, 1)
            self.assertEqual(s.dispatch_errors, 1)
            self.assertTrue(any("DQC-BAD: dispatch failed (RuntimeError)" in w for w in s.warnings))

            from dqc.dispatcher import main as dispatch_main

            with mock.patch("dqc.dispatcher.execute_refetch", side_effect=RuntimeError("disk full")):
                rc = dispatch_main(["--data-root", str(root), "--platform-root", str(plat)])
            self.assertEqual(rc, 1)

    def test_investigate_and_monitor_not_redispatched_next_day(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plat = root / "platform"
            secure_dir(plat)
            _write_issues(
                root,
                [
                    _make_issue("DQC-INV1", "investigate"),
                    _make_issue("DQC-MON1", "monitor", trade_date="2026-11-30"),
                ],
            )
            day1 = _dt.datetime.fromisoformat("2026-11-30T16:15:00+08:00")
            day2 = _dt.datetime.fromisoformat("2026-12-01T16:15:00+08:00")

            s1 = dispatch_issues(root, plat, now=day1)
            self.assertEqual(s1.investigated, 1)
            self.assertEqual(s1.monitored, 1)

            s2 = dispatch_issues(root, plat, now=day2)
            self.assertEqual(s2.investigated, 0)
            self.assertEqual(s2.monitored, 0)
            self.assertEqual(s2.monitor_escalated, 0)
            reports = list((root / "dqc" / "reports").glob("DQC-INV1_*.md"))
            self.assertEqual(len(reports), 1)

    def test_refetch_cli_guards_non_open_and_records_concrete_action(self) -> None:
        from unittest import mock
        from dqc.refetch import RefetchResult, main as refetch_main

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plat = root / "platform"
            secure_dir(plat)
            _write_issues(
                root,
                [
                    _make_issue("DQC-CLOSED", "refetch", status="auto_resolved"),
                    _make_issue("DQC-INV-MANUAL", "investigate", status="open"),
                ],
            )
            rc_closed = refetch_main(
                ["--issue-id", "DQC-CLOSED", "--data-root", str(root), "--platform-root", str(plat)]
            )
            self.assertEqual(rc_closed, 2)

            fake_res = RefetchResult(
                issue_id="DQC-INV-MANUAL",
                final_status="auto_resolved",
                resolution="backfill_from_qdc",
                primary_source="straightflush",
                primary_exit_code=1,
                fallback_source="qdc",
                fallback_exit_code=0,
                fallback_used=True,
            )
            with mock.patch("dqc.refetch.execute_refetch", return_value=fake_res):
                rc_ok = refetch_main(
                    [
                        "--issue-id",
                        "DQC-INV-MANUAL",
                        "--data-root",
                        str(root),
                        "--platform-root",
                        str(plat),
                    ]
                )
            self.assertEqual(rc_ok, 0)
            lines = updates_path(root).read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["dispatched_action"], "backfill")


if __name__ == "__main__":
    unittest.main()
