#!/usr/bin/env bash
# GVW nightly agent loop: audits the repo into tickets (patrol-audit), implements
# ready-for-agent issues (agent-implement), merges their PRs when CI is green, reviews
# open PRs (agent-review), and hands ambiguous items to the ready-for-grill label.
#
#   systemd --user timer: gvw-patrol.timer (03:30 CST) -> gvw-patrol.service
#   env:  AGY_BIN, AGY_MODEL (default: gemini-4-hydrogen-medium with fallbacks),
#         AGY_TIMEOUT (default: 900s), GVW_DIR, DRY_RUN=1 for a plan-only run
#   gh calls take no -R: this box's token only resolves the repo from the cwd.
set -eu
DIR=${GVW_DIR:-$(cd "$(dirname "$0")/.." && pwd)}
PROMPTS_DIR="$DIR/scripts/prompts"
AGY=${AGY_BIN:-$(command -v agy 2>/dev/null || echo "$HOME/.local/bin/agy")}
AGY_TIMEOUT=${AGY_TIMEOUT:-900s}
DEFAULT_MODEL=${AGY_MODEL:-gemini-4-hydrogen-medium}

load_prompt() {
  local name="$1"
  local key="${2:-}"
  local val="${3:-}"
  local path="$PROMPTS_DIR/${name}.md"
  if [ ! -f "$path" ]; then
    echo "Prompt template not found: $path" >&2
    return 1
  fi
  local content
  content=$(cat "$path")
  if [ -n "$key" ]; then
    content=${content//"{{$key}}"/"$val"}
  fi
  printf '%s' "$content"
}

run_agy() {
  local prompt="$1"
  if [ ! -x "$AGY" ]; then
    echo "agy CLI not found or not executable: $AGY" >&2
    return 1
  fi

  local candidates=()
  if [ -n "${AGY_MODEL:-}" ]; then
    candidates+=("$AGY_MODEL")
  fi
  local fallback
  for fallback in gemini-4-hydrogen-medium gemini-4-carbon-medium gemini-4-neon-medium ""; do
    local seen=0
    local existing
    for existing in "${candidates[@]+"${candidates[@]}"}"; do
      if [ "$existing" = "$fallback" ]; then
        seen=1
        break
      fi
    done
    if [ "$seen" -eq 0 ]; then
      candidates+=("$fallback")
    fi
  done

  local model out
  for model in "${candidates[@]}"; do
    local label="${model:-agy/default}"
    local cmd=(
      "$AGY"
      --output-format text
      --dangerously-skip-permissions
      --disable-slash-commands
      --print-timeout "$AGY_TIMEOUT"
    )
    if [ -n "$model" ]; then
      cmd+=(--model "$model")
    fi
    cmd+=("-p=$prompt")

    echo "Running agy with model: $label" >&2
    if out=$("${cmd[@]}" </dev/null); then
      if [ -n "$out" ]; then
        printf '%s\n' "$out"
        return 0
      fi
      echo "Model $label returned empty output, trying next model..." >&2
    else
      echo "Model $label failed, trying next model..." >&2
    fi
  done

  echo "All agy models failed." >&2
  return 1
}

exec 9>/tmp/gvw-agent-loop.lock
flock 9

cd "$DIR"
git checkout -q main && git pull -q

# 0. Audit: keep the queue fed, only when it is thin so it cannot spam issues.
open=$(gh issue list --label ready-for-agent --state open --json number | jq 'length')
if [ "$open" -lt 3 ]; then
  if [ -z "${DRY_RUN:-}" ]; then
    audit_prompt=$(load_prompt "patrol-audit")
    run_agy "$audit_prompt"
  else
    echo "would run patrol-audit with $DEFAULT_MODEL (queue has $open ready-for-agent)"
  fi
fi

# 1. Fix: oldest ready-for-agent issue -> branch -> agy fix -> PR
issue=$(gh issue list --label ready-for-agent --state open --limit 1 --json number | jq -r '.[0].number // empty')
if [ -n "$issue" ]; then
  if [ -z "${DRY_RUN:-}" ]; then
    gh label create ready-for-grill -c d876e3 -d 'Needs human discussion before an agent acts' || true
    git checkout -q -B "fix/issue-$issue" main
    impl_prompt=$(load_prompt "agent-implement" "ISSUE_NUMBER" "$issue")
    out=$(run_agy "$impl_prompt")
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
    echo "would fix issue #$issue on branch fix/issue-$issue with $DEFAULT_MODEL"
  fi
fi

# 2. Review: open PRs without a code-review comment get one verdict each
for pr in $(gh pr list --state open --limit 5 --json number | jq -r '.[].number'); do
  gh pr view "$pr" --json comments --jq '.comments[].body' | grep -q 'code-review' && continue
  if [ -z "${DRY_RUN:-}" ]; then
    review_prompt=$(load_prompt "agent-review" "PR_NUMBER" "$pr")
    verdict=$(run_agy "$review_prompt")
    gh pr comment "$pr" --body "code-review: $verdict"
  else
    echo "would review PR #${pr} with $DEFAULT_MODEL"
  fi
done
