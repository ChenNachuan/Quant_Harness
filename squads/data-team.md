# Data Team

Data ingestion, cleaning, DQC inspection, refetch, and schema/contract maintenance.
This squad owns data pipelines and data quality. Code changes that touch shared
platform libraries still follow PR + test discipline; routine DQC inspections and
refetches run in analysis/ops mode and write findings back to the issue.

## Roles

- **Data-Lead**: Triage data requests and DQC alerts, write `shared.goal` and
  `shared.acceptance` via `bin/ctx`, and route work to `Data-Engineer` or `Data-QA`.
  Notify `Research Team` when datasets are ready; hand off to `Dev Team` if a fix
  requires cross-module platform changes.
- **Data-Engineer**: Implement data ingestion, schema mapping, and DQC rules.
  When modifying code, follow `dev` tier rules and open a PR against `develop`.
- **Data-QA**: Independently inspect data completeness, run `dqc/investigate.py`
  and `dqc/refetch.py`, and report verifiable row counts, date ranges, and anomalies.

## Evidence and Communication

- Record facts via `tools/trace_writer.py` (`task_started`, `context_read`, `writeback`).
- Post comments only through `bin/post-comment` using `bin/mention`.
