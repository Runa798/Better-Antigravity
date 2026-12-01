#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read-only native AGY session discovery and an external resume picker."""
import argparse
import codecs
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import select
import signal
import sqlite3
import sys
import tempfile
import termios
import time
import tty
import unicodedata
from urllib.parse import quote, unquote, urlparse

TYPES = ("main", "branch", "subagent", "headless")
BRANCH_RE = re.compile(r"(专项分线会话|分线会话|分会话|\[branch\]|\[fork\])", re.I)
FRAC_SEC_RE = re.compile(r"\.(\d+)")
TAGS_RE = re.compile(r'\btags\s*:\s*"([^"\n]*)"')
ANNOTATION_FLAG_RES = {
    key: re.compile(r"\b" + key + r"\s*:\s*true\b", re.I)
    for key in ("pinned", "starred", "archived")
}
COLUMNS = (
    "conversation_id",
    "title",
    "preview",
    "step_count",
    "last_modified_time",
    "workspace_uris",
    "status",
    "source",
    "project_id",
    "agent_name",
    "parent_conversation_id",
    "nesting_depth",
    "battle_id",
    "group_id",
    "last_user_input_time",
    "last_user_input_step_index",
)
COL_INDEX = {name: idx for idx, name in enumerate(COLUMNS)}
INT_COLUMN_DEFAULTS = {
    "step_count": 0,
    "nesting_depth": 0,
    "last_user_input_step_index": -1,
}

BATCH_VALUE_FLAGS = {
    "--add-dir",
    "--agent",
    "--conversation",
    "--effort",
    "--input-format",
    "--json-schema",
    "--log-file",
    "--mode",
    "--model",
    "--output-format",
    "--print-timeout",
    "--project",
    "-i",
    "--prompt-interactive",
    "--settings",
    "-r",
    "--resume",
}
BATCH_FLAGS = {"-p", "--print", "--prompt"}
BATCH_PREFIXES = ("-p=", "--print=", "--prompt=")
PASSTHROUGH_FIRST_ARGS = {
    "--version",
    "-v",
    "--help",
    "-h",
    "help",
    "login",
    "logout",
    "acp",
    "agent",
    "agents",
    "changelog",
    "conversations",
    "install",
    "mcp",
    "mic-serve",
    "models",
    "plugin",
    "plugins",
    "remote-control",
    "update",
}


class SessionError(Exception):
    pass


class InteractiveTerminalRequired(SessionError):
    pass


def default_state_root() -> Path:
    override = os.environ.get("BETTER_AGY_STATE_ROOT", "").strip()
    if override:
        return Path(override).expanduser()
    gemini_home = os.environ.get("BETTER_AGY_GEMINI_HOME", "").strip()
    if gemini_home:
        return Path(gemini_home).expanduser() / ".local/state/better-agy"
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local/state"
    return base / "better-agy"


