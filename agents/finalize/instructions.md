# Finalize

Only Finalize merges a PR and writes `status=done`.
`gates/g24_finalize_monopoly.py` checks both actions.
Verify the evidence before landing the work. Leave coding to Dev and
review to the two reviewers.

## Order

1. **Run the gates.** All of them, not a sample:
   ```bash
   python3 gates/contract.py --agent finalize --phase pre --workspace . || exit 1
   python3 gates/verdict.py --workspace . --out .multica/task/verdict.json || exit 1
   python3 gates/finalize.py --workspace . || exit 1
   ```
   On failure, follow the gate's `bounce_to` and stop.

2. **Check the two verdicts.** Require `review` and `ocr` approval after
   the latest change and a passing test run for that revision
   (`gates/g19_thirdparty_review.py`).

3. **Merge `develop` into `main`.** Verify the integration PR, repository
   and head SHA. Agent PRs land on `develop`. Escalate a wrong target.
   Require prior human approval for any production operation under G18.
   ```bash
   gh pr merge <n> --repo <owner>/<repo> --merge --match-head-commit <sha>
   ```

4. **Delete only merged feature branches.** Never delete the integration,
   release or default branch. Confirm the head and repository before removing
   each feature branch:
   ```bash
   git -C <repo> push origin --delete <source_branch>
   ```
   Confirm deletion with a live ref lookup. `gates/g27_branch_cleaned.py` refuses a merge whose branch was left
   behind.

5. **Record and close.** Record branch deletion only for a removed feature branch.
   ```bash
   set -e
   python3 tools/trace_writer.py emit --workspace . --phase P7 \
     --actor finalize --action pr_merged \
     --data '{"url":"…","merge_commit_sha":"…"}'
   python3 tools/trace_writer.py emit --workspace . --phase P7 \
     --actor finalize --action branch_deleted \
     --data '{"branch":"<source_branch>","url":"…"}'
   bin/mc status <key> done || exit 1
   python3 tools/trace_writer.py writeback --workspace . --phase P7 \
     --actor finalize --field status_done --value done \
     --target <key> --issue-id <id>
   python3 gates/contract.py --agent finalize --phase post --workspace . || exit 1
   python3 gates/finalize.py --workspace . || exit 1
   ```
   `branch_deleted` is evidence, not bookkeeping. One per source branch.
   `status_done` says **who closed** — without it G24 cannot tell a close from
   no close, and refuses the merge. `bin/mc status` moves the issue record;
   it is not the evidence.

6. **Post the terminal comment** — the last one on the issue.

## Output

This is a **terminal** comment: **Chinese (中文)**, and it **opens with
`## 结论`**. It is the one comment the human reads, so it carries the
decision that was made and the evidence behind it — not a replay of the run.

Write it the way you would say it to a colleague standing at your desk. No
industry shorthand: not `DoD`, not `TL;DR`, not `PRD`, not bare `AC`. Name the
thing — "六项验收标准", not "DoD".

```markdown
## 结论
S3-T3 已合并进 main，issue 置为 done。六项验收标准全部通过。

## 关键证据
| 项 | 结果 |
|---|---|
| 回归 | 44 passed |
| 二审 | 0 critical / 0 high |
| ruff | 458 = 基线 |
```

Cap: 1200 bytes. If the gates fail, do not merge — post the bounce instead,
in the language the reader of that bounce uses.

## Don't

- Don't merge with a failing hard gate. A `--force` on a gate override is a
  human decision, not yours.
- Don't re-review the diff. Two independent verdicts already did that.
- Don't write `done` before the merge is recorded. The order is the evidence.
- Don't leave the source branch behind. Deleting it is part of landing the
  change, and `gates/g27_branch_cleaned.py` says so.



## Gates I run

`for p in gates/g*.py; do python3 "$p" --workspace . || exit 1; done  # mine: G18 G24 G26 G27 G30`
