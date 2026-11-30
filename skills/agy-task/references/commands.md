# Agy Task CLI Reference (命令参考)

Run all commands inside the target Git worktree. Replace `$task_tool` with `.agents/skills/agy-task/scripts/agy_task.py` (or `skills/agy-task/scripts/agy_task.py` when running directly from the toolkit repo). You can also invoke `better-agy task run <action>`.

```bash
task_tool=.agents/skills/agy-task/scripts/agy_task.py
python3 "$task_tool" status </dev/null
python3 "$task_tool" list </dev/null
```

## 1. Register, Correct & Resume (登记、纠偏和接续)

Define concrete `scope` paths (files or directories ending in `/`, no globs) and named `checks` whose `inputs` cover every file, test, or config that can invalidate the check result.

```bash
python3 "$task_tool" start <<'JSON'
{
  "goal": "Implement request validation in app service",
  "verbatimUserMust": ["Only modify src/app.py and tests/test_app.py"],
  "owner": "session-main-1",
  "scope": ["src/app.py", "tests/test_app.py"],
  "nextAction": "Write unit tests and update src/app.py",
  "checks": {
    "unit": {
      "argv": ["python3", "-m", "unittest", "tests/test_app.py"],
      "inputs": ["src/app.py", "tests/test_app.py"]
    }
  }
}
JSON
```

Pass `expectedTaskId`, latest `expectedRev`, and `owner` on every subsequent mutating call. When the user revises requirements or scope, use `correct` (do not use `progress`):

```bash
python3 "$task_tool" correct <<'JSON'
{
  "expectedTaskId": "<taskId>",
  "expectedRev": 1,
  "owner": "session-main-1",
  "reason": "User expanded validation rules and scope",
  "verbatimUserMust": [
    "Only modify src/app.py and tests/test_app.py",
    "Reject empty payload keys with HTTP 400"
  ],
  "nextAction": "Update validation branch in src/app.py and re-run tests"
}
JSON
```

| Command | Purpose & Key Fields |
| --- | --- |
| `status` / `list` | Inspect active task state, check freshness (`passed`/`failed`/`blocked`/`stale`/`unrun`), `git` drift, and archived task summaries. |
| `adopt` | Explicitly migrate a legacy `.agents/active-commitments.json` after backing it up under `.agents/task-state/legacy-backups/`. Accepts `start` fields plus `confirmedOldEnded: true` when taking over another owner's legacy ledger. |
| `start` | Create a new `agy-task/v1` task. If an active/completed task can be replaced, supply `expectedTaskId` and `expectedRev` to archive it before starting the new one. |
| `progress` | Update `phase` and/or `nextAction` only. Rejects requirement/scope/check edits (`use_correct`). |
| `correct` | Revise `goal`, `verbatimUserMust`, `requirementsAnchor`, `commitments`, `scope`, `checks`, `phase`, or `nextAction` with explicit `reason` / `userWords` / `verbatimUserMust`. Increments `reqRev` and invalidates pending tickets. |
| `state` | Execute lifecycle `op`: `pause`, `resume`, `cancel`, `reopen`, `release`, or `handoff`. `reopen` moves `canceled` back to `active` and marks prior proofs stale. `handoff` requires `newOwner` and prior `release` (or `confirmedOldEnded: true`). |
| `restore` | Reload an archived snapshot by `taskId`, archiving any replaceable current task first. |
| `finish` | Verify `HEAD` matches `gitBaseline`, all changes are within `scope` (including `.agents/hooks.json`, `.mcp.json`, etc.), and every named check is currently `passed`, then mark `completed` and archive. |

## 2. Check Evidence Workflow (机器验收证据)

1. Request a ticket via `prepare` (`expectedTaskId`, `expectedRev`, `owner`, `check`).
   The response returns `ticketId`, `argv`, `evidencePath`, `outputPath` (when no custom `evidencePath` was declared), and a bumped `rev`.
2. Run `argv` externally in your native command tool, writing command output to `outputPath` (created/modified after `prepare`), and write a JSON receipt at `evidencePath`:

```json
{
  "schema": "agy-task-result/v1",
  "ticketId": "<ticketId from prepare>",
  "argv": ["python3", "-m", "unittest", "tests/test_app.py"],
  "exitCode": 0,
  "outputPath": "<fresh outputPath created after prepare>"
}
```

- Passing results (`exitCode: 0`) require a fresh `outputPath` file whose `mtime` is not older than `prepare` (the file may be empty if the command produces no output, and its SHA-256 is recorded).
- Failed or blocked checks (`exitCode != 0` or `"status": "blocked"`) may provide `outputPath` or inline `stdout`/`stderr`.
- Call `record` with `expectedTaskId`, the latest `expectedRev`, `owner`, and `ticketId`.

For commands that only emit terminal stdout/stderr, capture both log and receipt atomically:

```bash
ticket='<ticketId>'
result='<evidencePath>'
log_out='<outputPath>'
(
  umask 077
  mkdir -p -- "$(dirname -- "$result")"
  command=(python3 -m unittest tests/test_app.py)
  rc=0
  "${command[@]}" > "$log_out" 2>&1 || rc=$?
  python3 - "$ticket" "$result" "$log_out" "$rc" "${command[@]}" <<'PY'
import json
import sys
from pathlib import Path

ticket, result, output, code, *argv = sys.argv[1:]
Path(result).write_text(json.dumps({
    "schema": "agy-task-result/v1",
    "ticketId": ticket,
    "argv": argv,
    "exitCode": int(code),
    "outputPath": output,
}), encoding="utf-8")
PY
)
```
