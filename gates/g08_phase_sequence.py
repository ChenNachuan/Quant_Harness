#!/usr/bin/env python3
"""G8 — a phase does not open until the previous one is evidenced.

Phase progression used to live in prompt prose ("do P1 before P2"), which
nothing could check. This gate holds a table of the strong evidence each phase
requires; if a phase appears in the trace without it, the run may not advance
into a later phase.

Evidence is cut to the phase it belongs to. Judging the ladder against every
action emitted anywhere in the run let one phase borrow another's work: a
`test_run` from P3 satisfied P4, and P7's own `phase_completed` satisfied the
requirement that P7 carry evidence -- which is a phase being completed by
completing it. Each rung now counts only the events whose `phase` field is that
rung, and `phase_completed` is not evidence of anything.

Refuses: a phase inside the run's ladder carries none of its own required
events.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gates._lib import Case, GateResult, TRACK_LEAD, run_cli, track_of  # noqa: E402

GATE_ID = "G8"
GATE_NAME = "phase_evidence_sequence"
GATE_OWNERS = ("dev-orchestrator", "data-orchestrator", "research-lead",
               "dev", "dev-debug", "test")
GATE_STOPS = "entering a phase the previous one never earned"
BOUNCE_TARGET = "dev-orchestrator"

# Ordered ladder. Each entry: phase -> the events that must exist by the time
# a later phase appears. M-1 is exempt: it is where failures land, and it can
# happen at any time.
PHASE_ORDER = ("P0", "P1", "P2", "P3", "P4", "P5", "P6", "P7")

#: The rungs each team must walk. `dev` is the full ladder and unchanged; a
#: data run is P0 (task started, context read) then P7 (writeback) — P1..P6
#: are dev-only work it never owns. Research passes through P4, where the
#: independent reviewer's verdict is the evidence that matters.
TRACK_LADDERS = {
    "dev": PHASE_ORDER,
    "data": ("P0", "P7"),
    "research": ("P0", "P4", "P7"),
}

PHASE_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    "P0": ("task_started", "context_read"),
    "P1": ("plan_drafted",),
    "P2": ("code_changed", "code_compiled"),
    "P3": ("test_run",),
    "P4": ("review_verdict", "test_run"),
    "P5": ("iteration_completed",),
    "P6": ("pr_created", "handoff_enqueued"),
    "P7": ("writeback", "hard_gates_run", "escalate_request"),
}

EXEMPT = {"M-1", "K1"}


def check(events: list[dict], workspace=None, issue_key=None) -> GateResult:
    present = {e.get("phase") for e in events if e.get("phase") in PHASE_ORDER}
    if not present:
        return GateResult(gate=GATE_ID, passed=True,
                          evidence="no ordered phase in the trace")

    # The ladder runs from the lowest phase this run actually entered to the
    # highest. A follow-up turn that only tests starts at P3 and is not asked
    # to evidence P0-P2 — but a run that starts at P0 and reaches P3 has been
    # through P1 and P2 and must show it.
    low = min(PHASE_ORDER.index(p) for p in present)
    frontier = max(PHASE_ORDER.index(p) for p in present)

    track = track_of(events)
    ladder = TRACK_LADDERS[track]

    # Each rung is judged on its own events. Borrowing P3's test_run to cover
    # P4 is how a skipped phase looked evidenced.
    actions_in: dict[str, set[str]] = {}
    for e in events:
        ph = e.get("phase")
        if ph in PHASE_ORDER:
            actions_in.setdefault(ph, set()).add(e.get("action"))

    problems: list[str] = []

    for idx in range(low, frontier + 1):
        phase = PHASE_ORDER[idx]
        # A rung this team's ladder does not contain and the trace never
        # entered is a legal skip for it (data: P0 -> P7). A rung the trace
        # *did* enter is always judged — an off-ladder phase with no evidence
        # is still a skipped phase.
        if phase not in ladder and phase not in present:
            continue
        required = PHASE_REQUIREMENTS[phase]
        if not any(a in actions_in.get(phase, set()) for a in required):
            problems.append(
                f"phase {phase} is inside the run's ladder "
                f"({PHASE_ORDER[low]}..{PHASE_ORDER[frontier]}) but carries none "
                f"of {list(required)} of its own — that is a skipped phase"
            )

    if problems:
        return GateResult(
            gate=GATE_ID, passed=False,
            evidence="; ".join(problems),
            hint="emit the phase's strong evidence before moving on; "
                 "PHASE_REQUIREMENTS is the table, not the prompt",
            detail={"low": PHASE_ORDER[low], "frontier": PHASE_ORDER[frontier],
                    "track": track, "bounce_to": TRACK_LEAD[track],
                    "problems": problems},
        )
    return GateResult(gate=GATE_ID, passed=True,
                      evidence=f"{track} track: ladder {PHASE_ORDER[low]}.."
                               f"{PHASE_ORDER[frontier]} carries its evidence",
                      detail={"track": track})


def self_test() -> list[Case]:
    def e(action: str, phase: str, **data) -> dict:
        return {"action": action, "actor": "dev", "phase": phase, "data": data}

    def d(action: str, phase: str, actor: str, **data) -> dict:
        return {"action": action, "actor": actor, "phase": phase, "data": data}

    data_run = [
        d("task_started", "P0", "data-backfill", issue_key="D1",
          agent="data-backfill", role="ops"),
        d("context_read", "P0", "data-backfill", issue_key="D1"),
        d("writeback", "P7", "data-backfill", field="note", value="x",
          target="D1", issue_id="D1"),
    ]
    research_run = [
        d("task_started", "P0", "research-lead", issue_key="R1",
          agent="research-lead", role="leader"),
        d("review_verdict", "P4", "research-reviewer", verdict="pass",
          notes="n", issue_id="R1"),
        d("writeback", "P7", "research-lead", field="note", value="x",
          target="R1", issue_id="R1"),
    ]

    full = [
        e("task_started", "P0", issue_key="Q1", agent="dev", role="dev"),
        e("plan_drafted", "P1", path="p.md", sections=3, ac_count=2),
        e("code_changed", "P2", files=["a.py"], diff_stat={"additions": 1, "deletions": 0}),
        e("test_run", "P3", cmd="pytest", exit_code=0, log_path="t.log",
          test_count=2, failed_count=0),
    ]
    return [
        Case("ladder-through-P3", full, True),
        Case("skipped-P1-plan", [
            e("task_started", "P0", issue_key="Q1", agent="dev", role="dev"),
            e("code_changed", "P2", files=["a.py"], diff_stat={"additions": 1, "deletions": 0}),
            e("test_run", "P3", cmd="pytest", exit_code=0, log_path="t.log",
              test_count=1, failed_count=0),
        ], False),
        Case("only-P0", [full[0]], True),
        # A follow-up turn that only tests starts its ladder at P3 and is not
        # asked to re-evidence P0-P2 it never owned.
        Case("followup-turn-starts-at-P3", [
            e("test_run", "P3", cmd="pytest", exit_code=0, log_path="t.log",
              test_count=4, failed_count=0),
        ], True),
        # The sharper form: a plan existed but produced nothing, while the run
        # pushed on into code.
        Case("P1-entered-but-empty", [
            e("task_started", "P0", issue_key="Q1", agent="dev", role="dev"),
            {"action": "phase_completed", "actor": "dev", "phase": "P1",
             "data": {"phase": "P1", "duration_sec": 3}},
            e("code_changed", "P2", files=["a.py"], diff_stat={"additions": 1, "deletions": 0}),
        ], False),
        Case("data-track-skips-dev-rungs", data_run, True),
        Case("data-track-enters-empty-P3", data_run + [
            {"action": "phase_completed", "actor": "data-backfill",
             "phase": "P3", "data": {"phase": "P3"}},
        ], False),
        Case("research-track-with-verdict", research_run, True),
        Case("research-track-P4-empty", research_run[:1] + [
            {"action": "phase_completed", "actor": "research-lead",
             "phase": "P4", "data": {"phase": "P4"}},
        ] + research_run[2:], False),
    ]


if __name__ == "__main__":
    sys.exit(run_cli(sys.modules[__name__]))