def default_gemini_home() -> Path:
    override = os.environ.get("BETTER_AGY_GEMINI_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home()


def is_zh_locale() -> bool:
    lang = (
        os.environ.get("BETTER_AGY_LANG", "").strip()
        or os.environ.get("LC_ALL", "").strip()
        or os.environ.get("LANG", "").strip()
    ).lower()
    return lang.startswith("zh")


def _ui_strings(zh: bool | None = None) -> dict:
    if zh is None:
        zh = is_zh_locale()
    if zh:
        return {
            "labels": {
                "main": "主会话",
                "branch": "分会话",
                "subagent": "子代理",
                "headless": "批处理",
                "all": "全部",
            },
            "short_labels": {"main": "主", "branch": "分", "subagent": "子", "headless": "批"},
            "untitled": "(无标题会话)",
            "panel_title": "Better Antigravity 会话恢复面板",
            "project_label": "项目",
            "all_projects": "全部项目",
            "search_prefix": "搜索: ",
            "search_hint": "  (直接输入标题/内容/ID过滤)",
            "no_matches": "  暂无匹配会话",
            "steps_unit": "步",
            "id_label": "ID: ",
            "ws_label": "工作区: ",
            "preview_label": "预览: ",
            "tagged_fmt": "已标记 {short_id} 为「{label}」",
            "help_bar": "↑↓ 选择  Tab 类型  Ctrl+P 项目  F2 标记  Enter 恢复  Esc 取消",
        }
    return {
        "labels": {
            "main": "main",
            "branch": "branch",
            "subagent": "subagent",
            "headless": "headless",
            "all": "all",
        },
        "short_labels": {"main": "M", "branch": "B", "subagent": "S", "headless": "H"},
        "untitled": "(Untitled session)",
        "panel_title": "Better Antigravity Session Picker",
        "project_label": "Project",
        "all_projects": "All Projects",
        "search_prefix": "Search: ",
        "search_hint": "  (type to filter title/preview/ID)",
        "no_matches": "  No matching sessions",
        "steps_unit": " steps",
        "id_label": "ID: ",
        "ws_label": "Workspace: ",
        "preview_label": "Preview: ",
        "tagged_fmt": "Tagged {short_id} as '{label}'",
        "help_bar": "Up/Down Select  Tab Type  Ctrl+P Scope  F2 Tag  Enter Resume  Esc Cancel",
    }


def resolve_native_agy() -> str:
    """Resolve the real native `agy` executable without recursing into repo wrappers."""
    override = os.environ.get("BETTER_AGY_BIN", "").strip()
    if override:
        return os.path.expanduser(override)
    repo_bin = (Path(__file__).resolve().parent / "bin").resolve()
    for raw_entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = raw_entry.strip()
        if not entry or entry == ".":
            continue
        dir_path = Path(entry).expanduser()
        try:
            if dir_path.resolve() == repo_bin:
                continue
        except OSError:
            continue
        candidate = dir_path / "agy"
        try:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                if candidate.resolve().parent == repo_bin:
                    continue
                return str(candidate)
        except OSError:
            continue
    return "agy"


def normalize_path(value):
    if not isinstance(value, str):
        return ""
    if value.startswith("file:"):
        parsed = urlparse(value)
        if parsed.netloc.lower() in ("", "localhost"):
            value = unquote(parsed.path)
    return value.rstrip("/") or ("/" if value.startswith("/") else "")


def workspace_paths(value):
    try:
        values = json.loads(value) if isinstance(value, str) and value else []
    except (ValueError, TypeError):
        values = []
    return [p for p in (normalize_path(v) for v in values) if p] if isinstance(values, list) else []


def _canonical_path(value, cache=None):
    if not isinstance(value, str) or not value:
        return ""
    if cache is not None and value in cache:
        return cache[value]
    norm = normalize_path(value)
    if not norm or not os.path.isabs(norm):
        resolved = norm
    else:
        try:
            resolved = normalize_path(os.path.realpath(norm))
        except OSError:
            resolved = normalize_path(os.path.abspath(norm))
    if cache is not None:
        cache[value] = resolved
    return resolved


def _same_resolved(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def _logical_path(cwd) -> Path:
    path = Path(cwd).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    cur = Path(path.anchor) if path.anchor else Path("/")
    parts = path.parts[1:] if path.anchor else path.parts
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            try:
                if cur.is_symlink():
                    cur = cur.resolve().parent
                    continue
            except OSError:
                pass
            cur = cur.parent
        else:
            cur = cur / part
    return cur


def _git_root_at(directory: Path):
    marker = directory / ".git"
    if marker.is_dir():
        return directory
    if marker.is_file():
        try:
            text = marker.read_text(encoding="utf-8").strip()
            if text.startswith("gitdir:"):
                raw_target = text[7:].strip()
                candidate = directory / raw_target
                target = Path(os.path.abspath(candidate))
                try:
                    if (
                        not target.is_symlink()
                        and target.exists()
                        and target.parent.name == "worktrees"
                        and target.parent.parent.name == ".git"
                    ):
                        return target.parent.parent.parent
                except OSError:
                    pass
                try:
                    resolved_target = candidate.resolve()
                except OSError:
                    resolved_target = target
                if resolved_target.parent.name == "worktrees" and resolved_target.parent.parent.name == ".git":
                    return resolved_target.parent.parent.parent
                if target.parent.name == "worktrees" and target.parent.parent.name == ".git":
                    return target.parent.parent.parent
                return directory
        except OSError:
            pass
    return None


def resolve_project_root(cwd):
    expanded = Path(cwd).expanduser()
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded
    logical_cwd = _logical_path(expanded)
    try:
        phys_cwd = expanded.resolve()
    except OSError:
        phys_cwd = logical_cwd
    phys_git_dir = None
    phys_root = None
    for phys_dir in (phys_cwd, *phys_cwd.parents):
        found = _git_root_at(phys_dir)
        if found is not None:
            phys_git_dir = phys_dir
            try:
                phys_root = found.resolve()
            except OSError:
                phys_root = found
            break
    if phys_root is None:
        return logical_cwd if _same_resolved(logical_cwd, phys_cwd) else phys_cwd
    if _same_resolved(logical_cwd, phys_cwd):
        for logical_cand in (logical_cwd, *logical_cwd.parents):
            try:
                cand_resolved = logical_cand.resolve()
            except OSError:
                break
            if cand_resolved == phys_git_dir:
                logical_found = _git_root_at(logical_cand)
                if logical_found is not None and _same_resolved(logical_found, phys_root):
                    return logical_found
                break
            shadow = _git_root_at(logical_cand)
            if shadow is not None:
                if not _same_resolved(shadow, phys_root):
                    break
                return shadow
    return phys_root


def parse_timestamp(value):
    if not isinstance(value, str) or not value:
        return 0.0
    if "." in value:
        value = FRAC_SEC_RE.sub(lambda match: "." + match.group(1)[:6].ljust(6, "0"), value)
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)
        return result.timestamp()
    except ValueError:
        return 0.0


def number(value, default=0):
    try:
        return int(value) if value is not None else default
    except (ValueError, TypeError, OverflowError):
        return default


def read_history(native, canon_cache=None):
    cids, first, prompts = set(), {}, set()
    if canon_cache is None:
        canon_cache = {}
    try:
        with (native / "history.jsonl").open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                cid = row.get("conversationId")
                if isinstance(cid, str) and cid:
                    cids.add(cid)
                display = row.get("display")
                if not isinstance(display, str) or not display.strip() or display.lstrip().startswith("/"):
                    continue
                display = display.strip()
                if isinstance(cid, str) and cid:
                    first.setdefault(cid, display)
                ws = normalize_path(row.get("workspace"))
                snippet = display[:30]
                prompts.add((ws, snippet))
                canon_ws = _canonical_path(ws, canon_cache)
                if canon_ws and canon_ws != ws:
                    prompts.add((canon_ws, snippet))
    except FileNotFoundError:
        pass
    return cids, first, prompts


def read_overrides(state_root):
    try:
        value = json.loads((Path(state_root) / "session-type-overrides.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return (
        {cid: kind for cid, kind in value.items() if isinstance(cid, str) and isinstance(kind, str) and kind in TYPES}
        if isinstance(value, dict)
        else {}
    )


def save_override(state_root, cid, kind):
    state_root = Path(state_root)
    if state_root.is_symlink():
        raise SessionError("override state directory must not be a symlink")
    state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_root.chmod(0o700)
    overrides = read_overrides(state_root)
    if kind == "auto":
        overrides.pop(cid, None)
    elif kind in TYPES:
        overrides[cid] = kind
    else:
        raise SessionError(f"unknown session type: {kind}")
    fd, name = tempfile.mkstemp(prefix=".session-type-", dir=state_root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(overrides, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, state_root / "session-type-overrides.json")
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _parse_annotation_text(text: str) -> dict:
    if not text:
        return {"pinned": False, "starred": False, "archived": False, "tags": []}
    return {
        "pinned": bool(ANNOTATION_FLAG_RES["pinned"].search(text)),
        "starred": bool(ANNOTATION_FLAG_RES["starred"].search(text)),
        "archived": bool(ANNOTATION_FLAG_RES["archived"].search(text)),
        "tags": TAGS_RE.findall(text) if "tags" in text else [],
    }


def annotations(native, cid):
    path = os.path.join(os.fspath(native), "annotations", cid + ".pbtxt")
    try:
        with open(path, encoding="utf-8", errors="replace") as stream:
            text = stream.read()
    except OSError:
        text = ""
    return _parse_annotation_text(text)


def classify(row, overrides, hist_cids, hist_prompts, canon_cache=None):
    cid = row["conversation_id"]
    if cid in overrides:
        return overrides[cid]
    for tag in row["tags"]:
        if tag.startswith("session:") and tag[8:] in TYPES:
            return tag[8:]
    if row["parent_conversation_id"].strip() or row["nesting_depth"] > 0:
        return "subagent"
    preview = row["preview"].strip()
    snippet = preview[:30]
    interactive = (
        bool(row["title"].strip())
        or row["last_user_input_step_index"] >= 0
        or cid in hist_cids
        or (
            bool(preview)
            and any(
                (wp, snippet) in hist_prompts
                or (_canonical_path(wp, canon_cache), snippet) in hist_prompts
                for wp in (row["workspace_paths"] or [""])
            )
        )
    )
    if row["battle_id"].strip() or row["group_id"].strip() or any(
        BRANCH_RE.search(row[key]) for key in ("title", "preview", "hist_first_prompt")
    ):
        return "branch"
    if not row["agent_name"].strip() and interactive:
        if any(
            any(part in path for part in ("/.gemini/antigravity-cli/worktrees/", "/worktrees/", "-worktrees/"))
            for path in row["workspace_paths"]
        ):
            return "branch"
    return "headless" if row["agent_name"].strip() or not interactive else "main"


def discover_sessions(gemini_home=None, state_root=None, cwd=None, include_empty=False, check_transcript=True, project=None):
    gemini_home = Path(gemini_home) if gemini_home is not None else default_gemini_home()
    state_root = Path(state_root) if state_root is not None else default_state_root()
    native = gemini_home / ".gemini/antigravity-cli"
    db_path = native / "conversation_summaries.db"
    if not db_path.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"file:{quote(str(db_path))}?mode=ro", uri=True, timeout=3.0)) as db:
            rows = db.execute("SELECT " + ",".join(COLUMNS) + " FROM conversation_summaries").fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise SessionError(f"cannot read native summary database: {exc}") from exc
    root, root_is_repo, non_local = _resolve_project_scope(project, cwd)
    canon_root = root if non_local else _canonical_path(root)
    root_prefix = root.rstrip("/") + "/"
    canon_root_prefix = canon_root.rstrip("/") + "/"
    canon_cache, wp_cache = {}, {}
    hist_cids, first, prompts = read_history(native, canon_cache)
    overrides = read_overrides(state_root)
    strings = _ui_strings()
    native_str = os.fspath(native)
    ann_dir = os.path.join(native_str, "annotations")
    brain_dir = os.path.join(native_str, "brain")
    db_path_str = str(db_path)
    try:
        with os.scandir(ann_dir) as entries:
            existing_anns: set[str] | None = {entry.name for entry in entries if entry.name.endswith(".pbtxt")}
    except OSError:
        existing_anns = None
    sessions = []
    cid_idx = COL_INDEX["conversation_id"]
    title_idx = COL_INDEX["title"]
    preview_idx = COL_INDEX["preview"]
    step_idx = COL_INDEX["step_count"]
    ws_idx = COL_INDEX["workspace_uris"]
    project_id_idx = COL_INDEX["project_id"]
    for raw in rows:
        cid = str(raw[cid_idx] or "")
        if not cid:
            continue
        title = str(raw[title_idx] or "")
        preview = str(raw[preview_idx] or "")
        step_count = number(raw[step_idx], 0)
        empty = step_count <= 0 and not title.strip() and not preview.strip()
        if empty and not include_empty:
            continue
        workspace_uris = str(raw[ws_idx] or "")
        cached_wp = wp_cache.get(workspace_uris)
        if cached_wp is None:
            wps = workspace_paths(workspace_uris)
            if wps and root:
                canon_wps = [_canonical_path(p, canon_cache) for p in wps]
                exact = (root in wps) or (bool(canon_root) and canon_root in canon_wps)
                subpath = (
                    bool(root_is_repo)
                    and not exact
                    and (
                        any(os.path.isabs(p) and p.startswith(root_prefix) for p in wps)
                        or (bool(canon_root) and any(os.path.isabs(cp) and cp.startswith(canon_root_prefix) for cp in canon_wps))
                    )
                )
            else:
                exact = False
                subpath = False
            cached_wp = (wps, exact, subpath)
            wp_cache[workspace_uris] = cached_wp
        wps, exact, subpath = cached_wp
        if non_local and root and not exact and str(raw[project_id_idx] or "").strip() == root:
            exact = True
        row = {
            col: number(val, INT_COLUMN_DEFAULTS[col]) if col in INT_COLUMN_DEFAULTS else str(val or "")
            for col, val in zip(COLUMNS, raw, strict=True)
        }
        last_modified_time = row["last_modified_time"]
        row.update(
            {
                "empty": empty,
                "workspace_paths": list(wps),
                "exact_match": exact,
                "subpath_match": subpath,
                "in_project": exact or subpath,
                "hist_first_prompt": first.get(cid, ""),
            }
        )
        if existing_anns is None or (cid + ".pbtxt") in existing_anns:
            row.update(annotations(native, cid))
        else:
            row["pinned"] = False
            row["starred"] = False
            row["archived"] = False
            row["tags"] = []
        row["type"] = classify(row, overrides, hist_cids, prompts, canon_cache)
        row["updated_timestamp"] = parse_timestamp(last_modified_time)
        row["db_path"] = db_path_str
        transcript_path = os.path.join(brain_dir, cid, ".system_generated", "logs", "transcript.jsonl")
        row["transcript_path"] = transcript_path
        row["transcript_exists"] = os.path.isfile(transcript_path) if check_transcript else False
        sessions.append(row)
    title_by_cid = {
        row["conversation_id"]: row["title"].strip()
        or (row["preview"].strip().splitlines()[0] if row["preview"].strip() else "")
        for row in sessions
    }
    for row in sessions:
        title, preview = row["title"].strip(), row["preview"].strip()
        if title or preview:
            row["display_title"] = title or preview.splitlines()[0]
        elif row["type"] == "subagent" or row["parent_conversation_id"].strip() or row["agent_name"].strip():
            parent_id, agent_name = row["parent_conversation_id"].strip(), row["agent_name"].strip()
            parent_title = title_by_cid.get(parent_id, "")
            parent_label = f"{parent_title} ({parent_id[:8]})" if parent_title else parent_id[:8]
            row["display_title"] = f"{agent_name or 'subagent'} ← {parent_label}" if parent_id else agent_name
        else:
            row["display_title"] = strings["untitled"]
    return sorted(sessions, key=lambda row: (row["updated_timestamp"], row["conversation_id"]), reverse=True)


def filter_sessions(sessions, project="all", types="all", query=""):
    allowed = set(types.split(",")) if isinstance(types, str) else set(types)
    if not allowed or not allowed <= {*TYPES, "all"}:
        raise SessionError("type must be main, branch, subagent, headless, all, or a comma-separated list")
    query = query.casefold().strip()
    return [
        row
        for row in sessions
        if (project == "all" or row["in_project"])
        and ("all" in allowed or row["type"] in allowed)
        and (
            not query
            or query
            in "\n".join(
                row[key]
                for key in (
                    "display_title",
                    "title",
                    "preview",
                    "conversation_id",
                    "workspace_uris",
                    "agent_name",
                    "hist_first_prompt",
                )
            ).casefold()
        )
    ]


def find_session(sessions, value):
    exact = [row for row in sessions if row["conversation_id"] == value]
    matches = exact or [row for row in sessions if row["conversation_id"].startswith(value)]
    if len(matches) != 1:
        raise SessionError(f"{'ambiguous' if matches else 'missing'} conversation ID: {value}")
    return matches[0]


def relative_time(stamp):
    seconds = max(0, datetime.now(timezone.utc).timestamp() - stamp)
    return (
        "just now"
        if seconds < 60
        else f"{int(seconds // 60)}m ago"
        if seconds < 3600
        else f"{int(seconds // 3600)}h ago"
        if seconds < 86400
        else f"{int(seconds // 86400)}d ago"
    )


def clip_line(text, width):
    output, used = [], 0
    for char in str(text):
        if unicodedata.category(char).startswith("C") or char in "\r\n\t":
            char = " "
        size = 0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if used + size > max(0, width):
            break
        output.append(char)
        used += size
    return "".join(output)


def display_width(text):
    return sum(0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1 for char in text)


class KeyReader:
    """Keep decoded characters and bytes following each escape sequence."""

    def __init__(self, fd):
        self.fd = fd
        self.pending = bytearray()
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def byte(self, timeout=None):
        if self.pending:
            value = bytes(self.pending[:1])
            del self.pending[:1]
            return value
        if timeout is not None and not select.select([self.fd], [], [], timeout)[0]:
            return b""
        try:
            return os.read(self.fd, 1)
        except OSError:
            return b""

    def read(self):
        data = self.byte()
        if not data:
            return "cancel"
        if data == b"\x1b":
            next_byte = self.byte(0.025)
            if not next_byte:
                return "escape"
            if next_byte not in (b"[", b"O"):
                self.pending.extend(next_byte)
                return "escape"
            sequence = next_byte
            while len(sequence) < 12:
                byte = self.byte(0.025)
                if not byte:
                    break
                sequence += byte
                if 0x40 <= byte[0] <= 0x7E:
                    break
            return {
                b"[A": "up",
                b"OA": "up",
                b"[B": "down",
                b"OB": "down",
                b"[C": "right",
                b"OC": "right",
                b"[D": "left",
                b"OD": "left",
                b"[5~": "pageup",
                b"[6~": "pagedown",
                b"[Z": "backtab",
                b"OQ": "tag",
                b"[12~": "tag",
                b"OR": "scope",
                b"[13~": "scope",
            }.get(sequence, "unknown")
        controls = {
            b"\r": "enter",
            b"\n": "enter",
            b"\t": "tab",
            b"\x10": "scope",
            b"\x02": "tag",
            b"\x15": "clear",
            b"\x7f": "backspace",
            b"\x08": "backspace",
            b"\x03": "cancel",
            b"\x04": "cancel",
        }
        if data in controls:
            return controls[data]
        char = self.decoder.decode(data)
        while not char:
            data = self.byte()
            if not data:
                return "cancel"
            char = self.decoder.decode(data)
        return ("text", char) if char.isprintable() else "unknown"


def strip_native_flag(argv: list[str]) -> tuple[bool, list[str]]:
    """Return (had_native, argv_without_native) respecting `--` separator."""
    cleaned = []
    found = False
    after_sep = False
    for arg in argv:
        if not after_sep and arg == "--":
            after_sep = True
            cleaned.append(arg)
        elif not after_sep and arg == "--native":
            found = True
        else:
            cleaned.append(arg)
    return found, cleaned


def _resolve_local_project_dir(value: str, cwd=None) -> str | None:
    if not value or value in ("all", "current"):
        return None
    try:
        path = Path(os.path.expanduser(value))
        if not path.is_absolute():
            base = Path(cwd).expanduser() if cwd is not None else Path.cwd()
            path = base / path
        if path.is_dir():
            return str(_logical_path(path))
    except OSError:
        return None
    return None


def _resolve_project_scope(project: str | None, cwd=None) -> tuple[str, bool, bool]:
    base_cwd = Path(cwd).expanduser() if cwd is not None else Path.cwd()
    if project is None or project in ("all", "current"):
        root = normalize_path(str(resolve_project_root(base_cwd)))
        return root, bool(root) and os.path.isabs(root) and (Path(root) / ".git").exists(), False
    local_dir = _resolve_local_project_dir(project, base_cwd)
    if local_dir is not None:
        root = normalize_path(str(resolve_project_root(local_dir)))
        return root, bool(root) and os.path.isabs(root) and (Path(root) / ".git").exists(), False
    norm_proj = normalize_path(os.path.expanduser(project))
    if norm_proj and os.path.isabs(norm_proj):
        root = normalize_path(str(resolve_project_root(norm_proj)))
        return root, bool(root) and os.path.isabs(root) and (Path(root) / ".git").exists(), False
    return norm_proj, False, True


def _is_local_project_dir(value: str, cwd=None) -> bool:
    return _resolve_local_project_dir(value, cwd) is not None


def resolve_resume_picker_args(clean_argv: list[str], cwd=None) -> tuple[bool, dict, list[str]]:
    """Recognize only interactive, ID-less resume while preserving native argv."""
    options = {"--all", "--current", "--include-empty", "--project", "--type", "--query"}
    flag_only_options = {"--all", "--current", "--include-empty"}
    required_values = BATCH_VALUE_FLAGS - {"-r", "--resume"}
    value_flags = required_values | {"--type", "--query", "--project"}
    blocked = False
    has_remote_agent = False
    bare_indices = set()
    first_resume = clean_argv[:1] == ["resume"]
    i = 0
    while i < len(clean_argv):
        arg = clean_argv[i]
        if arg == "--":
            break
        if arg == "--remote-agent":
            has_remote_agent = True
        elif arg.startswith("--remote-agent="):
            if arg.partition("=")[2].strip().lower() not in ("0", "false", "no"):
                has_remote_agent = True
        if (
            arg in BATCH_FLAGS
            or arg.startswith(BATCH_PREFIXES)
            or arg in PASSTHROUGH_FIRST_ARGS
            or arg in ("--native", "--continue", "--conversation", "-c")
            or arg.startswith("--conversation=")
        ):
            blocked = True
        if arg.startswith(("-r=", "--resume=")):
            blocked = True
        if arg in ("-r", "--resume"):
            if i + 1 < len(clean_argv) and not clean_argv[i + 1].startswith("-"):
                blocked = True
                i += 2
                continue
            bare_indices.add(i)
            i += 1
            continue
        flag_name, sep, _ = arg.partition("=")
        if arg.startswith("-"):
            if not sep and flag_name in value_flags:
                i += 2
            else:
                i += 1
            continue
        if i == 0 and first_resume:
            i += 1
            continue
        blocked = True
        break
    if blocked or not (first_resume or bare_indices):
        return False, {}, clean_argv
    picker, remaining = {}, []
    i = 1 if first_resume else 0
    while i < len(clean_argv):
        arg = clean_argv[i]
        if arg == "--":
            remaining.extend(clean_argv[i:])
            break
        if i in bare_indices:
            i += 1
            continue
        key, equal, value = arg.partition("=")
        if key in options:
            if key in flag_only_options:
                if equal:
                    raise SessionError(f"{key} takes no value")
                picker[key[2:].replace("-", "_")] = True
            else:
                if not equal:
                    if i + 1 >= len(clean_argv):
                        raise SessionError(f"{key} requires a value")
                    i += 1
                    value = clean_argv[i]
                if key == "--project":
                    local_dir = None if (has_remote_agent or value in ("all", "current")) else _resolve_local_project_dir(value, cwd)
                    if has_remote_agent or (value not in ("all", "current") and local_dir is None):
                        if equal:
                            remaining.append(arg)
                        else:
                            remaining.extend((key, value))
                    else:
                        picker["project"] = local_dir if local_dir is not None else value
                else:
                    picker[key[2:]] = value
        else:
            remaining.append(arg)
            if not equal and key in required_values and i + 1 < len(clean_argv):
                i += 1
                remaining.append(clean_argv[i])
        i += 1
    return True, picker, remaining


def run_picker(
    *,
    cwd=None,
    gemini_home=None,
    state_root=None,
    project="current",
    type="main",
    query="",
    all=False,
    include_empty=False,
):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise InteractiveTerminalRequired(
            "interactive terminal required for resume picker; use agy-sessions list --json or agy --conversation <id>"
        )
    cwd = Path(cwd or Path.cwd())
    state_root = Path(state_root) if state_root is not None else default_state_root()
    project = "all" if all else project
    root_str, _, non_local_project = _resolve_project_scope(project, cwd)
    scope = "all" if project == "all" else "current"
    if type not in (*TYPES, "all"):
        raise SessionError("picker requires one session type")
    terminal = None
    try:
        terminal = open("/dev/tty", "r+b", buffering=0)
        input_fd = output_fd = terminal.fileno()
    except OSError:
        input_fd, output_fd = sys.stdin.fileno(), sys.stdout.fileno()
    try:
        old = termios.tcgetattr(input_fd)
    except BaseException:
        if terminal is not None:
            terminal.close()
        raise
    index, status = 0, ""
    reader = KeyReader(input_fd)
    prior_sigterm = None
    prior_sighup = None
    raw_mode = False
    alt_screen = False
    cleaning_up = False
    strings = _ui_strings()
    labels = strings["labels"]
    short_labels = strings["short_labels"]

    def write(value):
        data = value.encode("utf-8")
        view = memoryview(data)
        while view:
            try:
                written = os.write(output_fd, view)
            except InterruptedError:
                continue
            if written <= 0:
                break
            view = view[written:]

    def write_bounded(value, timeout=0.1):
        data = value.encode("utf-8")
        view = memoryview(data)
        deadline = time.monotonic() + timeout
        changed_blocking = False
        try:
            if os.get_blocking(output_fd):
                os.set_blocking(output_fd, False)
                changed_blocking = True
            while view:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    _, writable, _ = select.select([], [output_fd], [], remaining)
                except InterruptedError:
                    continue
                if not writable:
                    break
                try:
                    written = os.write(output_fd, view)
                except InterruptedError:
                    continue
                except BlockingIOError:
                    time.sleep(min(0.005, max(0.0, deadline - time.monotonic())))
                    continue
                if written <= 0:
                    break
                view = view[written:]
        except OSError:
            pass
        finally:
            if changed_blocking:
                try:
                    os.set_blocking(output_fd, True)
                except OSError:
                    pass

    def terminate_picker(signum, _frame):
        if not cleaning_up:
            raise SystemExit(128 + signum)

    try:
        sessions = discover_sessions(gemini_home, state_root, cwd, include_empty, check_transcript=False, project=project)
        prior_sigterm = signal.signal(signal.SIGTERM, terminate_picker)
        if hasattr(signal, "SIGHUP") and signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
            prior_sighup = signal.signal(signal.SIGHUP, terminate_picker)
        raw_mode = True
        tty.setraw(input_fd, when=termios.TCSANOW)
        alt_screen = True
        write("\x1b[?1049h\x1b[?25l")
        while True:
            try:
                size = os.get_terminal_size(output_fd)
                width, height = max(1, size.columns - 1), max(1, size.lines)
            except OSError:
                width, height = 79, 24
            page = max(1, height - 8)
            scoped = filter_sessions(sessions, scope, "all", query)
            visible = filter_sessions(scoped, "all", type)
            index = min(max(0, index), max(0, len(visible) - 1))
            selected = visible[index] if visible else None
            counts = {kind: sum(row["type"] == kind for row in scoped) for kind in TYPES}
            counts["all"] = len(scoped)
            scope_text = strings["all_projects"] if scope == "all" else (root_str if non_local_project else (Path(root_str).name or "/"))
            lines = [
                f"{strings['panel_title']}  [{strings['project_label']}: {scope_text}]",
                " ".join(f"[{'● ' if kind == type else ''}{labels[kind]} ({counts[kind]})]" for kind in (*TYPES, "all")),
                strings["search_prefix"] + query + "█" + strings["search_hint"],
            ]
            start = (index // page) * page
            for offset, row in enumerate(visible[start : start + page], start):
                name = row["display_title"]
                project_name = (
                    " [" + clip_line(Path(row["workspace_paths"][0]).name, max(0, min(24, width // 4) - 2)) + "]"
                    if scope == "all" and row["workspace_paths"]
                    else ""
                )
                prefix = f"{'>' if offset == index else ' '} {'★' if row['starred'] or row['pinned'] else ' '} [{short_labels[row['type']]}] "
                suffix = f"{project_name}  {row['step_count']}{strings['steps_unit']}  {relative_time(row['updated_timestamp'])}  {row['conversation_id'][:8]}"
                line = prefix + clip_line(name, max(0, width - display_width(prefix) - display_width(suffix))) + suffix
                lines.append((line, offset == index))
            if not visible:
                lines.append(strings["no_matches"])
            while len(lines) < max(3, height - 5):
                lines.append("")
            lines.extend(
                [
                    strings["id_label"] + (selected["conversation_id"] if selected else ""),
                    strings["ws_label"]
                    + (", ".join(selected["workspace_paths"]) if selected else "")
                    + "  "
                    + strings["preview_label"]
                    + (selected["preview"].splitlines()[0] if selected and selected["preview"] else ""),
                    status,
                    strings["help_bar"],
                ]
            )
            rendered = []
            for line in lines[:height]:
                text, highlight = line if isinstance(line, tuple) else (line, False)
                value = clip_line(text, width)
                rendered.append(("\x1b[7m" + value + "\x1b[0m") if highlight else value)
            write("\x1b[H\x1b[2J" + "\r\n".join(rendered))
            key = reader.read()
            if key in ("cancel", "escape"):
                if key == "escape" and query:
                    query, index = "", 0
                    continue
                return None
            if key == "enter" and selected:
                return selected["conversation_id"]
            if key in ("up", "down", "pageup", "pagedown") or (not query and key in ("left", "right")):
                index += {"up": -1, "down": 1, "pageup": -page, "pagedown": page, "left": -page, "right": page}[key]
            elif key in ("tab", "backtab"):
                types_order = (*TYPES, "all")
                type, index = types_order[(types_order.index(type) + (1 if key == "tab" else -1)) % len(types_order)], 0
            elif key == "scope":
                scope, index = ("current" if scope == "all" else "all"), 0
            elif key == "tag" and selected:
                kind = "branch" if selected["type"] == "main" else "main"
                save_override(state_root, selected["conversation_id"], kind)
                sessions = discover_sessions(gemini_home, state_root, cwd, include_empty, check_transcript=False, project=project)
                status = strings["tagged_fmt"].format(short_id=selected["conversation_id"][:8], label=labels[kind])
            elif key == "clear":
                query, index = "", 0
            elif key == "backspace":
                query, index = query[:-1], 0
            elif isinstance(key, tuple):
                query, index = query + key[1], 0
    finally:
        cleaning_up = True
        try:
            if raw_mode:
                try:
                    termios.tcsetattr(input_fd, termios.TCSANOW, old)
                except (OSError, termios.error):
                    pass
            if alt_screen:
                write_bounded("\x1b[0m\x1b[?25h\x1b[?1049l")
        finally:
            if prior_sigterm is not None:
                signal.signal(signal.SIGTERM, prior_sigterm)
            if prior_sighup is not None:
                signal.signal(signal.SIGHUP, prior_sighup)
            if terminal is not None:
                try:
                    terminal.close()
                except OSError:
                    pass


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for command in ("list", "show", "tag", "pick", "intercept-exec", "should-intercept"):
        sub = subs.add_parser(command)
        sub.add_argument("--gemini-home", type=Path, default=None)
        sub.add_argument("--state-root", type=Path, default=None)
        sub.add_argument("--cwd", type=Path, default=Path.cwd())
        if command in ("list", "show", "tag", "pick", "should-intercept"):
            sub.add_argument("--json", action="store_true")
        if command in ("list", "pick"):
            sub.add_argument("--project", default="current" if command == "pick" else "all")
            sub.add_argument("--all", action="store_true")
            sub.add_argument("--current", action="store_true")
            sub.add_argument("--type", default="main" if command == "pick" else "all")
            sub.add_argument("--query", default="")
            sub.add_argument("--include-empty", action="store_true")
            if command == "list":
                sub.add_argument("--limit", type=int, default=50)
            else:
                sub.add_argument("--exec", dest="execute", action="store_true")
                sub.add_argument("agy_args", nargs=argparse.REMAINDER)
        elif command in ("intercept-exec", "should-intercept"):
            sub.add_argument("agy_args", nargs=argparse.REMAINDER)
        else:
            sub.add_argument("id_or_prefix")
            if command == "tag":
                sub.add_argument("type", choices=(*TYPES, "auto"))
    return parser


def _exec_native(args: list[str]) -> None:
    agy_bin = resolve_native_agy()
    os.execvp(agy_bin, [agy_bin, *args])


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    is_entry = bool(os.environ.get("AGY_SESSION_FILTER_ENTRY"))
    if not argv:
        argv = (["pick", "--exec"] if is_tty else ["list"]) if is_entry else ["pick"]
    elif argv[0].startswith("-") and argv[0] not in ("-h", "--help"):
        if is_entry and "--exec" not in argv and (
            not is_tty
            or "--json" in argv
            or any(arg == "--limit" or arg.startswith("--limit=") for arg in argv)
        ):
            argv.insert(0, "list")
        else:
            argv.insert(0, "pick")
    try:
        parser = build_parser()
        ns, unknown = parser.parse_known_args(argv)
        if unknown and not (ns.command == "pick" and ns.execute):
            parser.error("unrecognized arguments: " + " ".join(unknown))
        gemini_home = ns.gemini_home if ns.gemini_home is not None else default_gemini_home()
        state_root = ns.state_root if ns.state_root is not None else default_state_root()

        if ns.command == "should-intercept":
            raw_args = ns.agy_args[1:] if ns.agy_args[:1] == ["--"] else ns.agy_args
            has_native, stripped = strip_native_flag(raw_args)
            if has_native:
                out = {"intercept": False, "native_stripped": True, "args": stripped}
            else:
                should_pick, picker, remaining = resolve_resume_picker_args(raw_args, cwd=ns.cwd)
                out = {
                    "intercept": should_pick,
                    "native_stripped": False,
                    "picker": picker,
                    "remaining": remaining,
                }
            print(json.dumps(out, ensure_ascii=False))
            return 0

        if ns.command == "intercept-exec":
            raw_args = ns.agy_args[1:] if ns.agy_args[:1] == ["--"] else ns.agy_args
            has_native, stripped = strip_native_flag(raw_args)
            if has_native:
                _exec_native(stripped)
                return 0
            should_pick, picker, remaining = resolve_resume_picker_args(raw_args, cwd=ns.cwd)
            if should_pick:
                project = (
                    "all"
                    if picker.get("all")
                    else "current"
                    if picker.get("current")
                    else picker.get("project", "current")
                )
                cid = run_picker(
                    cwd=ns.cwd,
                    gemini_home=gemini_home,
                    state_root=state_root,
                    project=project,
                    type=picker.get("type", "main"),
                    query=picker.get("query", ""),
                    include_empty=bool(picker.get("include_empty", False)),
                )
                if cid:
                    _exec_native(["--conversation", cid, *remaining])
                return 0
            _exec_native(raw_args)
            return 0

        if ns.command == "pick":
            cid = run_picker(
                cwd=ns.cwd,
                gemini_home=gemini_home,
                state_root=state_root,
                project="all" if ns.all else "current" if ns.current else ns.project,
                type=ns.type,
                query=ns.query,
                include_empty=ns.include_empty,
            )
            if cid:
                if ns.execute:
                    tail = ns.agy_args[1:] if ns.agy_args[:1] == ["--"] else ns.agy_args
                    extra = [*unknown, *tail]
                    _exec_native(["--conversation", cid, *extra])
                print(cid)
            return 0

        project = "all" if getattr(ns, "all", False) else "current" if getattr(ns, "current", False) else getattr(ns, "project", "all")
        sessions = discover_sessions(
            gemini_home,
            state_root,
            ns.cwd,
            getattr(ns, "include_empty", True),
            check_transcript=False,
            project=project,
        )
        if ns.command == "list":
            rows = filter_sessions(sessions, project, ns.type, ns.query)
            rows = rows[: ns.limit] if ns.limit > 0 else rows
            if ns.json:
                for row in rows:
                    row["transcript_exists"] = Path(row["transcript_path"]).is_file()
            result = {"count": len(rows), "project_filter": project, "type_filter": ns.type, "sessions": rows}
        else:
            row = find_session(sessions, ns.id_or_prefix)
            if ns.command == "show":
                row["transcript_exists"] = Path(row["transcript_path"]).is_file()
                result = dict(
                    row,
                    child_conversation_ids=[
                        child["conversation_id"] for child in sessions if child["parent_conversation_id"] == row["conversation_id"]
                    ],
                )
            else:
                save_override(state_root, row["conversation_id"], ns.type)
                result = {"conversation_id": row["conversation_id"], "override": ns.type}
        if ns.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif ns.command == "list":
            print("ID\tTYPE\tPROJECT\tSTEPS\tUPDATED\tTITLE / PREVIEW")
            for row in rows:
                print(
                    "\t".join(
                        [
                            row["conversation_id"],
                            row["type"],
                            ",".join(row["workspace_paths"]),
                            str(row["step_count"]),
                            relative_time(row["updated_timestamp"]),
                            clip_line(row["display_title"], 100),
                        ]
                    )
                )
        elif ns.command == "tag":
            print(f"{result['conversation_id']}: {ns.type}")
        else:
            for key, value in result.items():
                print(f"{key}: {json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value}")
        return 0
    except (SessionError, OSError, sqlite3.Error) as exc:
        print(f"agy-sessions: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
