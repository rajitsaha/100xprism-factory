---
name: factory-dev
description: Run 100xPrism Factory from this checkout in development mode (local intake and drafts only).
disable-model-invocation: true
argument-hint: "<feature description> | EPIC-<n> | TASK-<n>"
---

# /factory-dev — development mode

This skill runs the Factory source in **this checkout** through
`python3 scripts/dev_factory.py`, even if an installed `100xprism-factory` is on
`PATH`. Tell the user they are in development mode and show the `source_root`
from each result. State lives under `<Factory state root>/dev/<checkout key>/`,
outside the checkout. Development mode accepts local intake and draft actions
only; worker launches, GitHub mutations, and deployments are rejected.

Use the same routing as `/factory`, replacing `100xprism-factory` with
`python3 scripts/dev_factory.py` (run from the repo root):

1. `python3 scripts/dev_factory.py doctor --repo . --json` — stop and show the
   message if `status` is `error`.
2. Classify the input via stdin, never shell interpolation:

   ```bash
   python3 scripts/dev_factory.py intake --repo . --stdin --json <<'FACTORY_INPUT'
   $ARGUMENTS
   FACTORY_INPUT
   ```

   - `intake_required`: interview for outcome, owner, scope, non-goals,
     requirements with acceptance check IDs, tasks and dependencies, and the
     target branch; confirm the repo; then save a draft.
   - `epic_found` / `task_found`: summarize the item and its `next_action`.
   - `invalid_input` / `ambiguous_input`: ask for the ID alone or a restated request.
   - `not_found`: ask for a corrected ID or repo.
3. Save a draft by passing one JSON document on stdin:

   ```bash
   python3 scripts/dev_factory.py plan draft --repo . --stdin --json [--confirm-repo <repo>] [--epic EPIC-<n>] <<'FACTORY_DRAFT'
   { ...draft JSON... }
   FACTORY_DRAFT
   ```

   On first use in a repo (`repo_confirmation_required: true`), show the user
   the `repo` value, ask them to confirm it, and only then pass
   `--confirm-repo <repo>`. Pass `--epic EPIC-<n>` to save a new revision.
   Report the assigned `epic_id`, task IDs, and revision.
