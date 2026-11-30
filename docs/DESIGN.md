# Factory design specification

The first milestone is a local, installable `/factory` skill that resolves the current repo, guides intake, and saves a draft for human review. This specification describes planned behavior. The [architecture](ARCHITECTURE.md) explains where state and authority live.

## SETUP-01 · Install the skill

Bootstrap the CLI from a checked-out revision with `pipx install .`. The package exposes `100xprism-factory`. This is a proposed bootstrap for the demo.

```bash
100xprism-factory install
cd /path/to/project
100xprism init
claude
```

- `install` writes a versioned Factory-owned `~/.claude/skills/factory/SKILL.md` and prints its location. A second run against the same version produces the same file. An update may replace an unchanged Factory-owned version. A user-authored file or modified generated file produces a conflict with its path.
- The Factory skill is available by name when Claude Code loads personal skills. The skill is explicitly invoked. Setup preserves existing 100xPrism skills and Claude settings. [Claude Code skill locations](https://code.claude.com/docs/en/skills#skills-locations)
- `100xprism init` remains the existing project setup command. Factory resolves the Git root and GitHub `origin`. `doctor` reports any repo-level Claude guidance and tracked-projects entry it finds. Claude-only setup can leave that registry empty and can preserve existing repo instructions. On first use, the skill shows the resolved repo and asks the operator to confirm it before saving a plan.
- `100xprism-factory doctor --repo . --json` reports the repo, CLI and skill versions, GitHub identity, and any detectable 100xPrism project setup. Missing prerequisites produce an actionable status. Authentication for GitHub writes is checked when that capability is introduced.

### SETUP-02 · Run from a checkout

A contributor clones this repo, runs `100xprism init` with Claude Code selected, and starts Claude Code at the repo root. The checked-in `.claude/skills/factory-dev/SKILL.md` invokes `python3 scripts/dev_factory.py`. That launcher loads `src/` from the same checkout and points the shared CLI at the checkout's ignored `.factory-dev/` state directory. The checkout remains the code source when a Factory binary is already on `PATH`. The skill reports development mode and the source root.

Use `/factory-dev` because an installed personal `/factory` can take precedence over a same-named project skill. Both skills share the same CLI and input contracts. Test the released installer separately in a temporary home. [Claude Code skill precedence](https://code.claude.com/docs/en/skills#resolve-skills-that-share-a-name)

## INTAKE-01 · Resolve the request

```text
/factory Show whether card payments are available on the checkout page
/factory EPIC-42
/factory TASK-107
```

| Input | First milestone behavior | Later execution behavior |
|---|---|---|
| Feature description | Ask about outcome, owner, boundaries, and ambiguous acceptance criteria. Save a draft when the user supplies the required fields. | An approved plan may be published and executed through the controller. |
| `EPIC-<positive integer>` | Load the repo-scoped epic, current revision, approval state, and next decision. | Resume its controller after reconciling existing attempts. |
| `TASK-<positive integer>` | Load the task, parent epic, prerequisites, and next decision. | Run only when its plan is approved and prerequisites are verified. |

A bare ID prefix with a malformed value produces `invalid_input`. An exact valid ID absent from the current repo produces `not_found`. Preserve multiline feature text as entered. Pass user text on standard input to a fixed command. Keep repo and issue identities scoped to the selected Git root.

### CLI contract for the first milestone

| Command | Input | Result |
|---|---|---|
| `install` | Current user configuration directory | Skill path and install outcome. |
| `doctor --repo . --json` | Local path or subdirectory | Repo identity, prerequisite status, and suggested action. |
| `intake --repo . --stdin --json` | UTF-8 description or ID on stdin | Classified intent, resolved item when available, and next action. |
| `plan draft --repo . --stdin --json` | One JSON draft document on stdin | Assigned epic ID, revision, status, and validation results. |

Successful machine-readable commands emit one JSON object on stdout. Errors use the same envelope with a stable code and a useful message. Human diagnostics go to stderr. Exit codes are 0 for success, 2 for invalid input, 3 for project or install conflicts, 4 for a missing item, and 1 for an unexpected failure.

```json
{
  "schema_version": 1,
  "status": "ok",
  "code": "intake_required",
  "repo": "github.com/example/checkout",
  "intent": "feature",
  "epic_id": null,
  "task_id": null,
  "next_action": "draft_plan"
}
```

## PLAN-01 · Save a reviewable draft

A draft specifies the goal, owner, scope, non-goals, requirement IDs and acceptance checks, task IDs and dependencies, and an approved-target proposal. Include check IDs for tests and human verification. Record open questions separately so a draft can exist without approval.

```json
{
  "goal": "Show when card payments are available at checkout",
  "owner": "checkout-team",
  "target_branch": "main",
  "open_questions": [],
  "scope": ["Payment status on the checkout page"],
  "non_goals": ["Changing payment authorization"],
  "requirements": [
    {
      "id": "REQ-01",
      "text": "Show card availability and expose the same status to a screen reader",
      "acceptance_check_ids": ["checkout-e2e", "checkout-a11y"]
    }
  ],
  "tasks": [
    {"id": "TASK-1", "title": "Expose checkout status", "depends_on": [], "requirement_ids": ["REQ-01"]},
    {"id": "TASK-2", "title": "Render checkout status", "depends_on": [], "requirement_ids": ["REQ-01"]},
    {"id": "TASK-3", "title": "Verify checkout end to end", "depends_on": ["TASK-1", "TASK-2"], "requirement_ids": ["REQ-01"]}
  ]
}
```

Task IDs are scoped by repo. The controller can assign final repository-unique IDs when saving a new epic and remap dependency references in the same transaction. Reject duplicate IDs, cyclic dependencies, unknown references, and requirements without acceptance checks. Use stable epic IDs and immutable revisions. The first milestone can create and read drafts. A draft is `draft` until a later controller verifies the human-approved plan PR and matching revision. The controller records the confirmed repo identity when saving the first local draft. GitHub delivery actions remain pending at this stage.

## EXEC-01 · One task through a human merge

Use independent Claude sessions for implementation and review. Pin the approved plan, policy digest, worktree base, and attempt ID when launching. Start with one worker. Enable parallelism only after overlap and lease tests pass.

| State | Next condition |
|---|---|
| `queued` | Approved revision and verified dependencies allow one active attempt. |
| `running` | A valid checkpoint or handoff identifies the current attempt and SHA. |
| `reviewing` / `waiting_ci` | Track independent review and CI separately. Blocking findings or failed required CI return a bounded fix attempt. |
| `awaiting_human_merge` | Current review and candidate checks pass for the intended target. A changed SHA invalidates affected evidence. |
| `merged_waiting_regression` | Observe the exact approved PR merged to the target, then run or observe regression on its resulting SHA. |
| `verified` | Required regression passes. Dependents and epic release can evaluate readiness. |
| `blocked` | Record the failed decision, reason, expected action, and owner. |

## OBS-01 and REL-01 · Show evidence and release

The dashboard shows epic and task states, the latest check, the blocking reason, review and CI links, elapsed time, and cost coverage. The event stream carries the same identities used by the controller. Verify ordered replay after reconnect and keep unknown spend visible.

An epic handoff names the pinned merged SHA, the verified requirements and tasks, and the approved release policy. A staging drill must record the deployment ID, measured breach, delivered alert receipt, restored baseline digest, and fresh recovery samples. Production rollout follows only after the staging drill meets its acceptance criteria.

## Demo acceptance

- [ ] On a clean machine profile, install the skill twice. Both runs resolve to one intact skill.
- [ ] Open Claude Code in a repo initialized by 100xPrism. All three input forms reach the correct route. From a subdirectory, Factory resolves the same repo.
- [ ] Save and reload a valid draft. A malformed ID, cycle, or missing check has a specific error and causes no external action.
- [ ] In the next milestone, show a failed required check block a task, a new commit require fresh review, and a verified human merge release its dependent.
- [ ] In later milestones, restart after a saved handoff, observe the final dashboard trace, and verify a real staging rollback.
