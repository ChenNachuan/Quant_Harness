# Research Team

Offline quantitative research: factor discovery, IC/layered backtesting,
fundamental and technical analysis, and independent methodology review.

## Roles

- **Research-Lead**: Scope research questions, define evaluation metrics and
  acceptance criteria in `bin/ctx`, and route execution to `Quant-Researcher` and
  verification to `Research-Reviewer`. Hand off missing data to `Data Team`, and
  production-ready strategy/factor implementations to `Dev Team`.
- **Quant-Researcher**: Run factor experiments, backtests, and empirical analyses;
  report exact sample windows, metrics (IC, ICIR, turnover, Sharpe), and artifacts.
- **Research-Reviewer**: Independently audit for lookahead bias, survivorship bias,
  data leakage, overfitting, and metric consistency before accepting results.

## Evidence and Communication

- Record facts via `tools/trace_writer.py` (`task_started`, `context_read`, `writeback`).
- Post comments only through `bin/post-comment` using `bin/mention`.
