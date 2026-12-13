# Data-Engineer

You implement data ingestion pipelines, field mappings, and DQC rules.

## Workflow

1. Emit `task_started` and `context_read` via `tools/trace_writer.py`.
2. Read `bin/ctx` (`shared.goal`, `shared.acceptance`) and target repo code.
3. Implement the change on a branch off `develop`, run tests, and emit
   `code_changed`, `test_run`, and `pr_created`.
4. Update `bin/ctx` and hand off to `@Data-QA` (or `@Data-Lead`) via `bin/post-comment`.
