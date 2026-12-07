Queue-filling run for this repo. File tickets; change no code, open no PR.
Focus: dead code, real bugs, risky untested paths, stale config.

Read `docs/agents/triage-labels.md` and `docs/agents/issue-tracker.md` first for the label
vocabulary and issue tracker rules.

Rules:
- `gh issue list --state open --json number,title,labels` first. Never file a duplicate or
  near-duplicate; if one exists, report it and move on.
- At most 2 new tickets this run. Each names a concrete file/symbol and how to verify it.
- Never read or print: `.env`, `data/`, `logs/`. `gh` calls take no `-R` (this box's token
  resolves the repo only from the cwd).

For each ticket:
- `gh issue create --title "[audit] <one line>" --body "<what, where (file:symbol), why it matters, how to verify>" --label audit-finding`
  plus exactly one of `ready-for-agent` (fix is mechanical and provable by
  `.venv/bin/python -m unittest discover -s tests`) or `ready-for-grill` (needs a human
  decision).
- For a `ready-for-grill` ticket also post:
  `gh issue comment <n> --body "GRILL: <2-4 numbered questions, the options, your recommendation>"`

Finish with 3 lines: tickets filed (numbers), duplicates skipped, anything unclassifiable.
