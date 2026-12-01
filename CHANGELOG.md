# Changelog

All notable changes to **Better Antigravity** are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/).

## [1.0.1] - 2026-12-01

### Fixed

- **macOS Symlinked Path Parity & CI Stability**: Unified logical vs resolved path handling across `install.py`, `presets/presets.py`, `statusline/metrics.py`, and `resume/agy_session_filter.py` when parent directories cross symlinks (`/var -> /private/var`, `/tmp -> /private/tmp`), switched `.git` root discovery to physical-first OS traversal without premature `..` collapse, added `powerline_dir_real` verification across `install`/`uninstall`/`preset`/`sync-config`, bounded PTY writes and cleanup timeouts with non-blocking `termios.TCSANOW` `SIGTERM` teardown, and added `timeout-minutes: 20` to CI jobs.
- **`doctor` Native `agy` Detection & `uv` Console Scripts**: `_find_native_agy()` no longer skips `--local-bin` (`~/.local/bin`), only skipping repo wrapper paths and symlinks pointing into the repo; `_looks_like_own_console_script_text()` supports both `sys.exit(main())` / `raise SystemExit(main())` and POSIX `uv` Python entrypoint symlinks while keeping shell scripts and external targets untouched.
- **Custom `--gemini-home` & URI Parity**: `settings_command()` passes `BETTER_AGY_GEMINI_HOME` when `--gemini-home` differs from `$HOME`, `statusline/metrics.py` matches `install.py` parent-of-`.gemini` semantics without premature `normpath`, and `agy_session_filter.py` restricts canonical local matching to local `file:` URIs.
- **Remote Project & Non-TTY `agy-sessions` Routing**: `resolve_resume_picker_args()` preserves `--project <name>` for native `agy` when `--remote-agent` is used or when `--project` is not `all`/`current`/an existing directory, normalizes relative local `--project` paths against `--cwd` across `pick`/`list`, and routes non-TTY flag invocations of `agy-sessions` to `list`.
- **Statusline Language Priority**: `statusline/metrics.py` resolves language in priority order `BETTER_AGY_LANG` -> `statusline.config.json["language"]` -> `LC_ALL` / `LANG`; `resolve_language()` treats `BETTER_AGY_LANG=auto` consistently with unset.

### Changed

- **Legacy `agy-kit` Migration (`--adopt-legacy`)**: Added opt-in `--adopt-legacy` flag to `install` to safely replace verified legacy `agy-kit` symlinks, clean `# >>> agy-resume-filter >>>` rc blocks while preserving surrounding CRLF bytes and rejecting modern checkout collisions, and preserve customized `statusline.config.json` (including `null` widgets) across legacy upgrades unless `--reset-statusline-config` is passed.
- **Session Discovery & Statusline Efficiency**: Optimized `discover_sessions()` to skip unnecessary `transcript_exists` checks and `annotations` scans (with `OSError` fallback), guarded narrow terminal width calculations, deferred optional stdlib imports in `metrics.py`, and adjusted default `exec` widget `interval` from `1`s to `2`s in `statusline/statusline.config.json`.

## [1.0.0] - 2026-11-30

### Added

- **Unified Control CLI (`better-agy` / `install.py` / `install.sh`)**:
  - Subcommands: `install`, `doctor [--json]`, `uninstall [--keep-presets] [--json]`, `preset list|show|apply|rollback`, `sync-config`, and `task enable|disable|run`.
  - Backward-compatible installer flags (`--check`, `--sync-config`, `--uninstall`) and portable XDG state storage (`~/.local/state/better-agy`, `0700`, overridable via `--state-root` or `BETTER_AGY_STATE_ROOT`).
  - Field-level lossless `settings.json` uninstall restoration via `install-manifest.json` and `preset-state.json`.
  - One-line remote bootstrap (`install.sh`) supporting `--preset`, `--no-preset`, `--with-shell-wrapper`, and `--no-shell-wrapper`.
- **Module 1 — Live Telemetry Statusline (`statusline/`)**:
  - Bundled `wassim-azi/agy-powerline` `v2.0.1` (`statusline/statusline.js`, MIT) with `statusline/metrics.py` pure-stdlib protobuf decoder.
  - Real-time 1-step / 10-step token generation throughput (`t/s`, with `<0.25s` buffered step fallback), 5-step weighted prompt cache hit rate (`%`), context bar, Git state, and 5h/7d quota pacing.
  - Auto-detected `en` / `zh-CN` config rendering and portable `sync-config` sanitization.
- **Module 2 — 4-Tier Session Resume (`resume/` & `skills/agy-sessions/`)**:
  - Read-only discovery across `conversation_summaries.db`, `history.jsonl`, and `annotations/*.pbtxt`, classifying sessions into `main`, `branch`, `subagent`, and `headless`.
  - Interactive Raw TTY search picker (`agyr`, `agyra`, `agyb`, `agy-sessions`) with English / Simplified Chinese auto-detection, live query filtering, `Tab` type cycling, `Ctrl+P` scope toggle, and `F2` isolated override tagging.
  - Zero-overhead optional shell wrapper (`--with-shell-wrapper`) intercepting interactive `agy resume` / `-r` / `--resume` while passing `--native` and all other commands straight through.
- **Module 3 — Safe Terminal Presets (`presets/presets.py`)**:
  - Four built-in UI presets: `inline-scroll` (default recommended), `readable-light`, `vim-power`, and `fullscreen-mouse`.
  - Rolling `0600` backups (last 10), cross-preset preservation of original user values, and field-level `rollback` that respects post-preset manual edits unless `--force` is passed.
- **Module 4 — Verifiable Task Continuity (`skills/agy-task/`)**:
  - Repository-level or global `/agy-task` workflow (`status`, `list`, `adopt`, `start`, `progress`, `correct`, `state`, `restore`, `prepare`, `record`, `finish`).
  - Optimistic locking (`expectedTaskId`, `expectedRev`), single-owner lease guards, requirement revision invalidation (`reqRev` on `correct`), Git `HEAD` & declared `scope` boundary checks, and SHA-256 test ticket/evidence gating against stale or unrun checks.
- **Documentation, Visuals & CI**:
  - Dual-theme architecture diagrams (`assets/architecture-dark.svg`, `assets/architecture-light.svg`), terminal showcase (`assets/hero-demo.svg`), bilingual READMEs (`README.md`, `README.zh-CN.md`), `THIRD_PARTY_NOTICES.md`, `SECURITY.md`, `CONTRIBUTING.md`, `llms.txt`, and Linux/macOS CI workflow.
