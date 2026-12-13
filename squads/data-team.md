# Data Team

Data fetching, historical backfill, storage validation, cross-source
reconciliation, and DQC root-cause triage. This squad owns **data operations
and data quality**, not code changes — any fix requiring ETL, schema, or DQC
code changes is handed off to `Dev Team` (`Dev-Orchestrator`).

## Roles

- **Data-Orchestrator**: Triage data requests and DQC alerts, run
  `bin/orch-reconcile`, verify `shared.goal` and `shared.acceptance` via
  `bin/ctx`, and route one step at a time to `Data-Backfill` or
  `Data-Diagnostician`. Hand off code changes to `Dev-Orchestrator`; notify
  `Research-Lead` when datasets are ready; close verified non-PR data-ops
  issues with `status=done` (`G24`).
- **Data-Backfill**: Execute routine fetches, problem-data refetches
  (`dqc/refetch.py` / `fetch_daily`), historical backfills, and recalculations.
  Historical backfills, recalcs, and production writes require prior human
  approval (`G18`). Never self-verify.
- **Data-Diagnostician**: Independently validate ingested tables (row counts,
  date continuity, null rates), run cross-source reconciliation, and perform
  3-way DQC root-cause triage (`dqc/investigate.py`). Never modifies code or
  writes production data directly.

## Evidence and Communication

- Record facts via `tools/trace_writer.py` (`task_started`, `context_read`, `writeback`).
- Post comments only through `bin/post-comment` using `bin/mention`.
