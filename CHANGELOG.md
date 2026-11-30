# Changelog

All notable changes to **Better Antigravity** are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/).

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
