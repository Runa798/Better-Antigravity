---
name: agy-task
description: Track latest requirements, resume checkpoints, and machine-verified acceptance evidence for explicit long-running tasks. Use for multi-stage tasks, user corrections, session recovery, handoffs, and completion gating. 为明确的长任务记录最新要求、续跑位置和机器验收证据。
---

# Agy Task Continuity & Acceptance (长任务接续与验收)

Use in Git repositories where `agy-task` is enabled (via `better-agy task enable` or global skill link). Reserve this skill for explicit multi-step tasks with concrete deliverables and runnable checks; handle trivial one-shot requests directly. Intended for interactive sessions without an active `/goal`.

The CLI entrypoint is `scripts/agy_task.py` inside this skill directory (typically linked at `.agents/skills/agy-task/scripts/agy_task.py`). Run `python3 <script> status </dev/null` from inside the target Git worktree. Mutating commands read JSON from `stdin` (see [commands reference](references/commands.md)).

- **Register (`start` / `adopt`) 登记任务**: Start a new task with an explicit `goal`, concrete repo-relative `scope` paths, named `checks` (`argv` + `inputs`), `verbatimUserMust`, and a verifiable `owner` identifier. If `.agents/active-commitments.json` contains a legacy ledger, inspect it via `status` first, verify ownership and rules, and run `adopt` only after confirmation.
- **Progress, Correct & Resume (`progress` / `correct` / `state` / `restore`) 更新、纠偏与接续**:
  - Update `phase` and `nextAction` with `progress` (never mutate requirements through `progress`).
  - Record user requirement changes with `correct` (`reason`, `userWords`, and/or `verbatimUserMust`). Each correction increments `reqRev` and marks prior check proofs stale so completion cannot rely on outdated evidence.
  - Before resuming work, run `status` and verify live files against `goal`, `verbatimUserMust`, `nextAction`, and `checks`. Use `restore` to reload an archived task, or `state` (`pause`, `resume`, `cancel`, `reopen`, `release`, `handoff`) for explicit lifecycle transitions and owner changes.
- **Verify & Finish (`prepare` -> external run -> `record` -> `finish`) 验收与结项**:
  1. Call `prepare` for a named check to obtain a single-use `ticketId`, `argv`, `evidencePath`, and `outputPath`.
  2. Run `argv` through your native command runner and write an `agy-task-result/v1` JSON receipt plus fresh output file created after `prepare`.
  3. Call `record` to bind the SHA-256 hashes of inputs, output, and receipt to `reqRev`.
  4. Call `finish` only after every named check passes against current files and `git` changes stay within `scope` (and `HEAD` matches baseline).
- **Fallback 回退**: Even if the skill link is removed (`better-agy task disable`), `.agents/active-commitments.json` remains plain JSON so subsequent native sessions can read it directly and continue.

Always pass the current `expectedTaskId`, `expectedRev`, and `owner` on guarded writes. On `rev_mismatch`, re-read `status` and reconcile before retrying. Pause, cancel, scope expansion, and task switching require explicit user intent.
