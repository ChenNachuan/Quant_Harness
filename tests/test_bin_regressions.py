"""CLI regression tests using real context, trace, and gate implementations."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "bin")]
import ctx
import orch_reconcile as orch
from gates import g20_dispatch_mention as g20
from tools import trace_writer

ISSUE = "QUANT-901"
DEV = "11111111-1111-1111-1111-111111111111"


class CliCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.ws = self.base / "workspace"
        self.ws.mkdir()
        self.task = self.ws / ".multica/task"
        self.trace = self.task / "execution_traces" / (ISSUE + ".jsonl")
        self.bin = ROOT / "bin"
        self.mc = self.base / "multica"
        self.mc.write_text("""#!/bin/sh
case "$1 $2" in
  "issue comment") cat >/dev/null; echo "$RESPONSE" ;;
  "issue get") echo '{"id":"QUANT-901","identifier":"QUANT-901","title":"Task"}' ;;
  *) echo "$@" >> "$HOME/metadata" ;;
esac
""")
        self.mc.chmod(0o755)
        self.env = dict(PATH=f"{self.base}:{os.environ['PATH']}", HOME=str(self.base),
                        MULTICA_BIN=str(self.mc), QUANT_WORKSPACE=str(self.ws),
                        QUANT_CONTEXT_DIR=str(self.base / "ctx"))

    def cli(self, name, *args, rc=0):
        result = subprocess.run(["bash", str(self.bin / name), *args], cwd=self.ws,
                                env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
        return result


class Posting(CliCase):
    def setUp(self):
        super().setUp()
        roster = self.base / "ctx/roster.json"
        roster.parent.mkdir()
        roster.write_text(json.dumps(dict(fetched_at=1, squads=[], agents=[
            dict(name="Dev", id=DEV, archived=False)])))
        self.body = self.base / "body.md"
        self.body.write_text(f"Go ahead, [@Dev](mention://agent/{DEV}) "
                             "https://github.com/org/repo/pull/1 "
                             "https://github.com/org/repo/pull/2\n")
        self.env["MULTICA_TASK_ID"] = "task-901"
        self.env["RESPONSE"] = json.dumps(dict(id="c1", trigger_outcomes=[
            dict(target_id=DEV, reason_code="ok")]))

    def post(self, agent="Dev-Orchestrator", rc=0):
        return self.cli("post-comment", ISSUE, "--content-file", str(self.body),
                        "--agent", agent, "--delegate", "Dev", rc=rc)

    def test_real_delivery_passes_g20(self):
        self.post()
        events = trace_writer.read_trace(self.trace)
        self.assertEqual([e["action"] for e in events],
                         ["handoff_enqueued", "writeback", "writeback", "writeback"])
        self.assertEqual(events[0]["data"]["comment"], "c1")
        self.assertEqual(events[1]["data"]["value"], "c1")
        self.assertEqual(events[0]["data"]["pr_url"], events[2]["data"]["value"])
        self.assertTrue(all(e["actor"] == "dev-orchestrator" for e in events))
        self.assertTrue(g20.check(events).passed)

    def test_proxy_dispatch_in_task_does_not_grant_authority(self):
        for agent in ("mika", "Data-QA", "Research-Lead"):
            with self.subTest(agent=agent):
                self.post(agent)
                events = trace_writer.read_trace(self.trace)
                self.assertEqual(len(events), 4)
                for event in events:
                    self.assertEqual(event["actor"], "human")
                    self.assertEqual(event["data"]["posted_by"], agent)
                    for action in (*trace_writer.HUMAN_ONLY_ACTIONS, "status_done"):
                        self.assertTrue(trace_writer.requires_authorization(dict(event, action=action)))
                self.assertTrue(g20.check(events).passed)
                self.trace.unlink()
                self.cli("ctx", "state", ISSUE, "--agent", "Dev", "--state", "done")

    def test_missing_id_still_satisfies_stop_hook(self):
        self.env["RESPONSE"] = "{}"
        result = self.post(rc=3)
        self.assertIn("missing comment acknowledgement", result.stderr)
        self.cli("ctx", "has-log", ISSUE, "--task", "task-901")
        self.assertFalse(self.trace.exists())

    def test_dropped_dispatch_never_records_delivery(self):
        self.env["RESPONSE"] = '{"id":"c1","trigger_outcomes":[]}'
        self.assertIn("dispatch=unconfirmed", self.post(rc=3).stdout)
        self.assertFalse(self.trace.exists())

    def test_trace_failure_after_post_is_partial_success(self):
        (self.ws / ".multica").symlink_to(self.base)
        result = self.post(rc=3)
        self.assertIn("dispatch=confirmed", result.stdout)
        self.assertIn("handoff trace failed", result.stderr)
        self.assertIn("comment writeback failed", result.stderr)
        self.cli("ctx", "has-log", ISSUE)

    def test_ctx_failure_after_post_is_partial_success(self):
        self.mc.write_text('#!/bin/sh\nif [ "$2" = comment ]; then echo "$RESPONSE"; fi\n')
        self.assertIn("ctx log failed", self.post(rc=3).stderr)
        self.assertTrue(g20.check(trace_writer.read_trace(self.trace)).passed)

    def test_reconcile_distinguishes_posted_from_dispatched(self):
        with mock.patch.object(orch, "_post_comment_path", return_value="pc"), \
                mock.patch.object(orch.subprocess, "run") as run, \
                mock.patch("sys.stderr") as stderr:
            run.return_value = subprocess.CompletedProcess([], 3, "posted comment c1\n")
            self.assertTrue(orch.add_comment(ISSUE, "update"))
            run.return_value.stdout = "dispatch=confirmed\n"
            self.assertTrue(orch.add_comment(ISSUE, "dispatch", require_dispatch=True))
            self.assertIn("warning", str(stderr.write.call_args_list))
            run.return_value.stdout = "dispatch=unconfirmed\n"
            self.assertTrue(orch.add_comment(ISSUE, "update"))
            self.assertFalse(orch.add_comment(ISSUE, "dispatch", require_dispatch=True))
            run.return_value.returncode = 2
            self.assertFalse(orch.add_comment(ISSUE, "update"))

    def test_ctx_pipe_close_is_success(self):
        with mock.patch.object(ctx, "build_parser") as parser:
            parser.return_value.parse_args.return_value.func.side_effect = BrokenPipeError()
            self.assertEqual(ctx.main([]), 0)


class Metadata(CliCase):
    commands = (
        ("gate-bypass", "set", ISSUE, "--gate", "G3", "--evidence", "HUM-8"),
        ("prod-approve", "grant", ISSUE, "--operation", "backfill", "--ticket", "T-1"),
    )
    common = ("--by", "operator", "--reason", "maintenance", "--expires-at", "2099-12-31")

    def setUp(self):
        super().setUp()
        install = self.base / "install"
        self.bin = install / "bin"
        self.bin.mkdir(parents=True)
        install.chmod(0o700)
        self.bin.chmod(0o700)
        for file in ("gate-bypass", "prod-approve", "multica_path.py"):
            shutil.copy(ROOT / "bin" / file, self.bin)
        for name in ("tools", "gates"):
            (install / name).symlink_to(ROOT / name)
        self.config = install / "quant-context.env"

    def test_offline_modes_ignore_unsafe_config(self):
        self.config.symlink_to(self.mc)
        for command in self.commands:
            self.cli(command[0], "--help")
            self.cli(*command, *self.common, "--no-metadata")
        self.cli("prod-approve", "ops")
        self.cli("prod-approve", "check", "backfill")
        self.assertFalse((self.base / "metadata").exists())

    def test_config_normalizes_whitespace_quotes_and_comments(self):
        self.env["MULTICA_BIN"] = "invalid"
        for command, quote in zip(self.commands, ("'", '"')):
            self.config.write_text(f"  # MULTICA_BIN=bad\n  MULTICA_BIN = {quote}{self.mc}{quote}  \n")
            self.config.chmod(0o600)
            self.cli(*command, *self.common)
        self.assertEqual(len((self.base / "metadata").read_text().splitlines()), 2)

    def test_invalid_tools_refused_before_decision(self):
        link = self.base / "link"
        link.symlink_to(self.mc)
        inside = self.ws / "multica"
        shutil.copy(self.mc, inside)
        for candidate, mode in ((link, 0o755), (inside, 0o755), ("relative", 0o755),
                                (self.base, 0o755), (self.mc, 0o644), (self.mc, 0o775)):
            with self.subTest(candidate=candidate, mode=mode):
                self.mc.chmod(mode)
                self.config.write_text(f"MULTICA_BIN={candidate}\n")
                for command in self.commands:
                    self.cli(*command, *self.common, rc=2)
        self.mc.chmod(0o755)
        self.config.chmod(0o666)
        self.cli(*self.commands[0], *self.common, rc=2)
        self.config.unlink()
        self.config.symlink_to(self.mc)
        self.cli(*self.commands[1], *self.common, rc=2)
        self.assertFalse((self.base / "metadata").exists())
        self.assertFalse((self.task / "execution_trace.jsonl").exists())


class Review(CliCase):
    def test_dry_run_and_cleanup_on_success_and_failure(self):
        args = ("third-party-review", "--issue", ISSUE, "--commit", "a" * 40)
        dry = self.cli(*args, "--dry-run")
        self.assertIn(f"ocr.{ISSUE}.XXXXXXXX/ocr-report.json", dry.stdout)
        self.assertFalse(self.task.exists())
        ocr = self.base / "ocr"
        ocr.write_text("""#!/bin/sh
while [ "$1" != --output ]; do shift; done
echo "$2" > "$HOME/output-path"
echo '{"comments":[]}' > "$2"
exit "$OCR_EXIT"
""")
        ocr.chmod(0o755)
        for code in (0, 2):
            self.env["OCR_EXIT"] = str(code)
            self.cli(*args, rc=code)
            out = Path((self.base / "output-path").read_text().strip())
            self.assertTrue(out.parent.name.startswith(f"ocr.{ISSUE}."))
            self.assertFalse(out.parent.exists())
        data = trace_writer.read_trace(self.trace)[0]["data"]
        report = Path(data["report_path"])
        self.assertEqual(data["report_sha256"], hashlib.sha256(report.read_bytes()).hexdigest())
