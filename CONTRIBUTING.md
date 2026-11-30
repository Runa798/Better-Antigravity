# Contributing to Better Antigravity

Thank you for helping improve **Better Antigravity**!

## Development Environment

- **Python**: `3.10+` using the Python standard library only (`dependencies = []` in `pyproject.toml`). Do not introduce external PyPI runtime dependencies.
- **Node.js**: `20+` (for running and verifying `statusline/statusline.js`).
- **Git & POSIX Shell**: Tested on Linux, macOS, and WSL (`ubuntu-latest` and `macos-latest` in CI).

## Running Tests Safely

All tests must run inside isolated temporary directories (`tempfile.TemporaryDirectory`) with synthetic fixtures. Never read from or mutate a developer's real `~/.gemini/`, `~/.agy-powerline/`, `~/.local/bin/`, or shell rc files during tests.

Run the full test suite from the repository root:

```bash
python3 -B -m unittest discover -s tests -p "test_*.py" -v
```

Run the private-imprint release check individually:

```bash
python3 -B -m unittest tests/test_zero_private_imprints.py -v
```

You can also run an isolated end-to-end install, preset, and uninstall check in a throwaway `$HOME` (matching `.github/workflows/ci.yml`):

```bash
TMP_HOME="$(mktemp -d)"
HOME="$TMP_HOME" XDG_STATE_HOME="$TMP_HOME/.local/state" BETTER_AGY_STATE_ROOT="$TMP_HOME/.local/state/better-agy" ./install.sh </dev/null
HOME="$TMP_HOME" BETTER_AGY_STATE_ROOT="$TMP_HOME/.local/state/better-agy" "$TMP_HOME/.local/bin/better-agy" doctor --json
HOME="$TMP_HOME" BETTER_AGY_STATE_ROOT="$TMP_HOME/.local/state/better-agy" "$TMP_HOME/.local/bin/better-agy" uninstall
rm -rf "$TMP_HOME"
```

## Coding Standards

1. **SPDX License Header**: Add `# SPDX-License-Identifier: AGPL-3.0-or-later` at the top of every new `.py` or `.sh` file.
2. **Upstream MIT File Integrity**: Keep `statusline/statusline.js` aligned with upstream `wassim-azi/agy-powerline` under MIT. If upgrading from upstream, update `THIRD_PARTY_NOTICES.md` accordingly.
3. **Atomic Writes & Safe Permissions**: Write persistent state/config files atomically via temporary files in the target directory with `0600` permissions (and `0700` for state directories), and refuse symlinks where native or state files are mutated.
4. **Zero Private Imprints**: Do not commit personal usernames, hostnames, internal IP addresses, or private local paths (`/Users/<name>`, `/home/<name>`). Use generic examples such as `~/projects/demo-app`, `/path/to/project`, and `dev@example.invalid`.
5. **Documentation Sync**: When adding or changing CLI flags, presets, or task actions, update `README.md`, `README.zh-CN.md`, and `llms.txt` in the same pull request.

## Pull Request Checklist

- [ ] `python3 -B -m unittest discover -s tests -p "test_*.py" -v` passes with zero failures or skipped assertions.
- [ ] New Python code uses standard library modules only and keeps Python 3.10+ compatibility.
- [ ] No real user paths, credentials, or internal host details appear in source, tests, SVGs, or docs.
- [ ] All SVG edits pass `xml.etree.ElementTree.parse` cleanly.

## Contribution Licensing

Better Antigravity is licensed under **GNU AGPL-3.0-or-later** ([`LICENSE`](./LICENSE)). By submitting a pull request, you agree that your contributions will be licensed under `AGPL-3.0-or-later`.
