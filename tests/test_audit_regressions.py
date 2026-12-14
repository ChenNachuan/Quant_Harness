"""Cross-boundary regression cases. All external services are stubbed."""
from __future__ import annotations

import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "bin")]
import orch_reconcile as orch
from gates import _lib, contract, finalize, g12_gates_wired, verdict
from tools import trace_writer as writer


def event(action, actor="dev", **data):
    return dict(action=action, actor=actor, data=data)


def writeback(field, value, actor="test"):
    return event("writeback", actor, field=field, value=value)


class TemporaryCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ws = Path(folder.name)
        self.ctx = self.ws / "issue-context"
        self.env = dict(PATH=os.environ["PATH"], HOME=str(self.ws),
                        QUANT_CONTEXT_DIR=str(self.ctx), LC_ALL="C")

    def run_cli(self, *args, **extra):
        return subprocess.run(args, env=dict(self.env, **extra), cwd=self.ws,
                              text=True, capture_output=True, timeout=30)


class GateChecks(TemporaryCase):
    def test_controls_veto_both_runners(self):
        events = _lib.build([
            event("task_started", issue_key="Q-1"), event("context_read"),
            event("prod_op_executed", operation="backfill"),
            writeback("status", "done", "dev"),
        ])
        results = finalize.run_all(events, use_gh=False)
        self.assertTrue({"G18", "G24"} <= {r["name"] for r in results if not r["passed"]})
        result = verdict.compute(events, workspace=self.ws)
        self.assertEqual(result["verdict"], "reject")
        for gate in ("G18", "G24"):
            self.assertTrue(any(r.startswith(gate + " failed") for r in result["reasons"]))

    def test_contradictory_intent_retains_routing_and_monopoly_failure(self):
        events = [writeback("contract_terminal_intent", "cancelled", "dev-orchestrator"),
                  event("code_changed"), event("pr_merged", "dev", merge_commit_sha="abcd")]
        failed = [r for r in finalize.run_all(events, use_gh=False) if not r["passed"]]
        self.assertIn("G24", {r["name"] for r in failed})
        first = finalize.first_failure(failed)
        self.assertEqual((first["name"], first["bounce_to"]), ("H7", "dev-orchestrator"))

    def test_live_branch_and_merge_cannot_be_overruled_by_trace(self):
        url = "https://github.com/o/r/pull/1"
        events = [event("pr_created", url=url, target_branch="develop", source_branch="feat", sha="head"),
                  event("pr_merged", "finalize", url=url, merge_commit_sha="abc"),
                  event("branch_deleted", "finalize", url=url, branch="feat")]
        merged = dict(headRefName="feat", headRefOid="head", baseRefName="develop", state="MERGED",
                      isDraft=False, mergeCommit=dict(oid="abc"),
                      headRepositoryOwner=dict(login="fork"), headRepository=dict(name="other"))
        for live, branch, expected in (
                (None, False, False), (dict(merged, state="OPEN"), False, False),
                (dict(merged, mergeCommit=dict(oid="wrong")), False, False),
                (dict(merged, headRefOid="stale"), False, False),
                (dict(merged, headRepository=None), False, False),
                (merged, None, False), (merged, True, False), (merged, False, True)):
            with mock.patch.object(finalize, "_gh_pr", return_value=live), \
                    mock.patch.object(finalize, "_branch_exists", return_value=branch) as lookup:
                self.assertEqual(finalize.check_pr_status(events)["passed"], expected)
                if expected:
                    lookup.assert_called_once_with("fork", "other", "feat")

    def test_exact_current_checklist_and_actor(self):
        check = writeback("ac_checklist", [{"id": "A"}, {"id": "B"}], "plan")
        edit = event("code_changed")
        base = [event("plan_drafted"), check, edit]
        one = dict(ac_id="A", verdict="pass", evidence_ref="logs/test", reason="passed")
        two = dict(one, ac_id="B")
        full = writeback("ac_judgements", [one, two])
        self.assertTrue(finalize.layer2_verdict(base + [full])["passed"])
        for items in ([one], [one, one], [one, dict(two, ac_id="C")],
                      [one, dict(two, evidence_ref="TBD")], [one, two, dict(two, ac_id="C")]):
            self.assertFalse(finalize.layer2_verdict(
                base + [writeback("ac_judgements", items)])["passed"])
        for case in (base + [full, edit], base + [full, check], [edit, dict(check, actor="dev"), full],
                     base + [dict(full, actor="dev")], [event("plan_finalized"), edit, full]):
            self.assertFalse(finalize.layer2_verdict(case)["passed"])

    def test_only_current_revision_and_latest_results_count(self):
        edit = event("code_changed")
        passing = event("test_run", "test", exit_code=0, failed_count=0, test_count=2)
        reviews = [event("review_verdict", r, reviewer=r, verdict="approved")
                   for r in ("review", "ocr")]
        current = [edit, passing] + reviews
        self.assertTrue(finalize.check_review_verdict(current)["passed"])
        for case in (current + [edit, passing], current + [edit] + reviews,
                     current + [event("test_run", "test", exit_code=1, failed_count=1, test_count=2)],
                     [edit, passing, dict(reviews[0], actor="dev"), reviews[1]]):
            self.assertFalse(finalize.check_review_verdict(case)["passed"])

    def test_contract_reads_default_workspace_and_enforces_metadata_source(self):
        def run():
            return self.run_cli(sys.executable, "-IB", ROOT / "gates/contract.py",
                                "--agent", "dev-debug", "--phase", "pre", "--no-escalate")
        self.assertNotEqual(run().returncode, 0)
        writer.emit_event(self.ws, "P3", "test", "test_run",
                          dict(issue_key="Q-1", cmd="test", exit_code=1,
                               log_path="log", test_count=1, failed_count=1))
        result = run()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        rows = [writeback("pr_url", "url", "dev"), writeback("pr_url", "url", "test")]
        spec = {"kind": "metadata", "from": "dev", "key": "pr_url"}
        self.assertFalse(contract.satisfied(spec, rows, contract._metadata_map(rows),
                                            None, self.ws)[0])

    def test_g6_split_preserves_partial_judgements(self):
        from gates import g06_ac_completeness as g6
        rows = _lib.build([
            event("plan_drafted", "plan", ac_count=2),
            writeback("ac_checklist", ["A", "B"], "plan"),
            event("code_changed"),
            writeback("ac_judgements", [dict(ac_id="A", evidence_ref="test.log",
                                             verdict="pass", reason="observed")]),
        ])
        self.assertFalse(g6.check(rows).passed)
        rows.append(event("blocked_set", reason_code="ac_partial_needs_split"))
        result = g6.check(rows)
        self.assertTrue(result.passed)
        self.assertTrue(result.detail["declared_partial"])

    def test_g24_reports_close_before_later_merge(self):
        from gates import g24_finalize_monopoly as g24
        result = g24.check([writeback("status_done", "done", "finalize"),
                            event("pr_merged", "finalize")])
        self.assertFalse(result.passed)
        self.assertEqual(result.detail["dones"], 1)

    def test_other_command_shape_with_gate_glob(self):
        line = 'for file in gates/g*.py; do python3 "$file" --workspace .; done # G1'
        self.assertTrue(g12_gates_wired._invoked(line, "G1", "gates.g01_task_type"))

    def test_glob_requires_real_filename(self):
        command = 'for p in gates/g*.py; do python3 "$p" --workspace . || exit 1; done # G1'
        self.assertTrue(g12_gates_wired._invoked(command, "G1", "gates.g01_task_type"))
        self.assertFalse(g12_gates_wired._invoked(
            command.replace("$p", "$p.py"), "G1", "gates.g01_task_type"))


