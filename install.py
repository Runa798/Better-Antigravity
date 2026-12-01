#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unified installer, health checker, preset manager, task bridge, and uninstaller for Better Antigravity."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any
import uuid

def _norm_abs(path: str | Path) -> Path:
    return Path(os.path.normpath(os.path.abspath(os.path.expanduser(str(path)))))


REPO_ROOT = (
    Path(__file__).resolve().parent
    if Path(__file__).is_symlink()
    else _norm_abs(Path(__file__).parent)
)
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from presets import (  # noqa: E402
    PRESETS,
    PresetError,
    apply_preset,
    build_preset_patch,
    build_tracked_patch,
    clear_statusline_theme_backup,
    default_state_root,
    get_preset_state,
    get_setting_value,
    list_presets,
    rollback_preset,
    show_preset,
)

VERSION = "1.0.1"
WRAPPERS = ("better-agy", "agyr", "agyra", "agyb", "agy-sessions")
LEGACY_ADOPTABLE_BINS = frozenset({"agyr", "agyra", "agyb", "agy-sessions"})
BLOCK_START = "# >>> better-antigravity >>>"
BLOCK_END = "# <<< better-antigravity <<<"
LEGACY_BLOCK_START = "# >>> agy-resume-filter >>>"
LEGACY_BLOCK_END = "# <<< agy-resume-filter <<<"
MANIFEST_SCHEMA = "better-agy-install-manifest/v1"
DEPLOYED_FILES = ("statusline.js", "metrics.py", "install.json", "statusline.config.json")
FILE_MODES = {
    "statusline.js": 0o755,
    "metrics.py": 0o755,
    "install.json": 0o644,
    "statusline.config.json": 0o600,
}
OWNED_LINK_TARGETS = frozenset(
    {
        *((REPO_ROOT / "resume/bin" / name).resolve() for name in WRAPPERS),
        (REPO_ROOT / "skills/agy-sessions").resolve(),
        (REPO_ROOT / "skills/agy-task").resolve(),
    }
)


def _is_git_checkout() -> bool:
    return (REPO_ROOT / ".git").exists()


def _is_executable_cmd(cmd: str) -> bool:
    if not cmd:
        return False
    if os.path.sep in cmd or (os.path.altsep and os.path.altsep in cmd):
        return os.path.isfile(cmd) and os.access(cmd, os.X_OK)
    return shutil.which(cmd) is not None


def regular_path(path: Path) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"expected a regular file, refusing collision: {path}")


def directory_path(path: Path) -> None:
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise ValueError(f"expected a non-symlink directory, refusing collision: {path}")


def check_parents(path: Path) -> None:
    for parent in path.parents:
        if (parent.exists() or parent.is_symlink()) and not parent.is_dir():
            raise ValueError(f"parent directory collision: {parent}")


def _symlink_resolved_target(target: Path) -> Path:
    raw = Path(os.readlink(target))
    joined = raw if raw.is_absolute() else (target.parent / raw)
    return joined.resolve(strict=False)


def _is_owned_asset_target(resolved: Path) -> bool:
    return resolved in OWNED_LINK_TARGETS


def _is_repo_symlink(target: Path) -> bool:
    if not target.is_symlink():
        return False
    try:
        return _is_owned_asset_target(_symlink_resolved_target(target))
    except OSError:
        return False


def _has_python_shebang(first_line: str) -> bool:
    if not first_line.startswith("#!"):
        return False
    raw = first_line[2:].strip()
    if not raw:
        return False
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()
    if not tokens:
        return False
    exe = Path(tokens[0]).name.lower()
    if exe == "env":
        for tok in tokens[1:]:
            if tok.startswith("-") or "=" in tok:
                continue
            exe = Path(tok).name.lower()
            break
        else:
            return False
    return exe.startswith(("python", "pypy"))


def _looks_like_own_console_script_text(path: Path) -> bool:
    if path.name != "better-agy":
        return False
    target = path
    if path.is_symlink():
        try:
            resolved = _symlink_resolved_target(path)
        except OSError:
            return False
        if _is_owned_asset_target(resolved):
            return False
        if resolved.name != "better-agy" or resolved.parent.name != "bin" or not resolved.is_file():
            return False
        target = resolved
    elif not path.is_file():
        return False
    try:
        if target.stat().st_size >= 16384:
            return False
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    first_line = text.splitlines()[0] if text else ""
    if not _has_python_shebang(first_line):
        return False
    has_direct_main = (
        "from install import main" in text
        and ("sys.exit(main())" in text or "raise SystemExit(main())" in text)
    )
    has_importlib_entry = (
        ("better_antigravity" in text or "better-antigravity-cli" in text)
        and any(mod in text for mod in ("importlib", "pkg_resources"))
        and any(call in text for call in ("load_entry_point", "entry_points", "distribution("))
    )
    return has_direct_main or has_importlib_entry


def _is_own_console_script(path: Path) -> bool:
    return _looks_like_own_console_script_text(path) and os.access(path, os.X_OK)


_MODERN_CHECKOUT_MARKERS = ("BETTER_AGY_", "Better Antigravity", "better-antigravity")


def _has_legacy_agy_kit_markers(legacy_root: Path) -> bool:
    install_py = legacy_root / "install.py"
    if install_py.exists():
        if install_py.is_symlink() or not install_py.is_file():
            return False
        try:
            if install_py.stat().st_size > 262144:
                return False
            text = install_py.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        if any(marker in text for marker in _MODERN_CHECKOUT_MARKERS):
            return False
        if LEGACY_BLOCK_START not in text:
            return False
        return any(sig in text for sig in ("agy-kit", "AGY-POWERLINE", "AGY_POWERLINE", ".agy-kit-"))

    filter_py = legacy_root / "resume/agy_session_filter.py"
    if filter_py.exists() and not filter_py.is_symlink() and filter_py.is_file():
        try:
            if filter_py.stat().st_size > 262144:
                return False
            text = filter_py.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        if any(marker in text for marker in _MODERN_CHECKOUT_MARKERS):
            return False
        return "AGY_SESSION_FILTER_ENTRY" in text and ("agy-ccs" in text or "agy-sessions" in text)
    return False


def _is_legacy_agy_kit_symlink(target: Path, *, expected_source: Path | None = None) -> bool:
    if not target.is_symlink():
        return False
    try:
        resolved = _symlink_resolved_target(target)
    except OSError:
        return False

    is_bin_target = target.name in LEGACY_ADOPTABLE_BINS and (
        expected_source is None or expected_source.parent.name == "bin"
    )
    is_skill_target = (
        target.name == "agy-sessions"
        and target.parent.name == "skills"
        and target.parent.parent.name == "config"
        and target.parent.parent.parent.name == ".gemini"
        and (expected_source is None or expected_source.parent.name == "skills")
    )

    legacy_root: Path | None = None
    if (
        is_bin_target
        and resolved.is_file()
        and resolved.name == target.name
        and resolved.parent.name == "bin"
        and resolved.parent.parent.name == "resume"
    ):
        legacy_root = resolved.parent.parent.parent
    elif (
        is_skill_target
        and resolved.is_dir()
        and resolved.name == "agy-sessions"
        and resolved.parent.name == "skills"
    ):
        legacy_root = resolved.parent.parent

    if legacy_root is None:
        return False
    return _has_legacy_agy_kit_markers(legacy_root)


def _validate_link_target(
    target: Path,
    *,
    expected_source: Path | None = None,
    manifest_links: set[str] | None = None,
    adopt_legacy: bool = False,
) -> None:
    if target.name == "better-agy" and _looks_like_own_console_script_text(target):
        return
    if target.exists() and not target.is_symlink():
        raise ValueError(f"symlink collision: {target}")
    if target.is_symlink():
        resolved = _symlink_resolved_target(target)
        if expected_source is not None:
            if resolved == expected_source.resolve():
                return
            if manifest_links is not None and str(target) in manifest_links and _is_owned_asset_target(resolved):
                return
            if _is_legacy_agy_kit_symlink(target, expected_source=expected_source):
                if adopt_legacy:
                    return
                raise ValueError(
                    f"symlink collision pointing outside repository: {target} "
                    "(if upgrading from legacy agy-kit, pass --adopt-legacy to safely take over legacy symlinks)"
                )
            raise ValueError(f"symlink collision pointing outside repository: {target}")
        if not _is_owned_asset_target(resolved):
            if _is_legacy_agy_kit_symlink(target):
                if adopt_legacy:
                    return
                raise ValueError(
                    f"symlink collision pointing outside repository: {target} "
                    "(if upgrading from legacy agy-kit, pass --adopt-legacy to safely take over legacy symlinks)"
                )
            raise ValueError(f"symlink collision pointing outside repository: {target}")


def read_object(path: Path) -> dict[str, Any]:
    regular_path(path)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"JSON must be an object: {path}")
    return value


def json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def atomic_write(path: Path, body: bytes, mode: int) -> None:
    regular_path(path)
    if path.exists() and path.read_bytes() == body and stat.S_IMODE(path.stat().st_mode) == mode:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".better-agy-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.lexists(name):
            os.unlink(name)


def atomic_symlink(
    target: Path,
    source: Path,
    *,
    manifest_links: set[str] | None = None,
    adopt_legacy: bool = False,
) -> None:
    _validate_link_target(
        target,
        expected_source=source,
        manifest_links=manifest_links,
        adopt_legacy=adopt_legacy,
    )
    if target.is_symlink() and _symlink_resolved_target(target) == source.resolve():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".better-agy-{uuid.uuid4().hex}")
    try:
        tmp.symlink_to(source, target_is_directory=source.is_dir())
        os.replace(tmp, target)
    finally:
        if tmp.is_symlink():
            tmp.unlink()


def resolve_language(lang_arg: str) -> str:
    if lang_arg in ("en", "zh-CN"):
        return lang_arg
    raw_env = os.environ.get("BETTER_AGY_LANG", "").strip()
    if raw_env.lower() == "auto":
        raw_env = ""
    env_lang = (
        raw_env
        or os.environ.get("LC_ALL", "").strip()
        or os.environ.get("LANG", "").strip()
    ).lower()
    return "zh-CN" if env_lang.startswith("zh") else "en"


def is_metrics_exec_widget(
    widget: dict[str, Any],
    powerline_dir: Path | None = None,
    python_executable: str | None = None,
) -> bool:
    if widget.get("id") != "exec":
        return False
    cmd = widget.get("cmd")
    if not isinstance(cmd, str):
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    if len(tokens) not in (2, 3):
        return False
    if len(tokens) == 3 and tokens[1] != "-S":
        return False
    exe_name = Path(tokens[0]).name.lower()
    if not (
        exe_name.startswith(("python", "pypy"))
        or (python_executable and tokens[0] == python_executable)
        or (sys.executable and tokens[0] == sys.executable)
    ):
        return False
    script_arg = tokens[-1]
    if script_arg == "~/.agy-powerline/metrics.py":
        return True
    if script_arg.startswith("~") and not script_arg.startswith("~/"):
        return False
    if powerline_dir is not None:
        expected = powerline_dir / "metrics.py"
        if _norm_abs(script_arg) == _norm_abs(expected):
            return True
        try:
            candidate = Path(script_arg).expanduser() if script_arg.startswith("~/") else Path(script_arg)
            return candidate.resolve() == expected.resolve()
        except (OSError, RuntimeError):
            return False
    return False


def render_config(
    config: dict[str, Any],
    powerline_dir: Path,
    *,
    language: str | None = None,
    theme_override: str | None = None,
    python_executable: str | None = None,
) -> dict[str, Any]:
    rendered = json.loads(json.dumps(config))
    widgets = rendered.get("widgets", [])
    if not isinstance(widgets, list):
        raise ValueError("statusline widgets must be a list")
    py_bin = python_executable or (
        str(Path(sys.executable).absolute())
        if sys.executable
        else (shutil.which("python3") or "python3")
    )
    metrics_target = shlex.quote(str(powerline_dir / "metrics.py"))
    for widget in widgets:
        if isinstance(widget, dict) and is_metrics_exec_widget(widget, powerline_dir, py_bin):
            widget["cmd"] = f"{shlex.quote(py_bin)} -S {metrics_target}"
    if language is not None:
        rendered["language"] = language
    if theme_override is not None:
        rendered["theme"] = theme_override
    return rendered


