# Triage Labels

The skills speak in terms of five canonical triage roles. This file maps those roles to the
actual label strings used in this repo's issue tracker.

| Label in mattpocock/skills | Label in our tracker | Meaning                                       |
| -------------------------- | -------------------- | --------------------------------------------- |
| `needs-triage`             | `needs-triage`       | Maintainer needs to evaluate this issue       |
| `needs-info`               | `needs-info`         | Waiting on reporter for more information      |
| `ready-for-agent`          | `ready-for-agent`    | Fully specified, ready for an AFK agent       |
| `ready-for-human`          | `ready-for-grill`    | Needs human discussion before an agent acts   |
| `wontfix`                  | `wontfix`            | Will not be actioned                          |

When a skill mentions a role (e.g. "apply the AFK-ready triage label"), use the corresponding
label string from this table.

Repo-only labels, not part of the five roles: `audit-finding` (category tag on issues filed by
the nightly audit) and `in-progress` (set by `scripts/agent_loop.sh` while a fix branch is live).