class TraceAndHookChecks(TemporaryCase):
    def test_concurrent_workspace_sequence_and_ambiguous_issue(self):
        def add(i):
            return self.run_cli(sys.executable, "-IB", ROOT / "tools/trace_writer.py", "emit",
                                "--workspace", self.ws, "--phase", "P0", "--actor", "dev",
                                "--action", "context_read", "--data",
                                json.dumps({"issue_key": "Q-" + str(i % 2 + 1)}))
        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            for result in pool.map(add, range(12)):
                self.assertEqual(result.returncode, 0, result.stderr)
        paths = [writer.trace_path(self.ws, key) for key in ("Q-1", "Q-2")]
        self.assertEqual(sorted(e["seq"] for p in paths for e in writer.read_trace(p)),
                         list(range(1, 13)))
        with self.assertRaises(ValueError):
            _lib.read_events_for_cli(self.ws)
        with self.assertRaises(ValueError):
            _lib.read_events_for_cli(self.ws, trace=paths[0], issue="Q-2")
        self.assertEqual(len(_lib.read_events_for_cli(self.ws, issue="Q-1")[0]), 6)

    def test_managed_authority_requires_external_proof_on_write_and_read(self):
        data = dict(operation="backfill", by="ops", ticket="T-1",
                    reason="correct data", expires_at="2099-01-01")
        with mock.patch.object(writer, "managed_runtime", return_value=True), \
                mock.patch.object(writer, "authorize_decision", side_effect=writer.TraceError("deny")) as auth:
            with self.assertRaises(writer.TraceError):
                writer.emit_event(self.ws, "P7", "human", "prod_op_approved", data)
            path = writer.trace_path(self.ws)
            path.write_text(json.dumps(event("prod_op_approved", "human", **data)))
            with self.assertRaises(writer.TraceError):
                writer.read_trace(path)
            self.assertEqual([c.args[2] for c in auth.call_args_list], ["issue", "verify"])

    def test_context_index_concurrency_and_unsafe_paths(self):
        def init(i):
            return self.run_cli(sys.executable, "-IB", ROOT / "bin/ctx.py", "init",
                                "Q-" + str(i), "--id", "id-" + str(i), "--agent", "dev")
        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            for result in pool.map(init, range(8)):
                self.assertEqual(result.returncode, 0, result.stderr)
        index = self.ctx / "index.json"
        self.assertEqual(json.loads(index.read_text()),
                         {"id-" + str(i): "Q-" + str(i) for i in range(8)})
        victim = self.ws / "other.json"
        victim.write_text("untouched")
        (self.ctx / "Q-8.json").symlink_to(victim)
        self.assertNotEqual(init(8).returncode, 0)
        for value in ("{", '{"id":"../other"}'):
            index.write_text(value)
            self.assertNotEqual(init(9).returncode, 0)
            self.assertEqual(index.read_text(), value)
        self.assertEqual(victim.read_text(), "untouched")

    def test_gate_authority_stays_shared_across_migrations(self):
        from argparse import Namespace
        shared = writer.trace_path(self.ws)
        shared.parent.mkdir(parents=True)
        entries = [event(action, "human") for action in writer.HUMAN_ONLY_ACTIONS]
        entries.insert(1, event("task_started", issue_key="Q-1"))
        entries.append(event("context_read"))
        original = "".join(json.dumps(dict(e, seq=i)) + "\n" for i, e in enumerate(entries, 1))
        shared.write_text(original)
        with mock.patch.object(writer, "managed_runtime", return_value=True), \
                mock.patch.object(writer, "authorize_decision") as broker:
            for _ in range(2):
                self.assertEqual(writer.cmd_migrate(Namespace(workspace=self.ws)), 0)
                self.assertEqual(shared.read_text(), original)
                scoped = writer.read_trace(writer.trace_path(self.ws, "Q-1"))
                self.assertEqual([e["action"] for e in scoped], ["task_started", "context_read"])
                self.assertFalse(writer.trace_path(self.ws, "_unscoped").exists())
            self.assertEqual(broker.call_count, 2 * len(writer.HUMAN_ONLY_ACTIONS))

    def test_guard_continuations_and_pr_option_operands(self):
        guard = ROOT / "hooks/guard-command.py"
        for cmd, expected in (
                ('gh pr create --base develop \\\n  --title "x"', 0),
                ('gh pr create --base deve\\\nlop --title "-Breaking: fix"', 0),
                ('gh pr create --title "--base=main" -B develop', 0),
                ('gh pr create --title "-Bdevelop"', 3),
                ('gh pr create --base develop \\\n  -Bmain', 3),
                ("sudo -u bash bash -c 'multica issue get K'", 3),
                ("python3 tools/trace_writer.py emit --actor human", 3),
                ("python3 tools/trace_writer.py emit --action=gate_bypass_set", 3)):
            result = self.run_cli(sys.executable, "-IB", guard, "--check", cmd)
            self.assertEqual(result.returncode, expected, (cmd, result.stderr))

    def test_stop_distinguishes_checker_failure_from_missing_log(self):
        hook = self.ws / "hooks/require-context.sh"
        hook.parent.mkdir()
        shutil.copyfile(ROOT / "hooks/require-context.sh", hook)
        marker = self.ws / ".multica/daemon_task_context.json"
        marker.parent.mkdir()
        marker.write_text(json.dumps(dict(managed_by="multica-daemon-task", issue_id="Q-1")))
        checker = self.ws / "bin/ctx"
        checker.parent.mkdir()
        for status in (None, "disabled", 2, 1, 0):
            if status is not None:
                checker.write_text(f"#!/bin/sh\nexit {status}\n")
                checker.chmod(0o600 if status == "disabled" else 0o700)
            result = self.run_cli("bash", hook, MULTICA_TASK_ID="job")
            self.assertEqual(result.returncode, 0 if status == 0 else 2)
            trace = (self.ctx / ".hook-trace.log").read_text().splitlines()[-1]
            if status in (0, 1):
                self.assertIn("has-log" if status == 0 else "no-ctx-log", trace)
            else:
                self.assertIn("cannot verify context (checker failed)", result.stderr)
                self.assertNotIn("ctx init", result.stderr)
                self.assertIn("ctx-checker-failed", trace)

    def test_hooks_refuse_corrupt_requests_and_missing_managed_context(self):
        guard = ROOT / "hooks/guard-mention.sh"
        for request in ("{}", "{", json.dumps({"tool_input": {"command": "echo '"}})):
            result = subprocess.run(["bash", guard], input=request, capture_output=True,
                                    text=True, env=self.env, cwd=self.ws, timeout=10)
            self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"],
                             "deny")
        for _ in range(3):
            result = self.run_cli("bash", ROOT / "hooks/require-context.sh", MULTICA_TASK_ID="T")
            self.assertEqual(result.returncode, 2, result.stderr)

    def test_repeated_pagination_is_a_failure(self):
        with self.assertRaises(orch.ReconcileError):
            orch.collect_pages(lambda offset: ([{"id": "same"}], True), page_size=1)

    def test_reconcile_no_unconfirmed_dispatch_latch(self):
        with mock.patch.object(orch, "_dispatch_finalize_by_id", return_value=False), \
                mock.patch.object(orch, "set_metadata") as write:
            self.assertEqual(orch.dispatch_finalize("Q-1", "abc", {}, "ready"), "failed")
            write.assert_called_once_with("Q-1", orch.META_FINALIZE_ATTEMPTS, "1")
        with mock.patch.object(orch, "_dispatch_finalize_by_id", return_value=True), \
                mock.patch.object(orch, "set_metadata", side_effect=orch.ReconcileError("offline")):
            with self.assertRaises(orch.ReconcileError):
                orch.dispatch_finalize("Q-1", "abc", {}, "ready")
        with mock.patch.object(orch.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, "invalid")):
            with self.assertRaises(orch.ReconcileError):
                orch.run_json(["multica", "issue", "list", "--output", "json"])


