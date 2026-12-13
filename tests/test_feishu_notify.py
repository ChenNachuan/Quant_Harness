"""Unit tests for tools/feishu_notify.py and trace/mc hook integration."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import feishu_notify  # noqa: E402
import trace_writer  # noqa: E402


class TestFeishuNotify(unittest.TestCase):
    def test_disabled_by_env(self) -> None:
        with mock.patch.dict(os.environ, {"QUANT_FEISHU_NOTIFY": "0", "FEISHU_WEBHOOK_URL": "https://example.invalid/hook"}):
            self.assertEqual(feishu_notify.resolve_webhook_url(), "")

    def test_resolve_from_env_and_file(self) -> None:
        with mock.patch.dict(os.environ, {"QUANT_FEISHU_NOTIFY": "1", "FEISHU_WEBHOOK_URL": "https://open.feishu.cn/hook/abc"}, clear=False):
            self.assertEqual(feishu_notify.resolve_webhook_url(), "https://open.feishu.cn/hook/abc")

        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "hook.txt"
            f.write_text("# comment\nhttps://open.feishu.cn/hook/from-file\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"QUANT_FEISHU_NOTIFY": "1", "FEISHU_WEBHOOK_URL": "", "FEISHU_WEBHOOK_FILE": str(f)}, clear=False):
                self.assertEqual(feishu_notify.resolve_webhook_url(), "https://open.feishu.cn/hook/from-file")

    def test_card_template_colors(self) -> None:
        c_review = feishu_notify.build_card_payload("status:in_review", "QUANT-1", "review", "请审查")
        self.assertEqual(c_review["card"]["header"]["template"], "orange")
        c_esc = feishu_notify.build_card_payload("escalate_request", "QUANT-2", "plan", "缺权限")
        self.assertEqual(c_esc["card"]["header"]["template"], "red")

    def test_trace_writer_triggers_notify_on_escalate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(feishu_notify, "notify_human_attention", return_value=True) as mocked:
                trace_writer.emit_event(
                    td,
                    "P1",
                    "plan",
                    "escalate_request",
                    {"issue_key": "QUANT-99", "reason": "need approval", "reason_code": "need_human", "evidence_path": "logs/check.log"},
                )
                mocked.assert_called_once()
                kwargs = mocked.call_args.kwargs
                self.assertEqual(kwargs["event"], "escalate_request")
                self.assertEqual(kwargs["issue_key"], "QUANT-99")
                self.assertEqual(kwargs["actor"], "plan")


if __name__ == "__main__":
    unittest.main()
