#!/usr/bin/env bash
# Stop — the workflow-completeness gate.
#
# A run that worked leaves a trace. Without a gate, "done" is whatever the model
# asserts, and an agent can end a turn having posted nothing, written nothing,
# and left the next agent with no idea what happened. This hook refuses to end
# a Multica issue run unless bin/ctx has a log entry for that run's task id.
#
# Scope: only runs Multica started on an issue. A chat session has no issue_id
# in the task-context marker, so Mika's conversations are untouched.
#
# Managed tasks require a verifiable context. Unmanaged chat stays outside the gate.
set -euo pipefail
trap 'echo "require-context: cannot verify task context" >&2; exit 2' ERR

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Proof of life. A Stop gate that cannot be observed is indistinguishable from
# a Stop gate that never runs: nothing about a successful run shows whether the
# hook fired, so an agent that skips its trace looks exactly like one that
# logged and passed. One append-only line per invocation settles it. A failure
# here must never block the hook's own decision.
trace() {
  local verdict="$1" detail="${2-}"
  local dir="${QUANT_CONTEXT_DIR:-}"
  if [ -z "$dir" ] && [ -x "$HERE/../bin/ctx" ]; then
    dir="$("$HERE/../bin/ctx" dir 2>/dev/null || true)"
  fi
  dir="${dir:-$HOME/multica-issue-context}"
  mkdir -p "$dir" 2>/dev/null || return 0
  printf '%s\tstop\ttask=%s\tverdict=%s\t%s\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${MULTICA_TASK_ID:-?}" "$verdict" "$detail" \
    >> "$dir/.hook-trace.log" 2>/dev/null || return 0
  return 0
}
CTX="$HERE/../bin/ctx"

# Bounded read: a plain `cat` waits for EOF and would hang the Stop hook on an
# open stdin. See the same block in guard-mention.sh.
#
# Drained to /dev/null, not captured. The value is discarded on purpose -- the
# drain is the point -- and capturing it ran a subshell plus a shell-string copy
# of up to 1MB on every single Stop to build a variable nobody reads. This
# still spawns python: it is the only reliable bounded read that survives a
# non-EOF-ing stdin, and the alternatives (`head`, `dd`) have no timeout.
python3 -I -c '
import os, select, time
end = time.time() + 2.5
while time.time() < end:
    r, _, _ = select.select([0], [], [], 0.2)
    if not r:
        continue
    try:
        chunk = os.read(0, 65536)
    except OSError:
        break
    if not chunk:
        break
    if time.time() > end:
        break
' >/dev/null 2>&1 || true

# ── find the issue this run belongs to ──────────────────────────────────────
# Multica plants .multica/daemon_task_context.json in the task workdir and
# again at the workspaces root. The CLI finds it by walking up from cwd; we do
# the same, and take the first marker owned by the daemon.
find_marker() {
  local dir="$PWD" root
  while :; do
    if [ -f "$dir/.multica/daemon_task_context.json" ]; then
      printf '%s\n' "$dir/.multica/daemon_task_context.json"
      return 0
    fi
    [ "$dir" = "/" ] && break
    dir="$(dirname "$dir")"
  done
  root="${MULTICA_WORKSPACES_ROOT:-}"
  if [ -n "$root" ] && [ -f "$root/.multica/daemon_task_context.json" ]; then
    printf '%s\n' "$root/.multica/daemon_task_context.json"
    return 0
  fi
  return 1
}

MARKER="$(find_marker || true)"

ISSUE_ID=""
AGENT_ID=""
if [ -n "$MARKER" ]; then
  eval "$(python3 -I -c '
import json, os, shlex, sys
from pathlib import Path
p = Path(sys.argv[1])
if p.is_symlink() or p.parent.is_symlink():
    raise SystemExit(2)
try:
    d = json.loads(p.read_text(encoding="utf-8"))
except Exception:
    raise SystemExit(0)
if d.get("managed_by") != "multica-daemon-task":
    raise SystemExit(2)
for key, env in (("task_id", "MULTICA_TASK_ID"), ("agent_id", "MULTICA_AGENT_ID")):
    if os.getenv(env) and d.get(key) and os.getenv(env) != d[key]:
        raise SystemExit(2)
if not isinstance(d.get("issue_id"), str) or not d["issue_id"].strip():
    raise SystemExit(2)
print("ISSUE_ID=" + shlex.quote(str(d.get("issue_id") or "")))
print("AGENT_ID=" + shlex.quote(str(d.get("agent_id") or "")))
' "$MARKER" 2>/dev/null || true)"
fi

# Not a Multica issue run (chat, local shell, no marker). Nothing to gate.
if [ -z "$ISSUE_ID" ] && [ -n "${MULTICA_TASK_ID:-}" ]; then
  trace block "invalid-task-marker"
  echo "require-context: managed task has no usable issue marker" >&2
  exit 2
fi
if [ -z "$ISSUE_ID" ]; then
  trace allow "no-issue"
  exit 0
fi

TASK_ID="${MULTICA_TASK_ID:-}"
if [ -z "$TASK_ID" ]; then
  trace block "no-task-id"
  echo "require-context: missing task id" >&2
  exit 2
fi

# Require evidence for this task even after repeated Stop attempts.
checker_rc=0
if [ ! -x "$CTX" ]; then
  checker_rc=126
else
  "$CTX" has-log "$ISSUE_ID" --task "$TASK_ID" >/dev/null 2>&1 || checker_rc=$?
fi
case "$checker_rc" in
  0) trace allow "has-log"; exit 0 ;;
  1) ;;  # Only this result establishes the absence of a log entry.
  *)
    trace block "ctx-checker-failed"
    echo "require-context: cannot verify context (checker failed), bin/ctx exit $checker_rc" >&2
    exit 2 ;;
esac

trace block "no-ctx-log"

AGENT="${MULTICA_AGENT_NAME:-${AGENT_ID:-unknown}}"
cat >&2 <<EOF
This run has not left a trace. Multica started you on issue $ISSUE_ID
(task $TASK_ID) and the issue context has no log entry from this run.

Write one before stopping — it is what the next agent reads:

  # If the context for this issue does not exist yet, ctx log has nowhere
  # to write -- so the remedy has to include the step that creates it. A
  # command the model cannot copy and run is not a remedy.
  bin/ctx init <issue-key> --id <issue-id> --title "<title>" --agent $AGENT
  bin/ctx log <issue-key> --agent $AGENT --action <one of> \\
      created|routed|delegated|started|updated|completed|blocked|escalated \\
      --summary "<what you actually did>"

If you posted a comment through bin/post-comment, that already logged for you
and you can finish by saying so here. Otherwise, log now.
EOF
exit 2
