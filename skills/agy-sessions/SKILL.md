---
name: agy-sessions
description: Search, filter and inspect Antigravity CLI main, branch, subagent and headless sessions in the current project or across all projects; set a local session type override.
---

# AGY Sessions

`agy-sessions` reads the native Antigravity CLI session index, prompt history, and annotations strictly read-only. By default it lists sessions across all projects and all types; when invoked without arguments in an interactive terminal, it launches the interactive resume picker.

## Commands

```sh
agy-sessions list --current --type main --limit 20 --json
agy-sessions list --project /path/to/project --type branch,subagent --query keyword --json
agy-sessions list --project all --type headless --limit 0 --json
agy-sessions show <full-id-or-unique-prefix> --json
agy-sessions tag <id> branch --json
agy-sessions tag <id> auto
```

## Session Types & Filtering

- Types: `main` (interactive primary sessions), `branch` (worktree / branch / forked sessions), `subagent` (nested child agents), `headless` (non-interactive or single-turn batch runs), and filter alias `all`.
- `--query` searches across display title, title, preview, conversation ID, workspace URIs, agent name, and first user prompt.
- `--include-empty` includes empty zero-step sessions.

## Transcripts, Overrides & Storage Maintenance

- `show` returns full metadata including parent/child relationships, native SQLite path, and `transcript_path` / `transcript_exists`.
- `tag` writes only to the independent state file `$XDG_STATE_HOME/better-agy/session-type-overrides.json` (default `~/.local/state/better-agy/session-type-overrides.json`, overridable via `BETTER_AGY_STATE_ROOT`). Pass `auto` to remove a manual override.
- Native Antigravity databases, history files, and annotations are never modified. For deleting or compacting saved conversations on disk (`agy` 1.5.19+), use stock `agy conversations list`, `agy conversations clean --dry-run`, and `agy conversations compact --dry-run` (drop `--dry-run` only when ready to apply).
