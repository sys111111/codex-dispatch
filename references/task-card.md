# Task card template

Codex starts with none of the planner's context. The task card is everything it knows, so write it to stand alone. Delete sections that don't apply; keep the order.

```markdown
# Task <task-id>: <one-line goal>

## Goal
<What must be true when this is done. One short paragraph.>

## Why
<The reason behind the task, trade-offs, and the decision it feeds. Codex uses this to make sensible calls on details the card doesn't cover.>

## Read first
- `<path>` — <why it matters for this task>
- `<path>:<line>` — <the specific behavior to look at>

## Plan & Settled Decisions
- <Exact architecture, API signatures, edit order, and fixed choices settled during the Plan phase — do not substitute.>
- <Dataset, metric, protocol, library, or compatibility constraints that must be preserved.>

## Scope
- You own: <files / directories you may change>
- Do not touch: <files, shared definitions, other tasks' directories>
- Your call: <local implementation details Codex decides>
- Environment: sandbox `<workspace-write|read-only>` in `<cwd>`; network is `<off|on>`; `<python / node / tool versions if relevant>`; do NOT run `git commit`

## Acceptance criteria
- [ ] <checkable statement> — check with `<command>`
- [ ] <checkable statement> — check with `<command>`

## Report
Final message must follow the output schema. Mark `status` as `done` only if every criterion above was checked and met; otherwise `partial` or `blocked`, with concrete details in `blockers`, `deviations`, and `needs_decision`.
```

## Writing notes

- **Criteria before dispatch.** Write the acceptance criteria before dispatching. If they change after you see a result, say so explicitly in the `resume` follow-up instead of quietly moving the target.
- **Point, don't paste.** Link exact file paths and line numbers the planner already located; paste only short excerpts Codex cannot read itself (e.g., an external error log).
- **Keep the repo clean.** Save task cards under `<repo>/.codex-dispatch/cards/<task>.md` (auto-gitignored by `.codex-dispatch/.gitignore`).
- **One owner per thing.** Parallel tasks must have disjoint `You own` lists and separate `--worktree` checkouts or `--cwd` directories.
- **Follow-ups are short.** A `resume` turn keeps the thread's context, so send only the new evidence, failure output, or user decision.
