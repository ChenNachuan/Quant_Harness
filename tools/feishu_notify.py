#!/usr/bin/env python3
"""Best-effort Feishu card notification when human review or decision is needed."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_WEBHOOK_FILE = Path(
    "/Users/nachuan/.gemini/config/sidecars/daily-quant-research/feishu_webhook.txt"
)
DEFAULT_APP_URL = "http://123.56.250.249"


def resolve_webhook_url() -> str:
    """Return the configured Feishu HTTPS webhook URL, or empty string if unset."""
    if os.environ.get("QUANT_FEISHU_NOTIFY", "1").strip() == "0":
        return ""
    env_url = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
    if env_url.startswith("https://"):
        return env_url
    file_env = os.environ.get("FEISHU_WEBHOOK_FILE", "").strip()
    candidate = Path(file_env) if file_env else DEFAULT_WEBHOOK_FILE
    try:
        if candidate.is_file():
            for line in candidate.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s.startswith("https://"):
                    return s
    except OSError:
        return ""
    return ""


def build_card_payload(
    event: str,
    issue_key: str = "",
    actor: str = "",
    detail: str = "",
) -> dict:
    """Build a Feishu interactive card payload for a human-attention event."""
    is_urgent = event in ("status:blocked", "blocked_set", "escalate_request")
    template = "red" if is_urgent else "orange"
    tag = issue_key or "workspace"
    app_url = (os.environ.get("MULTICA_APP_URL") or DEFAULT_APP_URL).rstrip("/")
    lines = [
        f"**触发事件**：`{event}`",
        f"**Issue**：`{tag}`",
    ]
    if actor:
        lines.append(f"**触发角色**：`{actor}`")
    if detail:
        lines.append(f"**详情**：{detail[:500]}")
    lines.append(f"**处理入口**：[{app_url}]({app_url})")
    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"Multica 需要人工审查/决策 · {tag}",
                },
                "template": template,
            },
            "elements": [{"tag": "markdown", "content": "\n".join(lines)}],
        },
    }


def notify_human_attention(
    event: str,
    issue_key: str = "",
    actor: str = "",
    detail: str = "",
    timeout: float = 5.0,
) -> bool:
    """Send a Feishu interactive card; never raises on missing config or network errors."""
    url = resolve_webhook_url()
    if not url:
        return False
    payload = build_card_payload(event=event, issue_key=issue_key, actor=actor, detail=detail)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False