class AssemblyChecks(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.source = self.ws / "source"
        self.runtime = self.ws / "runtime with spaces"
        self.addCleanup(self.unlock)
        for name in ("harness", "bin", "hooks", "schemas", "prompts", "tools", "gates",
                     "rules", "templates", "agents", "scripts", "dqc"):
            shutil.copytree(ROOT / name, self.source / name,
                            ignore=shutil.ignore_patterns("_COMPONENTS", "__pycache__", "*.pyc"))

    def unlock(self):
        for directory, _, _ in os.walk(self.runtime):
            os.chmod(directory, 0o700)

    def setup_runtime(self):
        if self.runtime.exists():
            self.runtime.chmod(0o700)
        return self.run_cli("bash", self.source / "harness/setup.sh",
                            MULTICA_WORKSPACE_DIR=str(self.runtime))

    def test_complete_publication_stale_removal_rollback_and_lock(self):
        extra = self.source / "bin/stale"
        extra.write_text("obsolete")
        first = self.setup_runtime()
        self.assertEqual(first.returncode, 0, first.stderr)
        current = self.runtime / ".quant-current"
        before = current.resolve()
        self.assertTrue((self.runtime / "bin/stale").exists())
        extra.unlink()
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            for result in pool.map(lambda _: self.setup_runtime(), range(2)):
                self.assertEqual(result.returncode, 0, result.stderr)
        after = current.resolve()
        self.assertNotEqual(after, before)
        self.assertFalse((self.runtime / "bin/stale").exists())
        # Exercise the same assembly env lookup as the optional real-install test.
        env = self.env.copy()
        env.pop("QUANT_CONTEXT_DIR")
        result = subprocess.run([sys.executable, "-IB", "-c",
                                 "import sys;sys.path.insert(0,sys.argv[1]);"
                                 "from gates._lib import _ctx_dir;print(_ctx_dir())",
                                 str(self.runtime)], env=env, capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), str(self.runtime / "issue-context"), result.stderr)
        self.assertFalse((self.runtime / "hooks/guard-command.py").stat().st_mode & 0o222)
        (self.source / "hooks/guard-command.py").unlink()
        self.assertNotEqual(self.setup_runtime().returncode, 0)
        self.assertEqual(after, current.resolve())
        self.assertTrue((self.runtime / "hooks/guard-command.py").exists())
        (self.runtime / "bin").unlink()
        (self.runtime / "bin").symlink_to(self.ws)
        self.assertNotEqual(self.setup_runtime().returncode, 0)

    def test_dangling_pointer_legacy_cleanup_and_bounded_releases(self):
        self.runtime.mkdir()
        (self.runtime / "bin").mkdir()
        (self.runtime / "bin/legacy").write_text("old")
        releases = self.runtime / ".quant-releases"
        current = self.runtime / ".quant-current"
        current.symlink_to(releases / "release.missing")
        result = self.setup_runtime()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((current / "bin/mc").is_file())
        self.assertFalse(list(releases.glob("legacy.*")))
        # Even when newest by mtime, inactive releases cannot evict the live one.
        live = current.resolve()
        for i in range(5):
            old = releases / f"release.old{i}"
            old.mkdir()
            os.utime(old, (2000000000 + i,) * 2)
            old.chmod(0o555)
        result = self.setup_runtime()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(current.resolve(), live)
        self.assertTrue(live.is_dir())
        self.assertEqual({p.name for p in releases.glob("release.*")},
                         {live.name, "release.old3", "release.old4"})

    def test_missing_or_unsafe_cli_warns_and_hook_arguments_survive(self):
        settings = self.source / "harness/daemon/settings.json"
        template = json.loads(settings.read_text())
        template["hooks"]["Stop"][0]["hooks"][0]["command"] = (
            'bash @HOOKS_DIR@/require-context.sh --label "test value"')
        settings.write_text(json.dumps(template))
        self.env["PATH"] = "/usr/bin:/bin"
        self.runtime.mkdir()
        unsafe = self.runtime / "untrusted"
        unsafe.write_text("#!/bin/sh\nexit 0\n")
        unsafe.chmod(0o755)
        for cli in ("", str(unsafe), str(self.ws / "missing")):
            self.env["MULTICA_BIN"] = cli
            result = self.setup_runtime()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("WARNING: MULTICA_BIN unavailable", result.stderr)
            self.assertIn("MULTICA_BIN=''", (self.runtime / "quant-context.env").read_text())
            installed = json.loads((self.runtime / "claude-config/settings.json").read_text())
            command = installed["hooks"]["Stop"][0]["hooks"][0]["command"]
            self.assertEqual(shlex.split(command), [
                "bash", str(self.runtime / "hooks/require-context.sh"), "--label", "test value"])

    def test_managed_writes_require_server_identity(self):
        binary = self.ws / "multica"
        binary.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = agent ]; then echo '{\"name\":\"Plan\"}'; exit 0; fi\n"
            "echo \"$@\" >> \"$HOME/calls\"\n")
        binary.chmod(0o755)
        self.env.update(MULTICA_BIN=str(binary), QUANT_AGENT="finalize")
        result = self.setup_runtime()
        self.assertEqual(result.returncode, 0, result.stderr)
        cli = self.runtime / "bin/mc.py"
        denied = self.run_cli(sys.executable, "-IB", cli, "status", "Q-1", "done")
        self.assertEqual(denied.returncode, 2)
        self.assertFalse((self.ws / "calls").exists())
        result = self.run_cli(sys.executable, "-IB", cli, "metadata", "Q-1", "set",
                              "--key", "ac_checklist", "--value", "[]", QUANT_WORKSPACE=str(self.ws))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(writer.read_trace(writer.trace_path(self.ws, "Q-1"))[0]["actor"], "plan")
        with mock.patch.dict(os.environ, dict(self.env, QUANT_WORKSPACE=str(self.ws)), clear=True), \
                mock.patch.object(orch, "__file__", str(self.runtime / "bin/orch_reconcile.py")):
            self.assertTrue(orch._mc_metadata_set("Q-1", "roadmap_stages", "4"))
        self.assertIn("issue metadata set Q-1 --key roadmap_stages --value 4",
                      (self.ws / "calls").read_text())

    def test_component_empty_plugin_preserves_build_command(self):
        repo = self.ws / "repo"
        repo.mkdir()
        for args in (
            ["init"],
            ["symbolic-ref", "HEAD", "refs/heads/fixture"],
            ["-c", "user.name=fixture", "-c", "user.email=test@example.invalid",
             "commit", "--allow-empty", "-m", "fixture"],
        ):
            result = self.run_cli("git", "-C", repo, *args)
            self.assertEqual(result.returncode, 0, result.stderr)
        config = self.source / "harness/daemon/_COMPONENTS"
        config.write_text(f"unit|{repo}|fixture|-|printf ok > built\n")
        result = self.setup_runtime()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.runtime / "harness/unit/built").read_text(), "ok")
        self.assertNotIn("unit", (self.runtime / "plugins.conf").read_text())

        live = self.runtime / "harness/unit"
        cached = live.resolve()
        marker = cached / ".git/quant-built"
        marker.unlink()
        # An incomplete but live checkout must survive a failed refresh.
        result = self.setup_runtime()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((live / "built").exists())
        self.assertIn("clone failed", result.stderr)
        # Once inactive, the same path can be rebuilt at the same SHA.
        live.unlink()
        (cached / "built").unlink()
        result = self.setup_runtime()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(live.resolve(), cached)
        self.assertTrue(marker.is_file())
        self.assertEqual((live / "built").read_text(), "ok")
