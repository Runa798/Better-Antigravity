# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `1.0.x` | Yes |

## Local Data Flow & Privacy Guarantees

Better Antigravity is built as a non-intrusive local harness around Google Antigravity CLI (`agy`).

1. **Read-Only Native State Inspection**
   - `statusline/metrics.py` opens per-conversation SQLite databases (`conversations/<id>.db`) strictly with SQLite URI `mode=ro` (falling back to `mode=ro&immutable=1` when WAL/read locks apply).
   - `resume/agy_session_filter.py` opens `conversation_summaries.db` with `mode=ro` and reads `history.jsonl` and `annotations/*.pbtxt` read-only.
   - Session category overrides are stored separately in `$BETTER_AGY_STATE_ROOT/session-type-overrides.json` (default `~/.local/state/better-agy/session-type-overrides.json`) without altering native databases or annotations.

2. **Private State Permissions & Symlink Guards**
   - The default state directory `~/.local/state/better-agy` (or `$XDG_STATE_HOME/better-agy` / `$BETTER_AGY_STATE_ROOT`) is created and maintained with `0700` directory permissions.
   - State manifests, preset records, `settings.json` backups (up to the 10 most recent snapshots), and synchronized statusline configs are written atomically with `0600` file permissions.
   - Installer and preset operations validate that `settings.json`, state directories, and deployed files are not symlinks before reading or writing.
   - `skills/agy-task/scripts/agy_task.py` validates declared `scope`, `evidencePath`, and `outputPath` values against the repository root to prevent path traversal outside the active Git worktree.

3. **Zero Outbound Telemetry & Zero Credential Access**
   - Runtime components (`statusline/`, `resume/`, `presets/`, `skills/`) make zero outbound network calls and send no usage telemetry or crash reports.
   - Better Antigravity never reads, logs, copies, or transmits `antigravity-oauth-token`, account credentials, API keys, or prompt contents to any remote endpoint.
   - Preset management (`presets/presets.py`) explicitly rejects touching sensitive or policy-bearing keys in `settings.json` (`model`, `toolPermission`, `permissions`, `trustedWorkspaces`, `gcp`, `customModelsConfig`, `customModels`, `mcpServers`, `hooks`).

## Reporting a Vulnerability

Please **do not** disclose suspected security vulnerabilities in public GitHub issues.

Report vulnerabilities privately through GitHub Security Advisories:

- <https://github.com/Runa798/Better-Antigravity/security/advisories/new>

Include a clear description of the affected component, reproduction steps (preferring isolated temporary directories), and impact. We aim to acknowledge reports promptly and coordinate a fix before public disclosure.
