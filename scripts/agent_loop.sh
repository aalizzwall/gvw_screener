#!/usr/bin/env bash
# ponytail agent loop: audits the repo into issues, fixes ready-for-agent issues,
# merges their PRs when CI is green, reviews open PRs, and hands ambiguous items to
# the ready-for-grill label.
#
#   systemd --user timer: gvw-patrol.timer (03:30 CST) -> gvw-patrol.service
#   env:  PI_BIN, PI_MODEL (gemini-4-hydrogen if GEMINI_API_KEY
#         is set, else local splash), GVW_DIR, DRY_RUN=1 for a plan-only run
#   gh calls take no -R: this box's token only resolves the repo from the cwd.
set -eu
REPO=${REPO:-aalizzwall/gvw_screener}
DIR=${GVW_DIR:-$(cd "$(dirname "$0")/.." && pwd)}
PI=${PI_BIN:-$(which pi 2>/dev/null || echo "/usr/bin/pi")}

[ -f "$DIR/.env" ] && export GEMINI_API_KEY=${GEMINI_API_KEY:-$(sed -n 's/^GEMINI_API_KEY="\([^"]*\)".*/\1/p' "$DIR/.env")}
MODEL=${PI_MODEL:-$( [ -n "${GEMINI_API_KEY:-}" ] && echo google/gemini-4-hydrogen || echo splash/local/qwen3.8-flash-next-q2_0 )}

exec 9>/tmp/gvw-agent-loop.lock
flock 9

cd "$DIR"
git checkout -q main && git pull -q

# 0. Audit: keep the queue fed, only when it is thin so it cannot spam issues.
open=$(gh issue list --label ready-for-agent --state open --json number | jq 'length')
if [ "$open" -lt 3 ]; then
  if [ -z "${DRY_RUN:-}" ]; then
    "$PI" -p --no-session --model "$MODEL" /patrol-audit
  else
    echo "would run /patrol-audit (queue has $open ready-for-agent)"
  fi
fi

# 1. Fix: oldest ready-for-agent issue -> branch -> pi-dev fix -> PR
issue=$(gh issue list --label ready-for-agent --state open --limit 1 --json number | jq -r '.[0].number // empty')
if [ -n "$issue" ]; then
  if [ -z "${DRY_RUN:-}" ]; then
    gh label create ready-for-grill -c d876e3 -d 'Needs human discussion before an agent acts' || true
    git checkout -q -B "fix/issue-$issue" main
    out=$("$PI" -p --no-session --model "$MODEL" \
      "Fix GitHub issue #$issue in this repo. Minimal diff, keep all existing comments. Run tests with .venv/bin/python -m unittest discover -s tests; open a PR only if they pass: git push -u origin fix/issue-$issue then gh pr create -B main -H fix/issue-$issue -t 'fix: #$issue'. If the issue needs a human decision instead of code, do not code and do not open a PR: print lines starting with GRILL: giving 2-4 numbered questions, the options you see, and your recommendation.")
    grill=$(printf '%s\n' "$out" | sed -n '/GRILL:/,$p')
    if [ -n "$grill" ]; then
      gh issue edit "$issue" --remove-label ready-for-agent --add-label ready-for-grill
      gh issue comment "$issue" --body "$grill"
    else
      gh label create in-progress -c ededed || true
      gh issue edit "$issue" --remove-label ready-for-agent --add-label in-progress || true
      pr=$(gh pr list --head "fix/issue-$issue" --state all --json number --jq '.[0].number // empty')
      if [ -n "$pr" ] && gh pr checks "$pr" --watch; then
        gh pr merge "$pr" --squash \
          && gh issue close "$issue" --comment "Closed by agent loop: merged PR #${pr}." \
          && gh issue edit "$issue" --remove-label in-progress || true
      elif [ -n "$pr" ]; then
        gh pr edit "$pr" --add-label ready-for-grill || true
      fi
    fi
  else
    echo "would fix issue #$issue on branch fix/issue-$issue with $MODEL"
  fi
fi

# 2. Review: open PRs without a ponytail-review comment get one verdict each
for pr in $(gh pr list --state open --limit 5 --json number | jq -r '.[].number'); do
  gh pr view "$pr" --json comments --jq '.comments[].body' | grep -q 'ponytail-review' && continue
  if [ -z "${DRY_RUN:-}" ]; then
    verdict=$("$PI" -p --no-session --model "$MODEL" \
      "Use the ponytail-review skill on PR #${pr} of $REPO (read it via gh pr diff ${pr}). Output only the review verdict.")
    gh pr comment "$pr" --body "ponytail-review: $verdict"
  else
    echo "would review PR #${pr} with $MODEL"
  fi
done
