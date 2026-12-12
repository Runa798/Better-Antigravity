<div align="center">

# Better Antigravity

**The non-intrusive terminal harness & power-user suite for Google Antigravity CLI (`agy`)**

English | [简体中文](./README.zh-CN.md)

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](./LICENSE)
[![CI](https://github.com/Runa798/Better-Antigravity/actions/workflows/ci.yml/badge.svg)](https://github.com/Runa798/Better-Antigravity/actions)
[![Python 3.10+ (Stdlib Only)](https://img.shields.io/badge/Python-3.10%2B%20(Stdlib%20Only)-3776AB.svg)](./pyproject.toml)
[![Node.js 20+](https://img.shields.io/badge/Node.js-20%2B-339933.svg)](./statusline/statusline.js)
[![Platform: Linux | macOS | WSL](https://img.shields.io/badge/Platform-Linux%20%7C%20macOS%20%7C%20WSL-informational.svg)](#30-second-quick-install--zero-residue-uninstall)
[![Target: agy CLI 1.5+](https://img.shields.io/badge/Target-agy%20CLI%201.5%2B-7aa2f7.svg)](#architecture)

<br />

[Why Better Antigravity?](#why-better-antigravity) · [Quick Install](#30-second-quick-install--zero-residue-uninstall) · [Architecture](#architecture) · [Core Pillars](#the-4-core-pillars) · [Cheat Sheet](#30-second-cheat-sheet) · [Security & License](#security-privacy--license)

</div>

<p align="center">
  <img src="./assets/hero-demo.svg" width="100%" alt="Better Antigravity Terminal Demo" />
</p>

Better Antigravity pairs live Powerline telemetry, 4-tier session search and recovery, safe terminal UI presets with field-level rollback, and evidence-gated long-task continuity into a single standard-library Python + Node harness. It leaves the upstream `agy` binary and native session databases completely untouched.

---

## Why Better Antigravity?

| Daily Pain Point | Stock `agy` Experience (Before) | With Better Antigravity (After) |
| --- | --- | --- |
| **Blind Flight on Speed & Quotas** | No live visibility into generation speed, prompt cache efficiency, or how fast you are burning 5h and 7d quota windows. | Two-line 24-bit Powerline statusbar shows 1-step / 10-step throughput (`t/s`), 5-step cache hit ratio (`%`), context bar, Git state, and 5h/7d quota pacing. |
| **Tangled Session History** | Main chats, worktree branches, background subagents, and headless runs are mixed together when you hunt for an old session. | `agyr`, `agyra`, `agyb`, and `agy-sessions` separate sessions into `main`, `branch`, `subagent`, and `headless` across the current repo or all projects. |
| **Wheel-Eating Fullscreen & Manual Tweaks** | Alternate-screen mode swallows terminal scrollback, window resizes wipe history, and hand-editing `settings.json` risks breaking settings. | Four tested UI presets (`inline-scroll`, `readable-light`, `vim-power`, `fullscreen-mouse`) patch only UI keys with automatic backups and field-level rollback. |
| **Long-Task Drift & False Completion** | Multi-turn tasks drop user corrections across sessions, drift outside intended files, or report completion with stale tests. | `/agy-task` enforces optimistic locking (`expectedRev`), requirement revisions (`reqRev`), Git scope checks, and SHA-256 test evidence verification before `finish`. |

---

## 30-Second Quick Install & Zero-Residue Uninstall

Requires **Python 3.10+** (standard library only, zero `pip` packages), **Node.js 20+**, **Git**, and an existing **Google Antigravity CLI (`agy`)** installation on Linux, macOS, or WSL.

### Method A — One-Liner (Recommended)

```bash
curl -fsSL https://raw.githubusercontent.com/Runa798/Better-Antigravity/main/install.sh | bash
```

By default, `install.sh` enables the `inline-scroll` preset and the zero-overhead `agy` shell wrapper. You can opt out of either with `--no-preset` or `--no-shell-wrapper`.

> **Tip:** If `~/.local/bin` was not previously on your `PATH`, reload your shell first (`source ~/.bashrc`, `source ~/.zshrc`, or `export PATH="$HOME/.local/bin:$PATH"`) before running `better-agy doctor` in the same terminal.

### Method B — Git Clone (Inspect First)

```bash
git clone https://github.com/Runa798/Better-Antigravity.git
cd Better-Antigravity
python3 install.py install --preset inline-scroll --with-shell-wrapper
```

Want statusline + session resume tools only without touching UI presets or your shell rc file? Run `python3 install.py install` with no flags. Upgrading from an earlier `agy-kit` checkout? Add `--adopt-legacy` to safely replace legacy wrapper links and clean old `agy-resume-filter` shell aliases.

### Method C — Ask `agy` to Install It for You

Paste this prompt directly into `agy`:

```text
Read https://raw.githubusercontent.com/Runa798/Better-Antigravity/main/llms.txt (or ./llms.txt if cloned locally). Install Better Antigravity with the inline-scroll preset and shell wrapper, then run `better-agy doctor` and report the health-check result.
```

### 1-Command Health Check & 1-Command Clean Uninstall

```bash
# Verify statusline files, settings.json hook, ~/.local/bin symlinks, skills, permissions, and runtime versions
better-agy doctor          # add --json for structured output with top-level "complete": true|false

# Remove symlinks (including repo task links), shell wrapper block, deployed statusline files, restore settings.json & original files, and clean state
better-agy uninstall       # optional: --keep-presets (leave UI keys) or --keep-state (retain manual session category tags)
```

Uninstallation reads `~/.local/state/better-agy/install-manifest.json` and `preset-state.json` to restore your pre-install `statusLine`, `pickerGrouping`, `trustedWorkspaces`, preset fields, and any pre-existing `.agy-powerline` files **at the key and file level**, then removes state manifests, backups, empty state directories, and any installer-created bootstrap checkout for zero residue. Pass `--keep-presets` to leave UI preset keys in place, or `--keep-state` to retain `~/.local/state/better-agy` (including manual session category overrides). Any unrelated `settings.json` keys you edited after installing (`model`, permissions, other workspaces, or a third-party `statusLine`) stay intact.

---

## Architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="./assets/architecture-light.svg" />
    <img src="./assets/architecture-dark.svg" width="100%" alt="Better Antigravity 3-Tier Non-Intrusive Architecture" />
  </picture>
</p>

1. **Local Read-Only State**: Native SQLite conversation databases (`conversations/<id>.db`, `conversation_summaries.db`), `history.jsonl`, and `annotations/*.pbtxt` are opened strictly read-only (`mode=ro`). Custom overrides, backups, and manifests live inside `~/.local/state/better-agy` (`0700`).
2. **Better Antigravity (4 Pillars)**: Modular stdlib Python + Node tools managed through one CLI (`better-agy`), with zero third-party Python dependencies and zero network telemetry.
3. **Official `agy` CLI**: Invokes `agy --conversation <id>` directly, attaches the `statusLine` command hook, patches only safe UI keys in `settings.json`, and links native skills without modifying a single byte of the `agy` binary.

---

## The 4 Core Pillars

### 1. Live Telemetry Statusline (`statusline/`)

Combines upstream [`wassim-azi/agy-powerline`](https://github.com/wassim-azi/agy-powerline) `v2.0.1` (`statusline/statusline.js`, MIT) with `statusline/metrics.py`, a pure-Python protobuf decoder that inspects the active conversation's SQLite database read-only.

- **Real-time token speed**: Computes latest 1-step and 10-step weighted generation speed (`t/s`), automatically falling back to full step time when buffered single-chunk responses collapse stream timestamps (`< 0.25s`).
- **Prompt cache hit rate**: Calculates 5-step weighted cache read ratio (`%`) with context-window fallback.
- **Full Powerline visibility**: Renders model name, throughput, cache hit rate, context window progress bar, Git branch & dirty count, and 5h/7d quota bars with reset countdown and pacing.
- **Portable template workflow**: `statusline/statusline.config.json` keeps a portable command placeholder and auto-adapts language (`--lang en|zh-CN|auto`) during install. After tweaking your bar locally, run `better-agy sync-config` to normalize the built-in `metrics.py` path back into the repository template (it only replaces the built-in `metrics.py` path with a generic placeholder; review any custom `exec` commands you added before committing to a public repository).

---

### 2. 4-Tier Session Resume & Inspector (`resume/` & `skills/agy-sessions/`)

Every native session is classified into **`main`**, **`branch`**, **`subagent`**, or **`headless`** using `conversation_summaries.db`, `history.jsonl`, worktree path signals, and `annotations/*.pbtxt` — without mutating native storage.

| Command | Scope & Default Filter | Use Case |
| --- | --- | --- |
| `agyr` | Current repo · `main` | Jump straight back into your primary interactive conversation |
| `agyra` | All projects · `all` | Search across every workspace and session category |
| `agyb` | Current repo · `branch` | Resume worktree or forked branch sessions |
| `agy-sessions` | Query / inspect / tag | Scriptable CLI & agent skill (`list`, `show`, `tag`, `pick`) |

**Interactive TUI Controls** (auto-switches between English and Simplified Chinese via `BETTER_AGY_LANG` / `LC_ALL` / `LANG`):

- Type any characters to filter by title, preview, workspace URI, agent name, first prompt, or ID prefix
- `Up/Down` / `PgUp/PgDn`: navigate rows (`Esc` clears active search first, then cancels)
- `Tab` / `Shift+Tab`: cycle session types (`main` -> `branch` -> `subagent` -> `headless` -> `all`)
- `Ctrl+P`: toggle between current project and all projects
- `F2` (or `Ctrl+B`): toggle a session between `main` and `branch` in isolated `session-type-overrides.json`
- `Enter`: launch `agy --conversation <id>` (override binary with `BETTER_AGY_BIN`)

**Zero-Overhead Shell Wrapper (`--with-shell-wrapper`)**: Normal `agy` invocations pass straight to `command agy` with 0ms Python startup cost. Only interactive `agy resume`, `agy -r`, or `agy --resume` without an explicit session ID routes to the 4-tier picker; pass `--native` to bypass directly to stock `agy`.

---

### 3. Safe Preset Profiles & Field-Level Rollback (`presets/`)

Presets only touch tested terminal interaction and visual keys in `settings.json` — **never** `model`, `orchestrator` (unless you explicitly pass `--planner` / `--executor`), `toolPermission`, `permissions`, `trustedWorkspaces`, `gcp`, `customModelsConfig`, `mcpServers`, or `hooks`.

| Preset | Profile Summary | Keys Patched in `settings.json` |
| --- | --- | --- |
| `inline-scroll` | **Default Recommended** — keep native scrollback & send queued messages immediately | `altScreenMode: "never"`, `clearScrollbackOnResize: false`, `pickerGrouping: "grouped"`, `queuedMessages: "send-immediately"`, `notifications: true` |
| `readable-light` | High-contrast colorblind-friendly light scheme with slow pulse (`--sync-statusline-theme` sets `colorblind-light` bar) | All 5 `inline-scroll` keys + `colorScheme: "colorblind-friendly light"`, `runningLightSpeed: "slow"` |
| `vim-power` | Modal editing starting in insert mode while keeping native scrollback | `altScreenMode: "never"`, `clearScrollbackOnResize: false`, `pickerGrouping: "grouped"`, `editorMode: "vim"`, `vimInsertFirst: true`, `queuedMessages: "send-immediately"` |
| `fullscreen-mouse` | Full-screen alternate buffer with automatic mouse copy-on-select | `altScreenMode: "always"`, `copyOnSelect: true`, `pickerGrouping: "grouped"`, `notifications: true` |

```bash
better-agy preset list                                    # List all 4 presets and keys
better-agy preset show vim-power                          # Preview diff against your settings.json
better-agy preset apply readable-light --sync-statusline-theme --dry-run
better-agy preset apply readable-light --sync-statusline-theme
better-agy preset rollback                                # Restore original values (skips keys you manually edited later)
better-agy preset rollback --force                        # Force-restore all preset keys to pre-preset values
```

Before every `apply`, Better Antigravity verifies `settings.json` is not a symlink, writes a timestamped `0600` backup (retaining the latest 10), and preserves your **pre-preset** original values even if you switch across multiple presets in sequence.

---

### 4. Verifiable Task Continuity (`skills/agy-task/`)

Designed for multi-step repository work where resuming cleanly and proving tests actually ran matters:

```bash
better-agy task enable /path/to/repo     # Symlinks .agents/skills/agy-task into your Git worktree
better-agy task disable /path/to/repo    # Removes the symlink (leaves .agents/active-commitments.json readable)
better-agy task run status               # Inspect current task state & check freshness
```

(You can also enable the skill globally during install with `--global-task-skill`.)

- **Optimistic locking & single-owner guard**: Guarded writes (`progress`, `correct`, `state`, `restore`, `prepare`, `record`, `finish`) require `expectedTaskId`, `expectedRev`, and `owner`, preventing silent overwrites across concurrent sessions.
- **Requirement revision invalidation**: Calling `correct` appends an entry to `correctionHistory` and increments `reqRev` (marking earlier check runs `stale` with `requirement_revised`); passing `verbatimUserMust` updates the active requirement list in full, so include any prior rules that should stay in effect.
- **Git scope & baseline checks**: Tracks Git `HEAD` and modified paths against declared `scope`, blocking `finish` if out-of-scope edits (`out_of_scope`) or baseline drift (`head_changed`) occur.
- **SHA-256 ticketed test gating**: `prepare` issues a single-use `ticketId` -> you run the real command (`pytest`, `unittest`, etc.) -> `record` binds SHA-256 hashes of inputs, logs, and receipt -> `finish` refuses completion whenever any required check is missing, failed, blocked, or `stale` (`input_drift_after_record`).

---

## 30-Second Cheat Sheet

| Task | Command |
| --- | --- |
| Install with recommended defaults | `python3 install.py install --preset inline-scroll --with-shell-wrapper` |
| Run health check (human / JSON) | `better-agy doctor` / `better-agy doctor --json` |
| Resume current repo `main` session | `agyr` |
| Resume across all repos & types | `agyra` |
| Resume current repo `branch` session | `agyb` |
| Query or override session type | `agy-sessions list --current --json` / `agy-sessions tag <id> branch` |
| Bypass shell wrapper to stock `agy` | `agy resume --native` |
| Preview & apply a UI preset | `better-agy preset show vim-power` / `better-agy preset apply vim-power` |
| Roll back preset changes | `better-agy preset rollback` |
| Sync local statusline edits to repo | `better-agy sync-config` |
| Enable `/agy-task` in a Git repo | `better-agy task enable .` |
| Zero-residue uninstall & restore | `better-agy uninstall` (optional `--keep-presets`, `--keep-state`) |

---

## Security, Privacy & License

- **100% Local & Read-Only**: Native `agy` databases are accessed strictly via SQLite `mode=ro`. Runtime components issue **zero** outbound network requests, collect **zero** telemetry, and never read `antigravity-oauth-token` or account credentials. State directories use `0700` permissions (`~/.local/state/better-agy`, override via `BETTER_AGY_STATE_ROOT` or `--state-root`) and state/backup files use `0600`. See [`SECURITY.md`](./SECURITY.md) for the full data-flow policy.
- **License**: **GNU AGPL-3.0-or-later** ([`LICENSE`](./LICENSE)).
- **Third-Party Attribution**: `statusline/statusline.js` is derived from [`wassim-azi/agy-powerline`](https://github.com/wassim-azi/agy-powerline) `v2.0.1` under the **MIT License** (with a local compatibility patch for Antigravity CLI `v1.5.30+` auto-compaction context-window accounting). See [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md).
- **Disclaimer**: Better Antigravity is an independent, unofficial community project built specifically for the **terminal `agy` CLI** (distinct from desktop IDE extensions or binary patchers). It is not affiliated with, sponsored by, or endorsed by Google.
