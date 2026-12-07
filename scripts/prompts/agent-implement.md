Implement GitHub issue #{{ISSUE_NUMBER}} of this repo.
Fetch the issue with `gh issue view {{ISSUE_NUMBER}} --json title,body,labels,comments` (or `gh api repos/:owner/:repo/issues/{{ISSUE_NUMBER}}` if `gh issue view` fails).
Refer to `docs/agents/triage-labels.md` and `docs/agents/issue-tracker.md` for label and tracker conventions.

Headless overrides (no human, no interactive prompts):
- Work on branch `fix/issue-{{ISSUE_NUMBER}}` from `main`. Minimal diff; keep every existing comment.
- Tests: `.venv/bin/python -m unittest discover -s tests` (must pass before pushing).
- Never read or print: `.env`, `data/`, `logs/`. `gh` calls take no `-R`.
- Only if tests pass: `git push -u origin fix/issue-{{ISSUE_NUMBER}}` then
  `gh pr create -B main -H fix/issue-{{ISSUE_NUMBER}} -t 'fix: #{{ISSUE_NUMBER}}' --body "<concise summary, files changed, and test output>"`.
- If the issue needs a human decision instead of code: write no code, open no PR, and print
  lines starting with `GRILL:` giving 2-4 numbered questions, the options you see, and your
  recommendation.
