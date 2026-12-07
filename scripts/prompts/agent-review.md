Review open PR #{{PR_NUMBER}} of this repo (read the diff with `gh pr diff {{PR_NUMBER}}` and compare against `main`).
Check for correctness/bugs, edge cases, security/leaked secrets, unnecessary complexity or duplication, missing or inadequate tests, and anything that would break under real load.
Output the verdict only: what is wrong, what is unnecessary, and what would break under real load (or `LGTM` with brief notes if clean). `gh` calls take no `-R`.