def normalize_template_config(config: dict[str, Any], powerline_dir: Path | None = None) -> dict[str, Any]:
    normalized = json.loads(json.dumps(config))
    widgets = normalized.get("widgets", [])
    if not isinstance(widgets, list):
        raise ValueError("statusline widgets must be a list")
    for widget in widgets:
        if isinstance(widget, dict) and is_metrics_exec_widget(widget, powerline_dir):
            widget["cmd"] = "python3 -S ~/.agy-powerline/metrics.py"
    return normalized


def build_install_meta(existing_path: Path | None = None) -> dict[str, Any]:
    node_bin = shutil.which("node") or "/usr/bin/node"
    platform_name = sys.platform
    installed_at = (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    if existing_path is not None and existing_path.is_file() and not existing_path.is_symlink():
        try:
            current = read_object(existing_path)
            if (
                current.get("version") == VERSION
                and current.get("node") == node_bin
                and current.get("platform") == platform_name
                and isinstance(current.get("installedAt"), str)
                and current["installedAt"]
            ):
                installed_at = current["installedAt"]
        except ValueError:
            pass
    return {
        "version": VERSION,
        "node": node_bin,
        "platform": platform_name,
        "installedAt": installed_at,
    }


def settings_command(powerline_dir: Path, gemini_home: Path, *, debug_payload: bool = False) -> str:
    env_bin = shlex.quote(shutil.which("env") or "/usr/bin/env")
    node_bin = shlex.quote(shutil.which("node") or "/usr/bin/node")
    script = shlex.quote(str(powerline_dir / "statusline.js"))
    parts = [env_bin]
    if debug_payload:
        parts.append("'AGY_POWERLINE_DEBUG=1'")
    if powerline_dir.resolve() != (Path.home() / ".agy-powerline").resolve():
        parts.append(shlex.quote(f"AGY_POWERLINE_HOME={powerline_dir}"))
    if gemini_home.resolve() != Path.home().resolve():
        parts.append(shlex.quote(f"BETTER_AGY_GEMINI_HOME={gemini_home}"))
    parts.extend([node_bin, script])
    return " ".join(parts)


def shell_wrapper_block(local_bin: Path) -> str:
    quoted_bin = shlex.quote(str(local_bin))
    return "\n".join(
        [
            BLOCK_START,
            f"_bagy_bin={quoted_bin}",
            'case ":${PATH:-}:" in',
            '  *:"$_bagy_bin":*) ;;',
            '  *) export PATH="$_bagy_bin${PATH:+:$PATH}" ;;',
            "esac",
            "unset _bagy_bin",
            "agy() {",
            '  case "${1:-}" in',
            "    resume)",
            "      if command -v agy-sessions >/dev/null 2>&1; then",
            '        agy-sessions intercept-exec -- "$@"',
            "        return $?",
            "      fi",
            "      ;;",
            "  esac",
            "  local _bagy_arg",
            '  for _bagy_arg in "$@"; do',
            '    case "$_bagy_arg" in',
            "      --) break ;;",
            "      -r|--resume|--native)",
            "        if command -v agy-sessions >/dev/null 2>&1; then",
            '          agy-sessions intercept-exec -- "$@"',
            "          return $?",
            "        fi",
            "        ;;",
            "    esac",
            "  done",
            '  command agy "$@"',
            "}",
            BLOCK_END,
        ]
    )


_BLOCK_PATTERN = re.compile(
    r"(?m)^" + re.escape(BLOCK_START) + r"\r?\n.*?^" + re.escape(BLOCK_END) + r"(?:\r?\n|$)",
    re.S,
)
_LEGACY_BLOCK_PATTERN = re.compile(
    r"(?m)^" + re.escape(LEGACY_BLOCK_START) + r"\r?\n.*?^" + re.escape(LEGACY_BLOCK_END) + r"(?:\r?\n|$)",
    re.S,
)


def _primary_rc_path(ns: argparse.Namespace) -> Path:
    shell_name = Path(os.environ.get("SHELL", "")).name.lower()
    return ns.zshrc if "zsh" in shell_name else ns.bashrc


def _check_no_conflicting_alias(path: Path, content: str) -> None:
    stripped = _BLOCK_PATTERN.sub("", content)
    if re.search(r"(?m)^\s*alias\s+agy=", stripped):
        raise ValueError(
            f"existing 'alias agy=...' found in {path}; use --no-shell-wrapper "
            "(standalone agyr/agyra/agyb still work) or remove the alias first"
        )
    if re.search(r"(?m)^\s*(?:function\s+agy\b|agy\s*\(\s*\))", stripped):
        raise ValueError(
            f"existing 'agy' shell function found in {path}; use --no-shell-wrapper "
            "(standalone agyr/agyra/agyb still work) or remove it first"
        )


def _strip_legacy_rc_block(path: Path, content: str) -> tuple[str, bool]:
    matches = list(_LEGACY_BLOCK_PATTERN.finditer(content))
    if content.count(LEGACY_BLOCK_START) != len(matches) or content.count(LEGACY_BLOCK_END) != len(matches):
        raise ValueError(f"incomplete legacy agy-resume-filter block: {path}")
    if not matches:
        return content, False
    return _LEGACY_BLOCK_PATTERN.sub("", content), True


def remove_legacy_rc_block(path: Path) -> str | None:
    cleaned, removed = _strip_legacy_rc_block(path, path.read_bytes().decode("utf-8"))
    return cleaned if removed else None


def inspect_rc_block(path: Path) -> tuple[bool, bool]:
    """Return (has_valid_block, single_block) or raise ValueError if incomplete."""
    content = path.read_bytes().decode("utf-8")
    matches = list(_BLOCK_PATTERN.finditer(content))
    if content.count(BLOCK_START) != len(matches) or content.count(BLOCK_END) != len(matches):
        raise ValueError(f"incomplete better-antigravity block: {path}")
    return bool(matches), len(matches) == 1


def upsert_rc_block(path: Path, block: str, *, adopt_legacy: bool = False) -> str:
    content = path.read_bytes().decode("utf-8")
    if adopt_legacy:
        content, _ = _strip_legacy_rc_block(path, content)
    matches = list(_BLOCK_PATTERN.finditer(content))
    if content.count(BLOCK_START) != len(matches) or content.count(BLOCK_END) != len(matches):
        raise ValueError(f"incomplete better-antigravity block: {path}")
    _check_no_conflicting_alias(path, content)
    eol = "\r\n" if "\r\n" in content else "\n"
    # Keep the managed bash/zsh block strictly LF-delimited so `case ... in`
    # never ends with CR on CRLF rc files while preserving surrounding CRLF.
    block_lf = block.replace("\r\n", "\n").rstrip("\n")
    if matches:
        first = True

        def replace(_match: re.Match[str]) -> str:
            nonlocal first
            if first:
                first = False
                return block_lf + "\n"
            return ""

        return _BLOCK_PATTERN.sub(replace, content)
    sep = "" if not content or content.endswith("\n") else eol
    return content + sep + block_lf + "\n"


def remove_rc_block(path: Path) -> str | None:
    content = path.read_bytes().decode("utf-8")
    matches = list(_BLOCK_PATTERN.finditer(content))
    if content.count(BLOCK_START) != len(matches) or content.count(BLOCK_END) != len(matches):
        raise ValueError(f"incomplete better-antigravity block: {path}")
    if not matches:
        return None
    return _BLOCK_PATTERN.sub("", content)


def resolve_paths(ns: argparse.Namespace) -> None:
    raw_gemini = getattr(ns, "gemini_home", None)
    env_gh = os.environ.get("BETTER_AGY_GEMINI_HOME", "").strip()
    gemini_explicit = (raw_gemini is not None) or bool(env_gh)
    if raw_gemini is None:
        raw_gemini = Path(env_gh) if env_gh else Path.home()
    ns.gemini_home = _norm_abs(raw_gemini)
    ns._gemini_explicit = gemini_explicit

    env_zdotdir = os.environ.get("ZDOTDIR", "").strip()
    default_zshrc = (_norm_abs(env_zdotdir) / ".zshrc") if env_zdotdir else (ns.gemini_home / ".zshrc")

    defaults = {
        "powerline_dir": ns.gemini_home / ".agy-powerline",
        "local_bin": ns.gemini_home / ".local/bin",
        "bashrc": ns.gemini_home / ".bashrc",
        "zshrc": default_zshrc,
    }
    for attr, default_path in defaults.items():
        val = getattr(ns, attr, None)
        setattr(ns, f"_explicit_{attr}", val is not None)
        setattr(ns, attr, _norm_abs(val) if val is not None else default_path)
    ns._powerline_explicit = ns._explicit_powerline_dir
    ns._local_bin_explicit = ns._explicit_local_bin
    ns._zshrc_explicit = ns._explicit_zshrc

    raw_state = getattr(ns, "state_root", None)
    setattr(ns, "_explicit_state_root", raw_state is not None)
    if raw_state is not None:
        ns.state_root = _norm_abs(raw_state)
    else:
        ns.state_root = default_state_root(ns.gemini_home if gemini_explicit else None)


def _settings_path(ns: argparse.Namespace) -> Path:
    return ns.gemini_home / ".gemini/antigravity-cli/settings.json"


def _skill_links(ns: argparse.Namespace, *, include_task: bool = False) -> dict[Path, Path]:
    links = {ns.local_bin / name: REPO_ROOT / "resume/bin" / name for name in WRAPPERS}
    links[ns.gemini_home / ".gemini/config/skills/agy-sessions"] = REPO_ROOT / "skills/agy-sessions"
    if include_task:
        links[ns.gemini_home / ".gemini/config/skills/agy-task"] = REPO_ROOT / "skills/agy-task"
    return links


def _read_validated_manifest(state_root: Path, settings_file: Path | None) -> dict[str, Any] | None:
    manifest_path = state_root / "install-manifest.json"
    regular_path(manifest_path)
    if not manifest_path.exists():
        return None
    data = read_object(manifest_path)
    if settings_file is not None and "settings_path" in data:
        recorded = data.get("settings_path")
        if not isinstance(recorded, str) or Path(recorded).resolve() != settings_file.resolve():
            raise ValueError(f"install-manifest belongs to different settings_path: {recorded} != {settings_file}")
    return data


def _normalize_task_link_entry(item: Any) -> dict[str, str] | None:
    if isinstance(item, str) and item.strip():
        link = _norm_abs(item)
        if link.name == "agy-task" and link.parent.name == "skills" and link.parent.parent.name == ".agents":
            repo = link.parent.parent.parent
            return {
                "link": str(link),
                "repo": str(repo),
                "repo_realpath": str(repo.resolve()),
            }
        return {"link": str(link), "repo": "", "repo_realpath": ""}
    if isinstance(item, dict) and isinstance(item.get("link"), str) and item["link"].strip():
        link = _norm_abs(item["link"])
        repo_raw = item.get("repo") if isinstance(item.get("repo"), str) else ""
        real_raw = item.get("repo_realpath") if isinstance(item.get("repo_realpath"), str) else ""
        return {
            "link": str(link),
            "repo": str(_norm_abs(repo_raw)) if repo_raw.strip() else "",
            "repo_realpath": real_raw.strip(),
        }
    return None


def _task_link_entry(target: Path, repo: Path) -> dict[str, str]:
    return {
        "link": str(target),
        "repo": str(repo),
        "repo_realpath": str(repo.resolve()),
    }


def _merge_task_entries(*collections: list[Any]) -> list[dict[str, str]]:
    merged: dict[str, dict[str, str]] = {}
    for items in collections:
        if not isinstance(items, list):
            continue
        for raw in items:
            norm = _normalize_task_link_entry(raw)
            if norm is None:
                continue
            prev = merged.get(norm["link"])
            if prev is None or (norm["repo_realpath"] and not prev["repo_realpath"]):
                merged[norm["link"]] = norm
    return list(merged.values())


def _validate_task_entry_for_use(entry: dict[str, str]) -> tuple[bool, Path, Path | None]:
    link = Path(entry["link"])
    repo_raw = entry.get("repo", "")
    real_raw = entry.get("repo_realpath", "")
    if not (
        link.name == "agy-task"
        and link.parent.name == "skills"
        and link.parent.parent.name == ".agents"
    ):
        return False, link, None
    repo_dir = Path(repo_raw) if repo_raw else link.parent.parent.parent
    if repo_dir.is_symlink():
        return False, link, repo_dir
    if real_raw and repo_dir.exists() and repo_dir.resolve() != Path(real_raw):
        return False, link, repo_dir
    try:
        if repo_dir.exists():
            _validate_task_parent_dirs(repo_dir)
    except ValueError:
        return False, link, repo_dir
    return True, link, repo_dir


def _read_task_links(state_root: Path) -> list[dict[str, str]]:
    tl_path = state_root / "task-links.json"
    regular_path(tl_path)
    if not tl_path.exists():
        return []
    try:
        raw = json.loads(tl_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError(f"invalid JSON in {tl_path}: {exc}") from exc
    if not isinstance(raw, list):
        raise ValueError(f"task-links JSON must be a list: {tl_path}")
    entries: dict[str, dict[str, str]] = {}
    for item in raw:
        norm = _normalize_task_link_entry(item)
        if norm is None:
            raise ValueError(f"invalid task-links entry in {tl_path}")
        entries[norm["link"]] = norm
    return list(entries.values())


def _write_task_links(state_root: Path, entries: list[dict[str, str]]) -> None:
    tl_path = state_root / "task-links.json"
    deduped = _merge_task_entries(entries)
    if not deduped:
        if tl_path.exists():
            tl_path.unlink()
        return
    directory_path(state_root)
    state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_root.chmod(0o700)
    atomic_write(tl_path, json_bytes(deduped), 0o600)


def _manifest_powerline_dir(manifest: dict[str, Any] | None) -> Path | None:
    if not isinstance(manifest, dict):
        return None
    raw_pl = manifest.get("powerline_dir")
    if isinstance(raw_pl, str) and raw_pl.strip():
        return _norm_abs(raw_pl)
    entries = manifest.get("deployed_files")
    if isinstance(entries, list):
        for item in entries:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                return _norm_abs(Path(item["path"]).parent)
    return None


def _validate_manifest_powerline_real(manifest: dict[str, Any] | None, powerline_dir: Path, msg: str) -> None:
    if not isinstance(manifest, dict):
        return
    if "powerline_dir_real" in manifest:
        raw = manifest.get("powerline_dir_real")
        if not isinstance(raw, str) or not raw.strip() or Path(os.path.normpath(raw.strip())) != powerline_dir.resolve():
            raise ValueError(msg)
        return
    recorded_pl = _manifest_powerline_dir(manifest)
    if recorded_pl is not None and recorded_pl.resolve() != powerline_dir.resolve():
        raise ValueError(msg)


def _is_matching_workspace_entry(entry: Any, repo_resolved: Path) -> bool:
    if not isinstance(entry, str):
        return False
    raw = entry.strip()
    if not raw or "://" in raw:
        return False
    try:
        cand = Path(raw).expanduser()
        if not cand.is_absolute():
            return False
        return cand.resolve() == repo_resolved
    except (OSError, RuntimeError, ValueError):
        return False


def _manifest_links_set(manifest: dict[str, Any] | None) -> set[str]:
    if not isinstance(manifest, dict):
        return set()
    items = manifest.get("links", [])
    return {item for item in items if isinstance(item, str)} if isinstance(items, list) else set()


def _manifest_deployed_map(manifest: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(manifest, dict):
        return {}
    entries = manifest.get("deployed_files", [])
    result: dict[str, dict[str, Any]] = {}
    if isinstance(entries, list):
        for item in entries:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                result[item["path"]] = item
    return result


def _find_prev_deployed_entry(prev_deployed: dict[str, dict[str, Any]], target: Path) -> dict[str, Any] | None:
    if str(target) in prev_deployed:
        return prev_deployed[str(target)]
    target_resolved = target.resolve()
    for raw_path, entry in prev_deployed.items():
        if Path(raw_path).resolve() == target_resolved:
            return entry
    return None


def _manifest_shells_map(manifest: dict[str, Any] | None) -> dict[Path, bool]:
    if not isinstance(manifest, dict):
        return {}
    entries = manifest.get("shell_files", [])
    result: dict[Path, bool] = {}
    if isinstance(entries, list):
        for item in entries:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                result[Path(item["path"])] = bool(item.get("created_by_installer", False))
            elif isinstance(item, str):
                result[Path(item)] = False
    return result


def _validate_task_parent_dirs(repo: Path) -> None:
    repo_resolved = repo.resolve()
    for rel in (".agents", ".agents/skills"):
        part = repo / rel
        if part.is_symlink():
            raise ValueError(f"refusing symlinked parent directory inside repository: {part}")
        if part.exists():
            if not part.is_dir():
                raise ValueError(f"expected directory inside repository: {part}")
            if not part.resolve().is_relative_to(repo_resolved):
                raise ValueError(f"refusing symlinked parent directory inside repository: {part}")


def _resolve_logical_path_with_dotdots(path: Path) -> Path:
    parts = path.parts
    cur = Path(parts[0]) if path.is_absolute() else Path(os.getcwd())
    start = 1 if path.is_absolute() else 0
    for part in parts[start:]:
        if part == "..":
            cur = cur.resolve().parent
        elif part and part != ".":
            cur = cur / part
    return cur


def _resolve_task_repo(raw_dir: Path) -> Path:
    raw_expanded = raw_dir.expanduser()
    if not raw_expanded.is_absolute():
        raw_expanded = Path(os.getcwd()) / raw_expanded
    directory_path(raw_expanded)
    if not raw_expanded.is_dir():
        raise ValueError(f"target repository directory does not exist: {raw_expanded}")
    proc = subprocess.run(
        ["git", "-C", str(raw_expanded), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise ValueError(f"not a Git repository: {raw_expanded} (run 'git init' first)")
    git_top_resolved = Path(proc.stdout.strip()).resolve()
    logical = _resolve_logical_path_with_dotdots(raw_expanded)
    for cand in (logical, *logical.parents):
        if cand.is_symlink():
            break
        if cand.resolve() == git_top_resolved:
            return cand
    raise ValueError(f"refusing symlinked repository path: {raw_expanded}")


def _find_native_agy(local_bin: Path | None = None) -> str | None:
    env_bin = os.environ.get("BETTER_AGY_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        return shutil.which(env_bin)
    repo_resolved = REPO_ROOT.resolve()
    repo_bin_dir = (REPO_ROOT / "resume/bin").resolve()
    for raw_dir in os.environ.get("PATH", "").split(os.pathsep):
        if not raw_dir:
            continue
        pdir = Path(raw_dir).expanduser()
        try:
            if pdir.resolve() == repo_bin_dir:
                continue
        except OSError:
            continue
        cand = pdir / "agy"
        if cand.is_symlink():
            try:
                if _symlink_resolved_target(cand).is_relative_to(repo_resolved):
                    continue
            except OSError:
                continue
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _check_toolchain(local_bin: Path | None = None) -> dict[str, Any]:
    py_ver = ".".join(str(x) for x in sys.version_info[:3])
    py_ok = sys.version_info >= (3, 10)

    node_path = shutil.which("node") or ("/usr/bin/node" if os.access("/usr/bin/node", os.X_OK) else None)
    node_ver = None
    node_ok = False
    if node_path:
        try:
            proc = subprocess.run([node_path, "-v"], capture_output=True, text=True, timeout=3)
            if proc.returncode == 0:
                node_ver = proc.stdout.strip()
                m = re.match(r"v?(\d+)", node_ver)
                if m and int(m.group(1)) >= 20:
                    node_ok = True
        except (OSError, subprocess.SubprocessError):
            pass

    git_path = shutil.which("git")
    git_ver = None
    git_ok = False
    if git_path:
        try:
            proc = subprocess.run([git_path, "--version"], capture_output=True, text=True, timeout=3)
            if proc.returncode == 0:
                git_ver = proc.stdout.strip()
                git_ok = True
        except (OSError, subprocess.SubprocessError):
            pass

    agy_path = _find_native_agy(local_bin)

    return {
        "python3": {"ok": py_ok, "path": sys.executable, "version": py_ver},
        "node": {"ok": node_ok, "path": node_path, "version": node_ver, "min_major": 20},
        "git": {"ok": git_ok, "path": git_path, "version": git_ver},
        "agy": {"ok": agy_path is not None, "path": agy_path},
        "ok": py_ok and node_ok and git_ok,
    }


def _plan_install(ns: argparse.Namespace):
    directory_path(ns.powerline_dir)
    directory_path(ns.state_root)
    directory_path(ns.local_bin)

    settings_file = _settings_path(ns)
    regular_path(settings_file)
    check_parents(settings_file)

    # Pre-validate existing state files before touching anything on disk.
    existing_manifest = _read_validated_manifest(ns.state_root, settings_file) if ns.state_root.exists() else None
    if not ns.state_root.exists():
        _read_validated_manifest(ns.state_root, settings_file)
    prev_pl = _manifest_powerline_dir(existing_manifest)
    if prev_pl is not None and prev_pl.resolve() != ns.powerline_dir.resolve():
        raise ValueError(
            "powerline_dir differs from existing installation; "
            "run 'better-agy uninstall' before changing --powerline-dir"
        )
    _validate_manifest_powerline_real(
        existing_manifest,
        ns.powerline_dir,
        "powerline_dir differs from existing installation; "
        "run 'better-agy uninstall' before changing --powerline-dir",
    )
    preset_state = get_preset_state(ns.state_root, settings_path=settings_file)
    existing_task_links = _read_task_links(ns.state_root)

    adopt_legacy = bool(getattr(ns, "adopt_legacy", False))
    with_wrapper = bool(getattr(ns, "with_shell_wrapper", False)) and not bool(getattr(ns, "no_shell_wrapper", False))
    include_task = bool(getattr(ns, "global_task_skill", False))
    links = _skill_links(ns, include_task=include_task)

    legacy_symlink_detected = adopt_legacy and any(
        _is_legacy_agy_kit_symlink(target, expected_source=source)
        for target, source in links.items()
    )
    legacy_rc_detected = False
    if adopt_legacy:
        for path in dict.fromkeys((_primary_rc_path(ns), ns.bashrc, ns.zshrc)):
            if path.is_symlink():
                if not with_wrapper and path.is_file():
                    try:
                        symlink_rc_text = path.read_bytes().decode("utf-8", errors="replace")
                    except OSError:
                        symlink_rc_text = ""
                    if LEGACY_BLOCK_START in symlink_rc_text:
                        raise ValueError(
                            f"refusing to modify symlinked shell rc file containing legacy agy-resume-filter block: {path} "
                            "(remove '# >>> agy-resume-filter >>>' from the symlink target and retry)"
                        )
                continue
            if not path.exists():
                continue
            regular_path(path)
            _, found_legacy = _strip_legacy_rc_block(path, path.read_bytes().decode("utf-8"))
            if found_legacy:
                legacy_rc_detected = True
    legacy_takeover = adopt_legacy and (legacy_symlink_detected or legacy_rc_detected)

    orig_backup_dir = ns.state_root / "powerline-original"
    directory_path(orig_backup_dir)

    raw_lang = getattr(ns, "lang", "auto")
    lang = resolve_language(raw_lang)
    explicit_lang = raw_lang if raw_lang in ("en", "zh-CN") else None
    has_synced_theme = bool(
        isinstance(preset_state, dict)
        and isinstance(preset_state.get("statusline_theme_backup"), dict)
        and preset_state["statusline_theme_backup"].get("applied") is not None
    )
    prev_deployed = _manifest_deployed_map(existing_manifest)
    deployed: dict[Path, tuple[bytes, int]] = {}
    deployed_records: list[dict[str, Any]] = []
    original_backups: dict[Path, tuple[bytes, int]] = {}

    for name in DEPLOYED_FILES:
        target = ns.powerline_dir / name
        regular_path(target)
        prev_entry = _find_prev_deployed_entry(prev_deployed, target)
        preserved_custom_config = False
        user_customized_config = False
        if name == "install.json":
            body = json_bytes(build_install_meta(target if target.exists() else None))
        else:
            source = REPO_ROOT / "statusline" / name
            regular_path(source)
            if name == "statusline.config.json":
                keep_disk = False
                if (
                    prev_entry is not None
                    and not getattr(ns, "reset_statusline_config", False)
                    and target.exists()
                ):
                    disk_sha = hashlib.sha256(target.read_bytes()).hexdigest()
                    differs = disk_sha != prev_entry.get("installed_sha256")
                    user_customized_config = bool(prev_entry.get("user_customized_config", False)) or differs
                    keep_disk = (
                        bool(prev_entry.get("preserved_custom_config", False))
                        or has_synced_theme
                        or differs
                    )
                    if keep_disk:
                        cfg = render_config(read_object(target), ns.powerline_dir, language=explicit_lang)
                        preserved_custom_config = True
                elif (
                    legacy_takeover
                    and prev_entry is None
                    and not getattr(ns, "reset_statusline_config", False)
                    and target.exists()
                ):
                    try:
                        cfg = render_config(read_object(target), ns.powerline_dir, language=explicit_lang)
                        keep_disk = True
                        preserved_custom_config = True
                    except ValueError:
                        keep_disk = False
                if not keep_disk:
                    cfg = render_config(read_object(source), ns.powerline_dir, language=lang)
                body = json_bytes(cfg)
            else:
                body = source.read_bytes()
        sha = hashlib.sha256(body).hexdigest()
        deployed[target] = (body, FILE_MODES[name])

        default_backup_name = f"{hashlib.sha256(str(target.resolve()).encode('utf-8')).hexdigest()[:12]}-{name}"
        backup_path = orig_backup_dir / default_backup_name
        regular_path(backup_path)
        if prev_entry is not None:
            had_orig = bool(prev_entry.get("had_original", False))
            backup_name = prev_entry.get("backup_name")
            orig_mode = prev_entry.get("original_mode")
            if had_orig and isinstance(backup_name, str):
                regular_path(orig_backup_dir / backup_name)
        elif backup_path.is_file():
            # Preserve original pre-install backup left behind by an earlier uninstall.
            had_orig = True
            backup_name = default_backup_name
            orig_mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o644
        elif target.exists():
            had_orig = True
            backup_name = default_backup_name
            orig_mode = stat.S_IMODE(target.stat().st_mode)
            check_parents(backup_path)
            original_backups[backup_path] = (target.read_bytes(), 0o600)
        else:
            had_orig = False
            backup_name = None
            orig_mode = None

        record: dict[str, Any] = {
            "path": str(target),
            "name": name,
            "had_original": had_orig,
            "backup_name": backup_name,
            "original_mode": orig_mode,
            "installed_sha256": sha,
        }
        if preserved_custom_config:
            record["preserved_custom_config"] = True
        if user_customized_config:
            record["user_customized_config"] = True
        deployed_records.append(record)

    current_settings = read_object(settings_file) if settings_file.exists() else {}
    desired_settings = dict(current_settings)
    desired_settings["pickerGrouping"] = "grouped"
    desired_settings["statusLine"] = {
        "type": "command",
        "command": settings_command(
            ns.powerline_dir,
            ns.gemini_home,
            debug_payload=bool(getattr(ns, "debug_payload", False)),
        ),
    }
    trusted_workspace: str | None = None
    if _is_git_checkout():
        repo_resolved = REPO_ROOT.resolve()
        trusted = desired_settings.get("trustedWorkspaces")
        preferred_tw = (
            existing_manifest.get("trusted_workspace")
            if isinstance(existing_manifest, dict) and isinstance(existing_manifest.get("trusted_workspace"), str)
            else None
        )
        if trusted is None:
            trusted_workspace = str(REPO_ROOT)
            desired_settings["trustedWorkspaces"] = [trusted_workspace]
        elif isinstance(trusted, list):
            matches = [w for w in trusted if _is_matching_workspace_entry(w, repo_resolved)]
            if matches:
                if preferred_tw and preferred_tw in matches:
                    trusted_workspace = preferred_tw
                elif str(REPO_ROOT) in matches:
                    trusted_workspace = str(REPO_ROOT)
                else:
                    trusted_workspace = matches[0]
            else:
                trusted_workspace = str(REPO_ROOT)
                desired_settings["trustedWorkspaces"] = [*trusted, trusted_workspace]

    task_links = _merge_task_entries(
        existing_task_links,
        existing_manifest.get("task_links", []) if isinstance(existing_manifest, dict) else [],
    )

    enable_task_dir = getattr(ns, "enable_task", None)
    if enable_task_dir is not None:
        task_root = _resolve_task_repo(Path(enable_task_dir))
        _validate_task_parent_dirs(task_root)
        task_link = task_root / ".agents/skills/agy-task"
        links[task_link] = REPO_ROOT / "skills/agy-task"
        task_links = _merge_task_entries(task_links, [_task_link_entry(task_link, task_root)])

    task_link_strs = {entry["link"] for entry in task_links}
    manifest_links = _manifest_links_set(existing_manifest) | task_link_strs
    symlink_plan: dict[Path, Path] = {}
    console_script_path: str | None = None
    for target, source in links.items():
        if not source.exists():
            raise ValueError(f"missing install source: {source}")
        if target.name == "better-agy" and _looks_like_own_console_script_text(target):
            console_script_path = str(target)
            continue
        _validate_link_target(
            target,
            expected_source=source,
            manifest_links=manifest_links,
            adopt_legacy=adopt_legacy,
        )
        symlink_plan[target] = source

    rcs: dict[Path, tuple[str, int, bool]] = {}
    legacy_rc_cleanups: dict[Path, tuple[str, int]] = {}
    prev_shells = _manifest_shells_map(existing_manifest)
    wrapper_text = shell_wrapper_block(ns.local_bin)

    if with_wrapper:
        primary_rc = _primary_rc_path(ns)
        candidates = [primary_rc]
        for extra in (ns.bashrc, ns.zshrc):
            if extra != primary_rc and (extra.exists() or extra.is_symlink()):
                candidates.append(extra)
        for path in candidates:
            regular_path(path)
            if path.exists():
                created = prev_shells.get(path, False)
                rcs[path] = (
                    upsert_rc_block(path, wrapper_text, adopt_legacy=adopt_legacy),
                    stat.S_IMODE(path.stat().st_mode),
                    created,
                )
            else:
                rcs[path] = (wrapper_text + "\n", 0o644, True)
    else:
        if prev_shells:
            for path in prev_shells:
                if path.exists() or path.is_symlink():
                    regular_path(path)
                    inspect_rc_block(path)
        if adopt_legacy:
            for path in dict.fromkeys((_primary_rc_path(ns), ns.bashrc, ns.zshrc)):
                if path.is_symlink() or not path.exists():
                    continue
                regular_path(path)
                cleaned = remove_legacy_rc_block(path)
                if cleaned is not None:
                    legacy_rc_cleanups[path] = (cleaned, stat.S_IMODE(path.stat().st_mode))

    for path in (
        *deployed,
        *original_backups,
        settings_file,
        *symlink_plan,
        *rcs,
        *legacy_rc_cleanups,
        ns.state_root,
    ):
        check_parents(path)

    return (
        deployed,
        deployed_records,
        original_backups,
        settings_file,
        current_settings,
        desired_settings,
        trusted_workspace,
        symlink_plan,
        manifest_links,
        console_script_path,
        task_links,
        rcs,
        legacy_rc_cleanups,
        with_wrapper,
        existing_manifest,
    )


def _inherit_manifest_paths(ns: argparse.Namespace) -> dict[str, Any] | None:
    settings_file = _settings_path(ns)
    manifest = _read_validated_manifest(ns.state_root, settings_file)
    if isinstance(manifest, dict):
        if not getattr(ns, "_explicit_powerline_dir", False):
            recorded_pl = _manifest_powerline_dir(manifest)
            if recorded_pl is not None:
                ns.powerline_dir = recorded_pl
        if not getattr(ns, "_explicit_local_bin", False) and isinstance(manifest.get("local_bin"), str):
            ns.local_bin = _norm_abs(manifest["local_bin"])
    return manifest


def _is_bootstrap_checkout_clean(checkout: Path) -> bool:
    if not (checkout / ".git").exists():
        return False
    proc = subprocess.run(
        ["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if proc.returncode != 0:
        return False
    for raw_line in proc.stdout.splitlines():
        path_part = raw_line[3:].strip() if len(raw_line) > 3 else ""
        if path_part != ".better-agy-bootstrap":
            return False
    rev_proc = subprocess.run(
        ["git", "-C", str(checkout), "rev-list", "--count", "@{u}..HEAD"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if rev_proc.returncode != 0:
        return False
    try:
        if int(rev_proc.stdout.strip() or "0") > 0:
            return False
    except ValueError:
        return False
    for extra_cmd in (
        ["git", "-C", str(checkout), "log", "--branches", "--not", "--remotes", "-n", "1", "--oneline"],
        ["git", "-C", str(checkout), "stash", "list"],
    ):
        extra_proc = subprocess.run(extra_cmd, capture_output=True, text=True, timeout=5)
        if extra_proc.returncode != 0 or extra_proc.stdout.strip():
            return False
    return True


def _check_status(ns: argparse.Namespace) -> dict[str, Any]:
    directory_path(ns.state_root)
    settings_file = _settings_path(ns)
    regular_path(settings_file)
    check_parents(settings_file)

    existing_manifest = _inherit_manifest_paths(ns)
    directory_path(ns.powerline_dir)
    directory_path(ns.local_bin)

    preset_state = get_preset_state(ns.state_root, settings_path=settings_file)
    manifest_links = _manifest_links_set(existing_manifest)
    prev_deployed = _manifest_deployed_map(existing_manifest)

    lang = resolve_language(getattr(ns, "lang", "auto"))
    synced_theme = None
    if isinstance(preset_state, dict):
        tb = preset_state.get("statusline_theme_backup")
        if isinstance(tb, dict) and isinstance(tb.get("applied"), str):
            synced_theme = tb["applied"]

    recorded_py = (
        existing_manifest.get("python_executable")
        if isinstance(existing_manifest, dict) and isinstance(existing_manifest.get("python_executable"), str)
        else None
    )
    recorded_py_ok = _is_executable_cmd(recorded_py) if recorded_py is not None else True

    files_ok: dict[str, dict[str, Any]] = {}
    for name in DEPLOYED_FILES:
        target = ns.powerline_dir / name
        regular_path(target)
        mode = FILE_MODES[name]
        if not target.is_file() or target.is_symlink():
            files_ok[str(target)] = {"ok": False, "reason": "missing"}
            continue
        actual_mode = stat.S_IMODE(target.stat().st_mode)
        mode_ok = actual_mode == mode
        if name == "install.json":
            try:
                meta = read_object(target)
                content_ok = all(k in meta for k in ("version", "node", "platform", "installedAt"))
            except ValueError:
                content_ok = False
        elif name == "statusline.config.json":
            source = REPO_ROOT / "statusline" / name
            regular_path(source)
            src_obj = read_object(source)
            prev_entry = _find_prev_deployed_entry(prev_deployed, target)

            disk_exec_ok = False
            disk_exec_py: str | None = None
            expected_metrics_path = str(ns.powerline_dir / "metrics.py")
            try:
                disk_cfg = read_object(target)
                disk_widgets = disk_cfg.get("widgets", [])
                if isinstance(disk_widgets, list):
                    for w in disk_widgets:
                        if isinstance(w, dict) and is_metrics_exec_widget(w, ns.powerline_dir):
                            tokens = shlex.split(w["cmd"])
                            if (
                                len(tokens) >= 2
                                and _is_executable_cmd(tokens[0])
                                and tokens[-1] == expected_metrics_path
                            ):
                                disk_exec_ok = True
                                disk_exec_py = tokens[0]
                                break
            except ValueError:
                disk_exec_ok = False

            raw_bytes = target.read_bytes()
            if prev_entry and prev_entry.get("preserved_custom_config"):
                cur_sha = hashlib.sha256(raw_bytes).hexdigest()
                content_ok = bool(
                    cur_sha == prev_entry.get("installed_sha256") and disk_exec_ok and recorded_py_ok
                )
            else:
                py_candidates: list[str] = []
                if recorded_py is not None:
                    py_candidates.append(recorded_py)
                if sys.executable:
                    py_candidates.append(str(Path(sys.executable).absolute()))
                else:
                    py_candidates.append(shutil.which("python3") or "python3")
                if existing_manifest is None and disk_exec_py is not None:
                    py_candidates.append(disk_exec_py)
                py_candidates = list(dict.fromkeys(py_candidates))

                candidates: list[bytes] = []
                for py_cand in py_candidates:
                    for cand_lang in dict.fromkeys((lang, "en", "zh-CN")):
                        candidates.append(
                            json_bytes(
                                render_config(
                                    src_obj,
                                    ns.powerline_dir,
                                    language=cand_lang,
                                    python_executable=py_cand,
                                )
                            )
                        )
                        if synced_theme:
                            candidates.append(
                                json_bytes(
                                    render_config(
                                        src_obj,
                                        ns.powerline_dir,
                                        language=cand_lang,
                                        theme_override=synced_theme,
                                        python_executable=py_cand,
                                    )
                                )
                            )
                content_ok = bool(
                    disk_exec_ok
                    and recorded_py_ok
                    and any(
                        hashlib.sha256(raw_bytes).digest() == hashlib.sha256(c).digest()
                        for c in candidates
                    )
                )
        else:
            source = REPO_ROOT / "statusline" / name
            regular_path(source)
            content_ok = hashlib.sha256(target.read_bytes()).digest() == hashlib.sha256(source.read_bytes()).digest()
        files_ok[str(target)] = {
            "ok": bool(content_ok and mode_ok),
            "mode_ok": mode_ok,
            "content_ok": content_ok,
            "expected_mode": oct(mode),
            "actual_mode": oct(actual_mode),
        }

    settings_val = read_object(settings_file) if settings_file.exists() else {}
    debug_payload = (
        True
        if getattr(ns, "debug_payload", False)
        else bool((existing_manifest or {}).get("debug_payload", False))
    )
    expected_sl = {
        "type": "command",
        "command": settings_command(ns.powerline_dir, ns.gemini_home, debug_payload=debug_payload),
    }
    if _is_git_checkout():
        trusted = settings_val.get("trustedWorkspaces")
        if isinstance(trusted, list):
            repo_resolved = REPO_ROOT.resolve()
            matching_tw = [w for w in trusted if _is_matching_workspace_entry(w, repo_resolved)]
            settings_trusted = len(matching_tw) >= 1
        else:
            settings_trusted = "trustedWorkspaces" in settings_val
    else:
        settings_trusted = True

    links = _skill_links(ns, include_task=False)
    link_status: dict[str, bool] = {}
    for target, source in links.items():
        check_parents(target)
        if target.name == "better-agy" and _looks_like_own_console_script_text(target):
            link_status[str(target)] = _is_own_console_script(target)
            continue
        _validate_link_target(target, expected_source=source, manifest_links=manifest_links)
        link_status[str(target)] = target.is_symlink() and _symlink_resolved_target(target) == source.resolve()
    task_global = ns.gemini_home / ".gemini/config/skills/agy-task"
    task_global_ok = task_global.is_symlink() and _symlink_resolved_target(task_global) == (REPO_ROOT / "skills/agy-task").resolve()

    registered_task_entries = _merge_task_entries(
        _read_task_links(ns.state_root),
        existing_manifest.get("task_links", []) if isinstance(existing_manifest, dict) else [],
    )
    task_links_status: dict[str, bool] = {}
    expected_task_src = (REPO_ROOT / "skills/agy-task").resolve()
    for entry in registered_task_entries:
        safe, link, _ = _validate_task_entry_for_use(entry)
        task_links_status[str(link)] = bool(
            safe and link.is_symlink() and _symlink_resolved_target(link) == expected_task_src
        )
    all_task_links_ok = all(task_links_status.values())

    if getattr(ns, "no_shell_wrapper", False):
        wrapper_expected = False
    elif getattr(ns, "with_shell_wrapper", False):
        wrapper_expected = True
    else:
        wrapper_expected = bool((existing_manifest or {}).get("shell_wrapper_enabled", False))

    shells_status: dict[str, str] = {}
    prev_shells = _manifest_shells_map(existing_manifest)
    if wrapper_expected:
        if (
            isinstance(existing_manifest, dict)
            and isinstance(existing_manifest.get("primary_shell_rc"), str)
            and not getattr(ns, "with_shell_wrapper", False)
        ):
            primary_rc = Path(existing_manifest["primary_shell_rc"])
        else:
            primary_rc = _primary_rc_path(ns)
        required_rcs = list(dict.fromkeys((primary_rc, *prev_shells.keys())))
        rc_paths = list(
            dict.fromkeys((*required_rcs, *(p for p in (ns.bashrc, ns.zshrc) if p.exists() or p.is_symlink())))
        )
        expected_block = shell_wrapper_block(ns.local_bin)
        for path in rc_paths:
            regular_path(path)
            check_parents(path)
            if path.exists():
                has_block, exact_one = inspect_rc_block(path)
                if has_block and exact_one:
                    shells_status[str(path)] = "installed" if expected_block in path.read_text(encoding="utf-8") else "outdated"
                else:
                    shells_status[str(path)] = "absent"
            else:
                shells_status[str(path)] = "missing"
        shell_wrapper_ok = all(shells_status.get(str(p)) == "installed" for p in required_rcs) and not any(
            v in ("outdated", "missing") for v in shells_status.values()
        )
    else:
        for path in prev_shells:
            if path.exists() or path.is_symlink():
                regular_path(path)
                check_parents(path)
                has_block, exact_one = inspect_rc_block(path)
                shells_status[str(path)] = "installed" if (has_block and exact_one) else "absent"
        shell_wrapper_ok = True

    check_parents(ns.state_root)
    state_private = (
        ns.state_root.is_dir()
        and not ns.state_root.is_symlink()
        and stat.S_IMODE(ns.state_root.stat().st_mode) == 0o700
    )

    preset_info: dict[str, Any] = {"active_preset": None, "drifted_keys": []}
    if isinstance(preset_state, dict) and preset_state.get("active_preset"):
        applied = preset_state.get("applied_values", {})
        drifted = [k for k, v in applied.items() if get_setting_value(settings_val, k) != (True, v)]
        preset_info = {
            "active_preset": preset_state.get("active_preset"),
            "applied_at": preset_state.get("applied_at"),
            "drifted_keys": drifted,
        }

    toolchain = _check_toolchain(ns.local_bin)
    require_agy = bool(getattr(ns, "require_agy", False))
    toolchain_ok = bool(toolchain["ok"] and (not require_agy or toolchain["agy"]["ok"]))

    all_files_ok = all(v["ok"] for v in files_ok.values())
    all_links_ok = all(link_status.values())
    settings_grouped = settings_val.get("pickerGrouping") == "grouped"
    settings_statusline = settings_val.get("statusLine") == expected_sl

    complete = bool(
        all_files_ok
        and settings_grouped
        and settings_statusline
        and settings_trusted
        and all_links_ok
        and all_task_links_ok
        and shell_wrapper_ok
        and state_private
        and toolchain_ok
    )
    return {
        "complete": complete,
        "files": files_ok,
        "settings_grouped": settings_grouped,
        "settings_statusline": settings_statusline,
        "settings_trusted": settings_trusted,
        "links": link_status,
        "task_links": task_links_status,
        "optional_links": {str(task_global): task_global_ok},
        "shells": shells_status,
        "shell_wrapper_expected": wrapper_expected,
        "shell_wrapper_ok": shell_wrapper_ok,
        "state_private": state_private,
        "state_root": str(ns.state_root),
        "preset": preset_info,
        "toolchain": toolchain,
    }


def _record_manifest(
    ns: argparse.Namespace,
    existing_manifest: dict[str, Any] | None,
    settings_file: Path,
    pre_settings: dict[str, Any],
    settings_existed: bool,
    desired_settings: dict[str, Any],
    trusted_workspace: str | None,
    deployed_records: list[dict[str, Any]],
    links: dict[Path, Path],
    console_script_path: str | None,
    task_links: list[dict[str, str]],
    rcs: dict[Path, tuple[str, int, bool]],
    with_wrapper: bool,
) -> None:
    manifest_path = ns.state_root / "install-manifest.json"
    if isinstance(existing_manifest, dict) and "settings_original" in existing_manifest:
        orig_records = existing_manifest["settings_original"]
        existed_flag = bool(existing_manifest.get("settings_existed", settings_existed))
        installed_at = existing_manifest.get("installed_at") or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    else:
        orig_records = {
            key: ({"exists": True, "value": pre_settings[key]} if key in pre_settings else {"exists": False})
            for key in ("statusLine", "pickerGrouping", "trustedWorkspaces")
        }
        existed_flag = settings_existed
        installed_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    pre_trusted = orig_records.get("trustedWorkspaces", {}).get("value") if orig_records.get("trustedWorkspaces", {}).get("exists") else []
    added_trusted = []
    if _is_git_checkout() and isinstance(desired_settings.get("trustedWorkspaces"), list) and trusted_workspace:
        repo_resolved = REPO_ROOT.resolve()
        pre_has_repo = isinstance(pre_trusted, list) and any(
            _is_matching_workspace_entry(w, repo_resolved) for w in pre_trusted
        )
        if not pre_has_repo:
            added_trusted = [trusted_workspace]

    prev_shells = _manifest_shells_map(existing_manifest)
    merged_shells: dict[str, bool] = {str(p): created for p, created in prev_shells.items()}
    for p, (_, _, created) in rcs.items():
        merged_shells[str(p)] = created
    shell_entries = [{"path": p, "created_by_installer": c} for p, c in merged_shells.items()]

    task_link_set = {entry["link"] for entry in task_links}
    prev_links = []
    if isinstance(existing_manifest, dict) and isinstance(existing_manifest.get("links"), list):
        prev_links = [item for item in existing_manifest["links"] if isinstance(item, str)]
    merged_links = [
        item
        for item in dict.fromkeys([*prev_links, *(str(p) for p in links)])
        if item not in task_link_set
    ]

    raw_bootstrap = getattr(ns, "bootstrap_checkout", None)
    bootstrap_checkout = (
        str(_norm_abs(raw_bootstrap))
        if raw_bootstrap is not None
        else (existing_manifest.get("bootstrap_checkout") if isinstance(existing_manifest, dict) else None)
    )

    wrapper_enabled = with_wrapper or bool((existing_manifest or {}).get("shell_wrapper_enabled", False) and not getattr(ns, "no_shell_wrapper", False))
    py_exe = str(Path(sys.executable).absolute()) if sys.executable else (shutil.which("python3") or "python3")

    manifest: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "version": VERSION,
        "installed_at": installed_at,
        "repo_root": str(REPO_ROOT),
        "gemini_home": str(ns.gemini_home),
        "powerline_dir": str(ns.powerline_dir),
        "powerline_dir_real": str(ns.powerline_dir.resolve()),
        "local_bin": str(ns.local_bin),
        "bashrc": str(ns.bashrc),
        "zshrc": str(ns.zshrc),
        "python_executable": py_exe,
        "debug_payload": bool(getattr(ns, "debug_payload", False)),
        "settings_path": str(settings_file),
        "settings_existed": existed_flag,
        "settings_original": orig_records,
        "applied_statusline": desired_settings["statusLine"],
        "applied_picker_grouping": desired_settings["pickerGrouping"],
        "settings_applied": {
            "statusLine": desired_settings["statusLine"],
            "pickerGrouping": desired_settings["pickerGrouping"],
            "trustedWorkspaces_added": added_trusted,
        },
        "deployed_files": deployed_records,
        "links": merged_links,
        "task_links": _merge_task_entries(task_links),
        "shell_files": shell_entries,
        "shell_wrapper_enabled": wrapper_enabled,
    }
    if trusted_workspace is not None:
        manifest["trusted_workspace"] = trusted_workspace
    if wrapper_enabled:
        manifest["primary_shell_rc"] = str(_primary_rc_path(ns))
    if console_script_path is not None:
        manifest["better_agy_console_script"] = console_script_path
    elif (
        isinstance(existing_manifest, dict)
        and isinstance(existing_manifest.get("better_agy_console_script"), str)
        and str(ns.local_bin / "better-agy") not in {str(p) for p in links}
    ):
        manifest["better_agy_console_script"] = existing_manifest["better_agy_console_script"]
    if bootstrap_checkout:
        manifest["bootstrap_checkout"] = bootstrap_checkout
    atomic_write(manifest_path, json_bytes(manifest), 0o600)


def _ensure_repo_exec_bits() -> None:
    """Restore executable mode bits if deployed from a zip/wheel archive."""
    exec_paths = [
        *(REPO_ROOT / "resume/bin" / name for name in WRAPPERS),
        REPO_ROOT / "resume/agy_session_filter.py",
        REPO_ROOT / "skills/agy-task/scripts/agy_task.py",
    ]
    for p in exec_paths:
        if p.is_file() and not p.is_symlink() and not os.access(p, os.X_OK):
            try:
                p.chmod(0o755)
            except OSError:
                pass


def cmd_install(ns: argparse.Namespace) -> int:
    (
        deployed,
        deployed_records,
        original_backups,
        settings_file,
        pre_settings,
        desired_settings,
        trusted_workspace,
        links,
        manifest_links,
        console_script_path,
        task_links,
        rcs,
        legacy_rc_cleanups,
        with_wrapper,
        existing_manifest,
    ) = _plan_install(ns)
    settings_existed = settings_file.exists()
    adopt_legacy = bool(getattr(ns, "adopt_legacy", False))

    _ensure_repo_exec_bits()
    if console_script_path is not None:
        cs_path = Path(console_script_path)
        if not cs_path.is_symlink() or _is_owned_asset_target(cs_path.resolve()):
            if not os.access(cs_path, os.X_OK):
                cs_path.resolve().chmod(0o755)

    directory_path(ns.state_root)
    ns.state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    ns.state_root.chmod(0o700)

    if original_backups:
        orig_dir = ns.state_root / "powerline-original"
        orig_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        orig_dir.chmod(0o700)
        for backup_path, (raw_bytes, mode) in original_backups.items():
            atomic_write(backup_path, raw_bytes, mode)

    for path, (body, mode) in deployed.items():
        atomic_write(path, body, mode)

    if pre_settings != desired_settings or not settings_existed:
        mode = stat.S_IMODE(settings_file.stat().st_mode) if settings_existed else 0o600
        atomic_write(settings_file, json_bytes(desired_settings), mode)

    for target, source in links.items():
        atomic_symlink(target, source, manifest_links=manifest_links, adopt_legacy=adopt_legacy)

    for path, (text, mode) in legacy_rc_cleanups.items():
        atomic_write(path, text.encode("utf-8"), mode)

    for path, (text, mode, _) in rcs.items():
        atomic_write(path, text.encode("utf-8"), mode)

    if task_links:
        _write_task_links(ns.state_root, task_links)

    _record_manifest(
        ns,
        existing_manifest,
        settings_file,
        pre_settings,
        settings_existed,
        desired_settings,
        trusted_workspace,
        deployed_records,
        links,
        console_script_path,
        task_links,
        rcs,
        with_wrapper,
    )

    preset_result = None
    preset_name = None if getattr(ns, "no_preset", False) else getattr(ns, "preset", None)
    if preset_name:
        existing_ps = get_preset_state(ns.state_root, settings_path=settings_file)
        current_after = read_object(settings_file) if settings_file.exists() else {}
        target_patch = build_tracked_patch(
            preset_name,
            planner=getattr(ns, "planner", None),
            executor=getattr(ns, "executor", None),
        )
        already_active = (
            isinstance(existing_ps, dict)
            and existing_ps.get("active_preset") == preset_name
            and existing_ps.get("applied_values") == target_patch
            and all(get_setting_value(current_after, k) == (True, v) for k, v in target_patch.items())
            and not getattr(ns, "sync_statusline_theme", False)
        )
        if not already_active:
            preset_result = apply_preset(
                preset_name,
                settings_path=settings_file,
                state_root=ns.state_root,
                powerline_dir=ns.powerline_dir,
                keep_existing=bool(getattr(ns, "keep_existing", False)),
                sync_statusline_theme=bool(getattr(ns, "sync_statusline_theme", False)),
                planner=getattr(ns, "planner", None),
                executor=getattr(ns, "executor", None),
            )

    status = _check_status(ns)
    if preset_result is not None:
        status["preset_applied"] = preset_result

    if getattr(ns, "json", False):
        print(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        print(f"Better Antigravity {VERSION} installed.")
        print(f"  statusline : {ns.powerline_dir}")
        print(f"  commands   : {', '.join(WRAPPERS)} -> {ns.local_bin}")
        print(f"  state root : {ns.state_root}")
        if preset_name:
            print(f"  preset     : {preset_name}")
        if rcs:
            print(f"  shell rc   : {', '.join(str(p) for p in rcs)}")
        print(f"  doctor     : {'OK' if status['complete'] else 'incomplete (run `better-agy doctor`)'}")
    return 0 if status["complete"] else 1


def _print_doctor_table(status: dict[str, Any]) -> None:
    print("Better Antigravity Doctor")
    print("=" * 60)
    rows: list[tuple[str, str, str]] = []
    for path, info in status["files"].items():
        tag = "OK" if info["ok"] else "MISS/DRIFT"
        rows.append(("statusline file", tag, f"{Path(path).name} ({info.get('actual_mode', '-')})"))
    rows.append(("settings.pickerGrouping", "OK" if status["settings_grouped"] else "MISS", "grouped"))
    rows.append(("settings.statusLine", "OK" if status["settings_statusline"] else "MISS", "configured"))
    if _is_git_checkout():
        rows.append(("settings.trustedWorkspaces", "OK" if status["settings_trusted"] else "MISS", str(REPO_ROOT)))
    for link, ok in status["links"].items():
        rows.append(("symlink", "OK" if ok else "MISS", link))
    for link, ok in status.get("task_links", {}).items():
        rows.append(("task link", "OK" if ok else "MISS", link))
    for link, ok in status["optional_links"].items():
        if ok:
            rows.append(("optional skill", "OK", link))
    for rc, state in status["shells"].items():
        rows.append(("shell wrapper", state.upper(), rc))
    if status.get("shell_wrapper_expected") and not status["shells"]:
        rows.append(("shell wrapper", "MISS", "no rc file configured"))
    rows.append(("state directory", "OK" if status["state_private"] else "MISS", status["state_root"]))
    preset = status["preset"]
    if preset.get("active_preset"):
        drift = f" (drifted: {', '.join(preset['drifted_keys'])})" if preset.get("drifted_keys") else ""
        rows.append(("active preset", "ACTIVE", f"{preset['active_preset']}{drift}"))
    else:
        rows.append(("active preset", "NONE", "default settings"))
    tc = status["toolchain"]
    rows.append(("python3 >= 3.10", "OK" if tc["python3"]["ok"] else "FAIL", tc["python3"]["version"]))
    rows.append(("node >= 20", "OK" if tc["node"]["ok"] else "FAIL", tc["node"].get("version") or "not found"))
    rows.append(("git", "OK" if tc["git"]["ok"] else "FAIL", tc["git"].get("version") or "not found"))
    agy_tc = tc.get("agy", {})
    rows.append(("agy CLI", "OK" if agy_tc.get("ok") else "WARN", agy_tc.get("path") or "not found on PATH"))

    for label, state, detail in rows:
        print(f"  {label:<28} [{state:<10}] {detail}")
    print("-" * 60)
    print(f"Overall: {'PASS' if status['complete'] else 'INCOMPLETE'}")


def cmd_doctor(ns: argparse.Namespace) -> int:
    status = _check_status(ns)
    if getattr(ns, "json", False) or getattr(ns, "check", False):
        print(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        _print_doctor_table(status)
    return 0 if status["complete"] else 1


def cmd_uninstall(ns: argparse.Namespace) -> int:
    directory_path(ns.state_root)
    manifest_path = ns.state_root / "install-manifest.json"
    regular_path(manifest_path)
    manifest = _read_validated_manifest(ns.state_root, None)

    settings_file = _settings_path(ns)
    if isinstance(manifest, dict):
        if getattr(ns, "_gemini_explicit", False):
            recorded_settings = manifest.get("settings_path")
            if not isinstance(recorded_settings, str) or Path(recorded_settings).resolve() != settings_file.resolve():
                raise ValueError(
                    f"uninstall target settings_path differs from manifest: {settings_file} != {recorded_settings}"
                )
        else:
            if isinstance(manifest.get("settings_path"), str):
                settings_file = _norm_abs(manifest["settings_path"])
            if isinstance(manifest.get("gemini_home"), str):
                ns.gemini_home = _norm_abs(manifest["gemini_home"])

        recorded_pl = _manifest_powerline_dir(manifest)
        if getattr(ns, "_explicit_powerline_dir", False):
            if recorded_pl is not None and ns.powerline_dir.resolve() != recorded_pl.resolve():
                raise ValueError(
                    f"uninstall target powerline_dir differs from manifest: {ns.powerline_dir} != {recorded_pl}"
                )
        elif recorded_pl is not None:
            ns.powerline_dir = recorded_pl

        _validate_manifest_powerline_real(
            manifest,
            ns.powerline_dir,
            f"uninstall target powerline_dir differs from manifest: {ns.powerline_dir.resolve()} != {manifest.get('powerline_dir_real') or recorded_pl}",
        )

        expected_pl_real = ns.powerline_dir.resolve()
        for entry in manifest.get("deployed_files", []):
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                continue
            entry_parent_real = Path(entry["path"]).expanduser().parent.resolve()
            if entry_parent_real != expected_pl_real:
                raise ValueError(
                    f"uninstall deployed file path differs from powerline_dir: {entry_parent_real} != {expected_pl_real}"
                )

        recorded_bin = manifest.get("local_bin")
        if getattr(ns, "_explicit_local_bin", False):
            if isinstance(recorded_bin, str) and ns.local_bin.resolve() != Path(recorded_bin).expanduser().resolve():
                raise ValueError(
                    f"uninstall target local_bin differs from manifest: {ns.local_bin} != {recorded_bin}"
                )
        elif isinstance(recorded_bin, str):
            ns.local_bin = _norm_abs(recorded_bin)

    # Re-validate settings_path consistency against manifest & preset-state.
    if isinstance(manifest, dict):
        _read_validated_manifest(ns.state_root, settings_file)
    get_preset_state(ns.state_root, settings_path=settings_file)

    directory_path(ns.powerline_dir)
    directory_path(ns.local_bin)
    regular_path(settings_file)
    check_parents(settings_file)

    shell_targets = _manifest_shells_map(manifest)
    for path in shell_targets:
        if path.exists() or path.is_symlink():
            regular_path(path)
            inspect_rc_block(path)

    keep_presets = bool(getattr(ns, "keep_presets", False))
    keep_state = bool(getattr(ns, "keep_state", False))

    preset_rollback = None
    if not keep_presets and (ns.state_root / "preset-state.json").exists():
        preset_rollback = rollback_preset(
            settings_path=settings_file,
            state_root=ns.state_root,
            powerline_dir=ns.powerline_dir,
            force=False,
            create_backup=False,
        )
        # Reload manifest in case rollback updated statusline.config.json hash.
        manifest = _read_validated_manifest(ns.state_root, settings_file)

    settings_restored = False
    settings_removed = False
    if settings_file.exists() and isinstance(manifest, dict):
        current = read_object(settings_file)
        updated = dict(current)
        orig = manifest.get("settings_original", {})
        applied = manifest.get("settings_applied", {})

        applied_sl = manifest.get("applied_statusline") or applied.get("statusLine")
        if "statusLine" in current and current.get("statusLine") == applied_sl:
            sl_orig = orig.get("statusLine", {})
            if sl_orig.get("exists"):
                updated["statusLine"] = sl_orig.get("value")
            else:
                updated.pop("statusLine", None)

        has_active_preset = bool(keep_presets and get_preset_state(ns.state_root, settings_path=settings_file))
        if not has_active_preset:
            applied_pg = manifest.get("applied_picker_grouping") or applied.get("pickerGrouping")
            if "pickerGrouping" in current and current.get("pickerGrouping") == applied_pg:
                pg_orig = orig.get("pickerGrouping", {})
                if pg_orig.get("exists"):
                    updated["pickerGrouping"] = pg_orig.get("value")
                else:
                    updated.pop("pickerGrouping", None)

        tw_orig = orig.get("trustedWorkspaces", {})
        added_tw = applied.get("trustedWorkspaces_added", [])
        if isinstance(updated.get("trustedWorkspaces"), list) and added_tw:
            repo_resolved = REPO_ROOT.resolve()
            orig_tw_list = tw_orig.get("value") if tw_orig.get("exists") and isinstance(tw_orig.get("value"), list) else []
            orig_had_repo = any(_is_matching_workspace_entry(w, repo_resolved) for w in orig_tw_list)
            if orig_had_repo:
                filtered = [w for w in updated["trustedWorkspaces"] if w not in added_tw]
            else:
                filtered = [
                    w
                    for w in updated["trustedWorkspaces"]
                    if w not in added_tw and not _is_matching_workspace_entry(w, repo_resolved)
                ]
            if not tw_orig.get("exists") and not filtered:
                updated.pop("trustedWorkspaces", None)
            else:
                updated["trustedWorkspaces"] = filtered

        if manifest.get("settings_existed") is False and not updated and not keep_presets:
            settings_file.unlink()
            settings_removed = True
        elif updated != current:
            atomic_write(settings_file, json_bytes(updated), stat.S_IMODE(settings_file.stat().st_mode))
            settings_restored = True

    removed_links: list[str] = []
    skipped_unsafe_links: list[str] = []
    task_entries = _merge_task_entries(
        manifest.get("task_links", []) if isinstance(manifest, dict) else [],
        _read_task_links(ns.state_root),
    )
    task_link_strs = {entry["link"] for entry in task_entries}

    regular_links: list[Path] = []
    extra_task_items: list[Any] = []
    if isinstance(manifest, dict) and isinstance(manifest.get("links"), list):
        for raw_p in manifest["links"]:
            if not isinstance(raw_p, str):
                continue
            p = _norm_abs(raw_p)
            if str(p) in task_link_strs or (
                p.name == "agy-task" and p.parent.name == "skills" and p.parent.parent.name == ".agents"
            ):
                if str(p) not in task_link_strs:
                    extra_task_items.append(str(p))
                continue
            regular_links.append(p)
    if extra_task_items:
        task_entries = _merge_task_entries(task_entries, extra_task_items)

    for target in dict.fromkeys(regular_links):
        if _is_repo_symlink(target):
            target.unlink()
            removed_links.append(str(target))

    for entry in task_entries:
        safe, target, repo_dir = _validate_task_entry_for_use(entry)
        if not safe:
            skipped_unsafe_links.append(str(target))
            continue
        if repo_dir is not None and not repo_dir.exists() and not repo_dir.is_symlink():
            continue
        if _is_repo_symlink(target):
            target.unlink()
            removed_links.append(str(target))
        elif target.is_symlink() or target.exists():
            skipped_unsafe_links.append(str(target))

    removed_files: list[str] = []
    restored_files: list[str] = []
    preserved_original_backups: list[str] = []
    restored_backup_names: set[str] = set()
    orig_dir = ns.state_root / "powerline-original"
    if isinstance(manifest, dict):
        for entry in manifest.get("deployed_files", []):
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                continue
            target = Path(entry["path"])
            installed_sha = entry.get("installed_sha256")
            is_regular = target.is_file() and not target.is_symlink()
            cur_sha = hashlib.sha256(target.read_bytes()).hexdigest() if is_regular else None
            if entry.get("had_original"):
                backup_name = entry.get("backup_name")
                backup_file = orig_dir / backup_name if isinstance(backup_name, str) else None
                if (
                    backup_file is not None
                    and backup_file.is_file()
                    and not backup_file.is_symlink()
                ):
                    if target.is_symlink() or (target.exists() and not target.is_file()):
                        preserved_original_backups.append(str(backup_file))
                    elif (
                        not target.exists()
                        or (is_regular and cur_sha == installed_sha and not entry.get("user_customized_config"))
                    ):
                        orig_mode = entry.get("original_mode")
                        restore_mode = orig_mode if isinstance(orig_mode, int) else 0o644
                        atomic_write(target, backup_file.read_bytes(), restore_mode)
                        restored_files.append(str(target))
                        restored_backup_names.add(backup_name)
                    else:
                        preserved_original_backups.append(str(backup_file))
            else:
                if is_regular and cur_sha == installed_sha and not entry.get("user_customized_config"):
                    target.unlink()
                    removed_files.append(str(target))

    cfg_target_str = str(ns.powerline_dir / "statusline.config.json")
    if keep_presets and (cfg_target_str in restored_files or cfg_target_str in removed_files):
        if (ns.state_root / "preset-state.json").exists():
            clear_statusline_theme_backup(ns.state_root, settings_path=settings_file)

    cleaned_rcs: list[str] = []
    deleted_rcs: list[str] = []
    for path, created_by_installer in shell_targets.items():
        if not path.exists() and not path.is_symlink():
            continue
        cleaned = remove_rc_block(path)
        if cleaned is not None:
            if created_by_installer and not cleaned.strip():
                path.unlink()
                deleted_rcs.append(str(path))
            else:
                atomic_write(path, cleaned.encode("utf-8"), stat.S_IMODE(path.stat().st_mode))
            cleaned_rcs.append(str(path))

    if manifest_path.exists():
        manifest_path.unlink()
    if orig_dir.is_dir() and not orig_dir.is_symlink():
        for item in sorted(orig_dir.iterdir()):
            if item.name in restored_backup_names:
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item)
                else:
                    item.unlink()
            elif str(item) not in preserved_original_backups:
                preserved_original_backups.append(str(item))
        if not any(orig_dir.iterdir()):
            orig_dir.rmdir()

    if not keep_state:
        for fname in ("task-links.json", "session-type-overrides.json"):
            fpath = ns.state_root / fname
            if fpath.is_file() or fpath.is_symlink():
                fpath.unlink()
        if not keep_presets:
            ps_path = ns.state_root / "preset-state.json"
            if ps_path.is_file() or ps_path.is_symlink():
                ps_path.unlink()
            bak_dir = ns.state_root / "backups"
            if bak_dir.is_dir() and not bak_dir.is_symlink():
                shutil.rmtree(bak_dir)
        if ns.state_root.is_dir() and not ns.state_root.is_symlink() and not any(ns.state_root.iterdir()):
            ns.state_root.rmdir()

    bootstrap_removed = False
    preserved_bootstrap_checkout: str | None = None
    if isinstance(manifest, dict) and isinstance(manifest.get("bootstrap_checkout"), str):
        checkout = _norm_abs(manifest["bootstrap_checkout"])
        marker = checkout / ".better-agy-bootstrap"
        if checkout.is_dir() and not checkout.is_symlink() and marker.is_file() and not marker.is_symlink():
            if _is_bootstrap_checkout_clean(checkout):
                shutil.rmtree(checkout)
                bootstrap_removed = True
            else:
                preserved_bootstrap_checkout = str(checkout)

    summary = {
        "uninstalled": True,
        "keep_presets": keep_presets,
        "keep_state": keep_state,
        "preset_rollback": preset_rollback,
        "settings_restored": settings_restored,
        "settings_removed": settings_removed,
        "removed_links": removed_links,
        "skipped_unsafe_links": skipped_unsafe_links,
        "removed_files": removed_files,
        "restored_files": restored_files,
        "preserved_original_backups": preserved_original_backups,
        "cleaned_shells": cleaned_rcs,
        "deleted_shells": deleted_rcs,
        "bootstrap_removed": bootstrap_removed,
        "preserved_bootstrap_checkout": preserved_bootstrap_checkout,
    }
    if getattr(ns, "json", False):
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print("Better Antigravity uninstalled.")
        print(f"  removed links : {len(removed_links)}")
        print(f"  removed files : {len(removed_files)}")
        if restored_files:
            print(f"  restored files: {len(restored_files)}")
        print(f"  cleaned shell : {', '.join(cleaned_rcs) if cleaned_rcs else 'none'}")
        print(f"  settings      : {'removed' if settings_removed else ('restored' if settings_restored else 'unchanged')}")
    return 0


def cmd_sync_config(ns: argparse.Namespace) -> int:
    manifest = _inherit_manifest_paths(ns)
    _validate_manifest_powerline_real(
        manifest,
        ns.powerline_dir,
        f"sync-config target powerline_dir differs from manifest: {ns.powerline_dir.resolve()} != {(manifest or {}).get('powerline_dir_real') or _manifest_powerline_dir(manifest)}",
    )
    directory_path(ns.powerline_dir)
    source = ns.powerline_dir / "statusline.config.json"
    cfg = read_object(source)
    render_config(cfg, ns.powerline_dir)
    portable = normalize_template_config(cfg, ns.powerline_dir)
    target = REPO_ROOT / "statusline/statusline.config.json"
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o644
    atomic_write(target, json_bytes(portable), mode)
    result = {"synced": str(target)}
    if getattr(ns, "json", False) or getattr(ns, "sync_config", False):
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"Synced portable statusline config -> {target}")
    return 0


def cmd_preset(ns: argparse.Namespace) -> int:
    settings_file = _settings_path(ns)
    action = ns.preset_action
    if action == "list":
        presets_info = list_presets(ns.state_root if ns.state_root.exists() else None)
        if ns.json:
            print(json.dumps({"presets": presets_info}, ensure_ascii=False, indent=2))
        else:
            for item in presets_info:
                mark = "* " if item["active"] else "  "
                print(f"{mark}{item['name']:<18} {item['title']}")
                print(f"    keys: {', '.join(f'{k}={json.dumps(v)}' for k, v in item['values'].items())}")
        return 0
    if action == "show":
        detail = show_preset(
            ns.name,
            settings_path=settings_file,
            planner=getattr(ns, "planner", None),
            executor=getattr(ns, "executor", None),
        )
        if ns.json:
            print(json.dumps(detail, ensure_ascii=False, indent=2))
        else:
            print(f"Preset: {detail['name']} — {detail['title']}")
            for ch in detail["changes"]:
                cur = json.dumps(ch["current"]) if ch["current_exists"] else "<unset>"
                print(f"  {ch['key']:<26} [{ch['action']:<9}] {cur} -> {json.dumps(ch['target'])}")
        return 0
    manifest = _inherit_manifest_paths(ns)
    _validate_manifest_powerline_real(
        manifest,
        ns.powerline_dir,
        f"preset target powerline_dir differs from manifest: {ns.powerline_dir.resolve()} != {(manifest or {}).get('powerline_dir_real') or _manifest_powerline_dir(manifest)}",
    )
    if action == "apply":
        res = apply_preset(
            ns.name,
            settings_path=settings_file,
            state_root=ns.state_root,
            powerline_dir=ns.powerline_dir,
            dry_run=ns.dry_run,
            keep_existing=getattr(ns, "keep_existing", False),
            sync_statusline_theme=getattr(ns, "sync_statusline_theme", False),
            planner=getattr(ns, "planner", None),
            executor=getattr(ns, "executor", None),
        )
        if ns.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            prefix = "[dry-run] " if res["dry_run"] else ""
            print(f"{prefix}Applied preset '{res['preset']}' to {res['settings_path']}")
            for ch in res["changes"]:
                print(f"  {ch['key']}: {json.dumps(ch['before'])} -> {json.dumps(ch['after'])} ({ch['action']})")
            if res["backup_file"]:
                print(f"  backup: {res['backup_file']}")
        return 0
    if action == "rollback":
        res = rollback_preset(
            settings_path=settings_file,
            state_root=ns.state_root,
            powerline_dir=ns.powerline_dir,
            force=ns.force,
        )
        if ns.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            if not res["rolled_back"]:
                print("No active preset state to roll back.")
            else:
                print(f"Rolled back preset '{res.get('previous_preset') or 'partial'}'")
                if res["restored_keys"]:
                    print(f"  restored: {', '.join(res['restored_keys'])}")
                if res["skipped_modified_keys"]:
                    names = ", ".join(item["key"] for item in res["skipped_modified_keys"])
                    print(f"  skipped user-modified keys (use --force to overwrite): {names}")
        return 0
    raise ValueError(f"unknown preset action: {action}")


def _task_entry_matches_repo(item: dict[str, str], target_str: str, repo_resolved: Path) -> bool:
    if item.get("link") == target_str:
        return True
    for raw_repo in (item.get("repo_realpath", ""), item.get("repo", "")):
        raw_repo = raw_repo.strip() if isinstance(raw_repo, str) else ""
        if not raw_repo:
            continue
        try:
            if Path(raw_repo).expanduser().resolve() == repo_resolved:
                return True
        except (OSError, RuntimeError):
            pass
    raw_link = item.get("link", "")
    if isinstance(raw_link, str) and raw_link.strip():
        link_path = Path(raw_link).expanduser()
        if link_path.name == "agy-task" and link_path.parent.name == "skills" and link_path.parent.parent.name == ".agents":
            try:
                if link_path.parent.parent.parent.resolve() == repo_resolved:
                    return True
            except (OSError, RuntimeError):
                pass
    return False


def _update_task_tracking(ns: argparse.Namespace, target: Path, repo: Path, *, add: bool) -> None:
    directory_path(ns.state_root)
    entries = _read_task_links(ns.state_root) if ns.state_root.exists() else []
    target_str = str(target)
    repo_resolved = repo.resolve()
    if add:
        entries = _merge_task_entries(entries, [_task_link_entry(target, repo)])
    else:
        entries = [item for item in entries if not _task_entry_matches_repo(item, target_str, repo_resolved)]
    _write_task_links(ns.state_root, entries)

    manifest_path = ns.state_root / "install-manifest.json"
    if manifest_path.exists():
        manifest = _read_validated_manifest(ns.state_root, None)
        if isinstance(manifest, dict):
            current = _merge_task_entries(manifest.get("task_links", []))
            if add:
                current = _merge_task_entries(current, [_task_link_entry(target, repo)])
            else:
                current = [item for item in current if not _task_entry_matches_repo(item, target_str, repo_resolved)]
            manifest["task_links"] = current
            atomic_write(manifest_path, json_bytes(manifest), 0o600)


def cmd_task(ns: argparse.Namespace) -> int:
    source = REPO_ROOT / "skills/agy-task"
    if not source.exists():
        raise ValueError(f"missing task skill directory: {source}")
    action = ns.task_action
    if action == "enable":
        repo = _resolve_task_repo(ns.repo_dir)
        _validate_task_parent_dirs(repo)
        target = repo / ".agents/skills/agy-task"
        check_parents(target)
        atomic_symlink(target, source)
        _update_task_tracking(ns, target, repo, add=True)
        if ns.json:
            print(json.dumps({"enabled": True, "link": str(target), "target": str(source)}, ensure_ascii=False))
        else:
            print(f"Enabled agy-task skill -> {target}")
        return 0
    if action == "disable":
        repo = _resolve_task_repo(ns.repo_dir)
        _validate_task_parent_dirs(repo)
        target = repo / ".agents/skills/agy-task"
        removed = False
        if _is_repo_symlink(target):
            target.unlink()
            removed = True
        elif target.exists() or target.is_symlink():
            raise ValueError(f"refusing to remove non-repository path: {target}")
        _update_task_tracking(ns, target, repo, add=False)
        if ns.state_root.is_dir() and not ns.state_root.is_symlink() and not any(ns.state_root.iterdir()):
            ns.state_root.rmdir()
        if ns.json:
            print(json.dumps({"disabled": True, "removed": removed, "link": str(target)}, ensure_ascii=False))
        else:
            print(f"Disabled agy-task skill ({'removed' if removed else 'not present'}): {target}")
        return 0
    if action == "run":
        script = source / "scripts/agy_task.py"
        if not script.is_file():
            raise ValueError(f"missing task runner script: {script}")
        args = ns.task_args[1:] if ns.task_args[:1] == ["--"] else ns.task_args
        proc = subprocess.run([sys.executable, "-B", str(script), *args])
        return proc.returncode
    raise ValueError(f"unknown task action: {action}")


def _add_path_args(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    kw: dict[str, Any] = {"default": argparse.SUPPRESS} if suppress_defaults else {"default": None}
    parser.add_argument("--gemini-home", type=Path, **kw)
    for flag in ("powerline-dir", "local-bin", "bashrc", "zshrc", "state-root"):
        parser.add_argument("--" + flag, type=Path, **kw)


def _add_install_flags(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    d_none = {"default": argparse.SUPPRESS} if suppress_defaults else {"default": None}
    d_false = {"default": argparse.SUPPRESS} if suppress_defaults else {"default": False}
    d_lang = {"default": argparse.SUPPRESS} if suppress_defaults else {"default": "auto"}
    parser.add_argument("--preset", choices=tuple(PRESETS), **d_none)
    parser.add_argument("--no-preset", action="store_true", **d_false)
    parser.add_argument("--with-shell-wrapper", action="store_true", **d_false)
    parser.add_argument("--no-shell-wrapper", action="store_true", **d_false)
    parser.add_argument("--enable-task", type=Path, **d_none)
    parser.add_argument("--global-task-skill", action="store_true", **d_false)
    parser.add_argument("--lang", choices=("en", "zh-CN", "auto"), **d_lang)
    parser.add_argument("--planner", **d_none)
    parser.add_argument("--executor", **d_none)
    parser.add_argument("--keep-existing", action="store_true", **d_false)
    parser.add_argument("--sync-statusline-theme", action="store_true", **d_false)
    parser.add_argument("--debug-payload", action="store_true", **d_false)
    parser.add_argument("--reset-statusline-config", action="store_true", **d_false)
    parser.add_argument("--bootstrap-checkout", type=Path, **d_none)
    parser.add_argument("--adopt-legacy", action="store_true", **d_false)
    parser.add_argument("--json", action="store_true", **d_false)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="better-agy", description=__doc__)
    _add_path_args(parser, suppress_defaults=False)
    _add_install_flags(parser, suppress_defaults=False)
    compat = parser.add_mutually_exclusive_group()
    compat.add_argument("--check", action="store_true")
    compat.add_argument("--sync-config", action="store_true")
    compat.add_argument("--uninstall", action="store_true")
    parser.add_argument("--keep-presets", action="store_true")
    parser.add_argument("--keep-state", action="store_true")
    parser.add_argument("--require-agy", action="store_true")

    subs = parser.add_subparsers(dest="command")

    p_install = subs.add_parser("install", help="Deploy statusline, session commands, and optional preset/shell wrapper")
    _add_path_args(p_install, suppress_defaults=True)
    _add_install_flags(p_install, suppress_defaults=True)

    p_doctor = subs.add_parser("doctor", help="Check installation health and toolchain availability")
    _add_path_args(p_doctor, suppress_defaults=True)
    p_doctor.add_argument("--with-shell-wrapper", action="store_true", default=argparse.SUPPRESS)
    p_doctor.add_argument("--no-shell-wrapper", action="store_true", default=argparse.SUPPRESS)
    p_doctor.add_argument("--global-task-skill", action="store_true", default=argparse.SUPPRESS)
    p_doctor.add_argument("--enable-task", type=Path, default=argparse.SUPPRESS)
    p_doctor.add_argument("--lang", choices=("en", "zh-CN", "auto"), default=argparse.SUPPRESS)
    p_doctor.add_argument("--debug-payload", action="store_true", default=argparse.SUPPRESS)
    p_doctor.add_argument("--require-agy", action="store_true", default=argparse.SUPPRESS)
    p_doctor.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_uninstall = subs.add_parser("uninstall", help="Remove links/files and cleanly restore settings.json")
    _add_path_args(p_uninstall, suppress_defaults=True)
    p_uninstall.add_argument("--keep-presets", action="store_true", default=argparse.SUPPRESS)
    p_uninstall.add_argument("--keep-state", action="store_true", default=argparse.SUPPRESS)
    p_uninstall.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_sync = subs.add_parser("sync-config", help="Normalize deployed statusline.config.json back to the repository")
    _add_path_args(p_sync, suppress_defaults=True)
    p_sync.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_preset = subs.add_parser("preset", help="Manage terminal interaction presets")
    _add_path_args(p_preset, suppress_defaults=True)
    preset_subs = p_preset.add_subparsers(dest="preset_action", required=True)

    p_plist = preset_subs.add_parser("list", help="List built-in safe presets")
    _add_path_args(p_plist, suppress_defaults=True)
    p_plist.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_pshow = preset_subs.add_parser("show", help="Preview changes for a preset")
    p_pshow.add_argument("name", choices=tuple(PRESETS))
    _add_path_args(p_pshow, suppress_defaults=True)
    p_pshow.add_argument("--planner", default=argparse.SUPPRESS)
    p_pshow.add_argument("--executor", default=argparse.SUPPRESS)
    p_pshow.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_papply = preset_subs.add_parser("apply", help="Apply a safe preset with full backup and rollback tracking")
    p_papply.add_argument("name", choices=tuple(PRESETS))
    _add_path_args(p_papply, suppress_defaults=True)
    p_papply.add_argument("--dry-run", action="store_true")
    p_papply.add_argument("--keep-existing", action="store_true", default=argparse.SUPPRESS)
    p_papply.add_argument("--sync-statusline-theme", action="store_true", default=argparse.SUPPRESS)
    p_papply.add_argument("--planner", default=argparse.SUPPRESS)
    p_papply.add_argument("--executor", default=argparse.SUPPRESS)
    p_papply.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_proll = preset_subs.add_parser("rollback", help="Roll back preset changes cleanly")
    _add_path_args(p_proll, suppress_defaults=True)
    p_proll.add_argument("--force", action="store_true")
    p_proll.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_task = subs.add_parser("task", help="Enable, disable, or run agy-task continuity helper")
    _add_path_args(p_task, suppress_defaults=True)
    task_subs = p_task.add_subparsers(dest="task_action", required=True)

    p_ten = task_subs.add_parser("enable", help="Link agy-task skill into a Git repository")
    p_ten.add_argument("repo_dir", nargs="?", type=Path, default=Path.cwd())
    _add_path_args(p_ten, suppress_defaults=True)
    p_ten.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_tdis = task_subs.add_parser("disable", help="Unlink agy-task skill from a Git repository")
    p_tdis.add_argument("repo_dir", nargs="?", type=Path, default=Path.cwd())
    _add_path_args(p_tdis, suppress_defaults=True)
    p_tdis.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_trun = task_subs.add_parser("run", help="Forward arguments directly to agy_task.py")
    p_trun.add_argument("task_args", nargs=argparse.REMAINDER)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    ns = parser.parse_args(argv)
    resolve_paths(ns)
    try:
        if ns.command == "install":
            return cmd_install(ns)
        if ns.command == "doctor":
            return cmd_doctor(ns)
        if ns.command == "uninstall":
            return cmd_uninstall(ns)
        if ns.command == "sync-config":
            return cmd_sync_config(ns)
        if ns.command == "preset":
            return cmd_preset(ns)
        if ns.command == "task":
            return cmd_task(ns)

        # Backward-compatible no-subcommand flags
        if ns.check:
            return cmd_doctor(ns)
        if ns.sync_config:
            return cmd_sync_config(ns)
        if ns.uninstall:
            return cmd_uninstall(ns)
        return cmd_install(ns)
    except (OSError, ValueError, PresetError) as exc:
        if getattr(ns, "json", False) or getattr(ns, "check", False):
            print(json.dumps({"complete": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(f"better-agy: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
