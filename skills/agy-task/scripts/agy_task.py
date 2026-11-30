#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Compact stdlib JSON CLI for Agy task continuity."""
from __future__ import annotations

import contextlib, datetime as dt, errno, fcntl, hashlib, json, os, subprocess, sys, tempfile, time, uuid
from pathlib import Path
from typing import Any

SCHEMA, RESULT_SCHEMA = "agy-task/v1", "agy-task-result/v1"
STATE_REL, PRIVATE_REL = ".agents/active-commitments.json", ".agents/task-state"
LEGACY_KEYS = {"goal", "phase", "requirementsAnchor", "verbatimUserMust", "commitments", "hardRules",
               "ownerConversationId", "conversation_id"}
QUIET_LEGACY_KEYS = ("requirementsAnchor", "verbatimUserMust", "commitments")
GLOB_CHARS = set("*?[")
LOCK_TIMEOUT, LOCK_INTERVAL = 0.5, 0.02
READONLY_NO_STDIN = {"status", "list"}
HELP_FLAGS = {"help", "-h", "--help"}


class TaskError(Exception):
    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.code, self.message, self.detail = code, message, detail or {}


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def run_git(root: Path, args: list[str], check: bool = True) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    proc = subprocess.run(["git", "-C", str(root), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    if check and proc.returncode != 0:
        raise TaskError("git_error", proc.stderr.decode("utf-8", "replace").strip() or "git failed")
    return proc


def git_root(cwd: str | None = None) -> Path:
    proc = run_git(Path(cwd or os.getcwd()), ["rev-parse", "--show-toplevel"], check=False)
    if proc.returncode != 0:
        raise TaskError("not_git_repo", "current directory is not inside a Git repository")
    return Path(proc.stdout.decode("utf-8").strip()).resolve()


def normalize_rel(raw: Any, allow_dir: bool = False) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise TaskError("invalid_path", "path must be a non-empty string")
    s = raw.strip().replace("\\", "/")
    trailing = s.endswith("/")
    if s.startswith("/") or any(c in GLOB_CHARS for c in s):
        raise TaskError("invalid_path", f"concrete repo-relative path required (no globs): {raw}")
    parts = [p for p in s.split("/") if p not in ("", ".")]
    if not parts or ".." in parts or (trailing and not allow_dir):
        raise TaskError("invalid_path", f"invalid repo-relative path: {raw}")
    return "/".join(parts) + ("/" if trailing else "")


def safe_subpath(root: Path, rel: str, anchor: Path | None = None) -> Path:
    cur = root
    for part in normalize_rel(rel, allow_dir=True).rstrip("/").split("/"):
        cur = cur / part
        if cur.is_symlink():
            raise TaskError("external_or_symlink", f"symlink refused: {rel}")
    try:
        cur.resolve().relative_to((anchor or root).resolve())
    except ValueError as exc:
        raise TaskError("external_or_symlink", f"path outside allowed root: {rel}") from exc
    return cur


def state_paths(root: Path) -> tuple[Path, Path, Path]:
    agents = safe_subpath(root, ".agents")
    return agents, safe_subpath(root, STATE_REL, agents), safe_subpath(root, PRIVATE_REL, agents)


def ensure_dir(path: Path, mode: int | None = None) -> None:
    missing: list[Path] = []
    cur = path
    while not cur.exists():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    for d in reversed(missing):
        d.mkdir(mode=mode if mode is not None else 0o777, exist_ok=True)
        if mode is not None:
            os.chmod(d, mode)


def atomic_write_bytes(target: Path, data: bytes, dir_mode: int | None = None) -> None:
    ensure_dir(target.parent, dir_mode)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    with contextlib.suppress(OSError):
        dfd = os.open(str(target.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def atomic_write_json(target: Path, obj: dict[str, Any]) -> None:
    atomic_write_bytes(target, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


@contextlib.contextmanager
def state_lock(root: Path, timeout: float = LOCK_TIMEOUT):
    agents, _, priv = state_paths(root)
    agents.mkdir(exist_ok=True)
    ensure_dir(priv, 0o700)
    fd = os.open(str(safe_subpath(root, f"{PRIVATE_REL}/.lock", priv)), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                    raise
                if time.monotonic() >= deadline:
                    raise TaskError("busy", "task state is busy (lock held by another process)")
                time.sleep(min(LOCK_INTERVAL, max(0.0, deadline - time.monotonic())))
        yield
    finally:
        if locked:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def is_internal(rel: str) -> bool:
    return rel == STATE_REL or rel == PRIVATE_REL or rel.startswith(PRIVATE_REL + "/")


def capture_git_state(root: Path) -> dict[str, Any]:
    hp = run_git(root, ["rev-parse", "HEAD"], check=False)
    head = hp.stdout.decode("utf-8").strip() if hp.returncode == 0 else ""
    tokens = run_git(root, ["status", "--porcelain=v1", "-z", "--untracked-files=all"]).stdout.split(b"\0")
    entries: dict[str, str] = {}
    i = 0
    while i < len(tokens):
        tok, i = tokens[i], i + 1
        if not tok:
            continue
        xy, path = tok[:2].decode("utf-8", "replace"), tok[3:].decode("utf-8", "surrogateescape")
        if not is_internal(path):
            entries[path] = xy
        if ("R" in xy or "C" in xy) and i < len(tokens):
            old, i = tokens[i].decode("utf-8", "surrogateescape"), i + 1
            if old and not is_internal(old):
                entries.setdefault(old, xy)
    for ctrl_dir, names in ((".agents", ("hooks.json", "mcp.json", "mcp_config.json", "routing.md")), (".codex", ("config.toml",))):
        d = root / ctrl_dir
        if d.is_symlink():
            entries.setdefault(ctrl_dir, "!!")
        elif d.is_dir():
            for name in names:
                p = d / name
                if p.is_symlink() or p.is_file():
                    entries.setdefault(f"{ctrl_dir}/{name}", "!!")
    mcp = root / ".mcp.json"
    if mcp.is_symlink() or mcp.is_file():
        entries.setdefault(".mcp.json", "!!")
    staged: dict[str, str] = {}
    if entries:
        for rec in run_git(root, ["ls-files", "--stage", "-z", "--", *sorted(entries)]).stdout.split(b"\0"):
            if b"\t" in rec:
                meta, pb = rec.split(b"\t", 1)
                parts = meta.decode("utf-8", "replace").split()
                if len(parts) >= 3:
                    staged[pb.decode("utf-8", "surrogateescape")] = f"{parts[0]}:{parts[1]}:{parts[2]}"
    files: dict[str, dict[str, str]] = {}
    for rel, xy in sorted(entries.items()):
        p = root / rel
        wt = ("symlink:" + os.readlink(p)) if p.is_symlink() else (
            sha256_file(p) if p.is_file() else ("DIR" if p.exists() else "MISSING"))
        files[rel] = {"xy": xy, "wt": wt, "idx": staged.get(rel, "")}
    return {"head": head, "files": files}


def diff_git_paths(baseline: dict[str, Any], current: dict[str, Any]) -> tuple[bool, list[str]]:
    bf, cf = baseline.get("files", {}), current.get("files", {})
    return baseline.get("head", "") == current.get("head", ""), [
        p for p in sorted(set(bf) | set(cf)) if bf.get(p) != cf.get(p)
    ]


def validate_scope(raw: Any) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise TaskError("invalid_scope", "scope must be a non-empty list of concrete repo paths")
    return sorted({normalize_rel(p, allow_dir=True) for p in raw})


def path_in_scope(rel: str, scope: list[str]) -> bool:
    return any((rel.startswith(s) if s.endswith("/") else rel == s) for s in scope)


def validate_checks(root: Path, raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict) or not raw:
        raise TaskError("invalid_checks", "checks must be a non-empty object of named checks")
    out: dict[str, dict[str, Any]] = {}
    for name, spec in raw.items():
        if (not isinstance(name, str) or not name.strip() or name.strip() in (".", "..")
                or "/" in name or "\\" in name or ".." in name
                or any(c in GLOB_CHARS for c in name) or not isinstance(spec, dict)):
            raise TaskError("invalid_checks", f"invalid check definition: {name!r}")
        argv, raw_in = spec.get("argv"), spec.get("inputs")
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
            raise TaskError("invalid_checks", f"check {name} requires non-empty string argv")
        if not isinstance(raw_in, list) or not raw_in:
            raise TaskError("invalid_checks", f"check {name} requires non-empty concrete inputs")
        raw_ev = spec.get("evidencePath")
        if raw_ev is not None:
            ev: str | None = normalize_rel(raw_ev)
            safe_subpath(root, ev)
        else:
            ev = None
            safe_subpath(root, f"{PRIVATE_REL}/evidence/{name}-tkt-000000000000.json")
        out[name] = {"argv": argv, "inputs": sorted({normalize_rel(p, allow_dir=True) for p in raw_in}), "evidencePath": ev}
    return out


def fingerprint_inputs(root: Path, inputs: list[str]) -> dict[str, str]:
    fps: dict[str, str] = {}
    for entry in inputs:
        p = safe_subpath(root, entry)
        if not p.is_dir():
            fps[entry] = "MISSING_DIR" if entry.endswith("/") else (sha256_file(p) if p.is_file() else "MISSING")
            continue
        found = False
        for dp, dns, fns in os.walk(p, followlinks=False):
            kept: list[str] = []
            for d in sorted(dns):
                sub = Path(dp) / d
                if sub.is_symlink():
                    raise TaskError("external_or_symlink", f"symlink refused: {sub.relative_to(root).as_posix()}")
                if d not in (".git", "__pycache__"):
                    kept.append(d)
            dns[:] = kept
            for fn in sorted(fns):
                fp = Path(dp) / fn
                rel = fp.relative_to(root).as_posix()
                safe_subpath(root, rel)
                fps[rel], found = sha256_file(fp), True
        if not found:
            fps[entry] = "EMPTY_DIR"
    return fps


def load_state(root: Path) -> tuple[str, dict[str, Any] | None, bytes | None, str | None]:
    sf = state_paths(root)[1]
    if not sf.exists():
        return "none", None, None, None
    raw = sf.read_bytes()
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return "corrupt", None, raw, f"invalid JSON: {exc}"
    if not isinstance(data, dict):
        return "corrupt", None, raw, "state root must be a JSON object"
    schema = data.get("schema")
    if schema == SCHEMA:
        if not data.get("taskId") or type(data.get("rev")) is not int:
            return "corrupt", None, raw, "v1 state missing taskId or integer rev"
        return "v1", data, raw, None
    if schema is not None:
        return "unknown_schema", None, raw, f"unsupported schema: {schema!r}"
    if "conversation_id" in data:
        owner = data.get("ownerConversationId")
        alias = data["conversation_id"]
        if (not isinstance(alias, str) or not alias.strip() or
                (owner is not None and (not isinstance(owner, str) or owner.strip() != alias.strip()))):
            return "corrupt", None, raw, "invalid or conflicting legacy conversation ownership"
        data["ownerConversationId"] = alias.strip()
    return ("legacy", data, raw, None) if any(k in data for k in LEGACY_KEYS) else ("unknown_schema", None, raw, "unrecognized JSON object")


def load_v1(root: Path) -> dict[str, Any]:
    kind, doc, _, err = load_state(root)
    if kind != "v1" or doc is None:
        raise TaskError("state_blocked", err or f"no active v1 task ({kind})")
    return doc


def sync_legacy_fields(doc: dict[str, Any]) -> None:
    stored = doc.get("storedRequirements")
    if doc.get("status") != "active" or bool(doc.get("ownerReleased")):
        if not isinstance(stored, dict):
            doc["storedRequirements"] = {k: doc[k] for k in QUIET_LEGACY_KEYS if k in doc}
        else:
            for k in QUIET_LEGACY_KEYS:
                if k in doc:
                    stored[k] = doc[k]
        for k in QUIET_LEGACY_KEYS:
            doc.pop(k, None)
    elif isinstance(stored, dict):
        for k in QUIET_LEGACY_KEYS:
            if k in stored and k not in doc:
                doc[k] = stored[k]
        doc.pop("storedRequirements", None)


def save_v1(root: Path, doc: dict[str, Any], bump_rev: bool = True) -> None:
    if bump_rev:
        doc["rev"] += 1
    doc["updatedAt"] = now_iso()
    if "conversation_id" in doc:
        doc["conversation_id"] = doc["ownerConversationId"]
    sync_legacy_fields(doc)
    atomic_write_json(state_paths(root)[1], doc)


def archive_task(root: Path, doc: dict[str, Any]) -> str:
    priv = state_paths(root)[2]
    target = safe_subpath(root, f"{PRIVATE_REL}/archive/{doc['taskId']}-r{doc['rev']}.json", priv)
    payload = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if target.exists():
        if target.read_bytes() == payload:
            return target.relative_to(root).as_posix()
        raise TaskError("archive_conflict", f"immutable archive already exists: {target.name}")
    atomic_write_bytes(target, payload, dir_mode=0o700)
    return target.relative_to(root).as_posix()


def list_archives(root: Path) -> list[dict[str, Any]]:
    priv = state_paths(root)[2]
    arch = priv / "archive"
    if not arch.exists():
        return []
    safe_subpath(root, f"{PRIVATE_REL}/archive", priv)
    items = []
    for p in sorted(arch.glob("*.json")):
        if p.is_symlink():
            raise TaskError("external_or_symlink", f"symlink in archive: {p.name}")
        items.append(json.loads(p.read_bytes().decode("utf-8")))
    return sorted(items, key=lambda d: (d.get("taskId", ""), int(d.get("rev", 0))))


def invalidate_tickets(doc: dict[str, Any], reason: str, check_name: str | None = None) -> int:
    n = 0
    for t in doc.get("tickets", {}).values():
        if t.get("status") == "pending" and (check_name is None or t.get("check") == check_name):
            t["status"], t["invalidReason"], n = "invalidated", reason, n + 1
    return n


def evaluate_checks(root: Path, doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for name, spec in doc.get("checks", {}).items():
        p = doc.get("proofs", {}).get(name)
        if not p:
            out[name] = {"status": "unrun", "evidencePath": spec.get("evidencePath")}
            continue
        base = {k: p.get(k) for k in ("ticketId", "evidencePath", "exitCode")}
        reason = (
            p.get("invalidReason")
            or ("requirement_revised" if p.get("reqRev") != doc.get("reqRev")
                else "owner_changed" if p.get("owner") != doc.get("ownerConversationId")
                else "argv_changed" if p.get("argv") != spec["argv"]
                else "input_drift_during_run" if p.get("inputDrift") else None)
        )
        if not reason:
            try:
                ev = safe_subpath(root, p["evidencePath"])
                if fingerprint_inputs(root, spec["inputs"]) != p.get("inputs"):
                    reason = "input_drift_after_record"
                elif not ev.is_file() or sha256_file(ev) != p.get("evidenceSha256"):
                    reason = "evidence_missing_or_changed"
                elif p.get("outputPath"):
                    op = safe_subpath(root, p["outputPath"])
                    if not op.is_file() or sha256_file(op) != p.get("outputSha256"):
                        reason = "output_missing_or_changed"
            except TaskError as exc:
                reason = exc.code
        rs = p.get("resultStatus")
        out[name] = (
            {**base, "status": "stale", "reason": reason, "recordedStatus": rs} if reason
            else ({**base, "status": rs} if rs in ("passed", "failed", "blocked")
                  else {**base, "status": "stale", "reason": "invalid_result_status"})
        )
    return out


def req_str(payload: dict[str, Any], key: str) -> str:
    val = payload.get(key)
    if not isinstance(val, str) or not val.strip():
        raise TaskError("missing_field", f"{key} must be a non-empty string")
    return val.strip()


def validate_verbatim(raw: Any) -> list[str]:
    if not isinstance(raw, list) or not raw or not all(isinstance(x, str) and x.strip() for x in raw):
        raise TaskError("invalid_field", "verbatimUserMust must be a non-empty list of strings")
    return [x.strip() for x in raw]


def validate_user_words(raw: Any) -> str | list[str]:
    if isinstance(raw, str):
        if not raw.strip():
            raise TaskError("invalid_field", "userWords must be a non-empty string or list of strings")
        return raw.strip()
    if isinstance(raw, list) and raw and all(isinstance(x, str) and x.strip() for x in raw):
        return [x.strip() for x in raw]
    raise TaskError("invalid_field", "userWords must be a non-empty string or list of strings")


def require_guard(doc: dict[str, Any], payload: dict[str, Any], check_owner: bool = True, active: bool = False) -> None:
    if payload.get("expectedTaskId") != doc.get("taskId"):
        raise TaskError("task_id_mismatch", f"expected taskId {doc.get('taskId')!r}")
    if type(payload.get("expectedRev")) is not int or payload.get("expectedRev") != doc.get("rev"):
        raise TaskError("rev_mismatch", f"expected rev {doc.get('rev')}", {"currentRev": doc.get("rev")})
    if check_owner:
        owner = req_str(payload, "owner")
        if doc.get("ownerReleased"):
            raise TaskError("owner_released", "task ownership was released; explicit handoff required")
        if owner != doc.get("ownerConversationId"):
            raise TaskError("owner_mismatch", f"active owner is {doc.get('ownerConversationId')!r}")
    if active and doc.get("status") != "active":
        st = doc.get("status")
        hint = "explicit reopen required" if st == "canceled" else "explicit resume required" if st == "paused" else "task is not active"
        raise TaskError("task_not_active", f"task is {st}; {hint}")


def can_replace(doc: dict[str, Any], owner: str) -> bool:
    return doc.get("ownerConversationId") == owner or bool(doc.get("ownerReleased")) or doc.get("status") in ("completed", "canceled")


def summary(d: dict[str, Any]) -> dict[str, Any]:
    return {k: d.get(k) for k in ("taskId", "rev", "reqRev", "status", "goal", "ownerConversationId", "updatedAt")}


def build_doc(root: Path, payload: dict[str, Any], base: dict[str, Any] | None = None) -> dict[str, Any]:
    src = base or {}
    goal, owner = payload.get("goal") or src.get("goal"), payload.get("owner") or src.get("ownerConversationId")
    if not isinstance(goal, str) or not goal.strip():
        raise TaskError("missing_field", "goal must be a non-empty string")
    if not isinstance(owner, str) or not owner.strip():
        raise TaskError("missing_field", "owner must be a non-empty string")
    v_raw = payload.get("verbatimUserMust") if "verbatimUserMust" in payload else src.get("verbatimUserMust")
    now = now_iso()
    doc = dict(src)
    doc.update({
        "schema": SCHEMA, "taskId": f"task-{uuid.uuid4().hex[:10]}", "rev": 1, "reqRev": 1, "status": "active",
        "goal": goal.strip(), "phase": str(payload.get("phase") or src.get("phase") or "active"),
        "requirementsAnchor": payload.get("requirementsAnchor") or src.get("requirementsAnchor") or goal.strip(),
        "verbatimUserMust": validate_verbatim([goal.strip()] if (v_raw is None and base is not None) else v_raw),
        "commitments": payload.get("commitments", src.get("commitments", [])),
        "ownerConversationId": owner.strip(), "ownerReleased": False,
        "nextAction": str(payload.get("nextAction", "")), "scope": validate_scope(payload.get("scope")),
        "checks": validate_checks(root, payload.get("checks")), "gitBaseline": capture_git_state(root),
        "tickets": {}, "proofs": {}, "correctionHistory": [], "createdAt": now, "updatedAt": now,
    })
    return doc


def cmd_status(root: Path, _payload: dict[str, Any]) -> dict[str, Any]:
    kind, doc, _, err = load_state(root)
    if kind == "none":
        return {"ok": True, "state": "none"}
    if kind == "legacy" and doc is not None:
        return {"ok": True, "state": "legacy_unadopted", "legacy": {k: doc[k] for k in LEGACY_KEYS if k in doc}}
    if kind != "v1" or doc is None:
        return {"ok": True, "state": kind, "blocked": True, "error": err}
    head_ok, changed = diff_git_paths(doc.get("gitBaseline", {}), capture_git_state(root))
    stored = doc.get("storedRequirements") if isinstance(doc.get("storedRequirements"), dict) else {}
    out: dict[str, Any] = {
        "ok": True, "state": doc["status"], "ownerReleased": bool(doc.get("ownerReleased")),
        **{k: doc.get(k) for k in ("taskId", "rev", "reqRev", "ownerConversationId", "goal", "phase",
                                   "nextAction", "scope")},
        **{k: (doc[k] if k in doc else stored.get(k)) for k in QUIET_LEGACY_KEYS},
        "correctionHistory": doc.get("correctionHistory", []),
        "checks": evaluate_checks(root, doc),
        "git": {"headMatches": head_ok, "changedPaths": changed,
                "outOfScopePaths": [p for p in changed if not path_in_scope(p, doc["scope"])]},
    }
    if "lastCorrection" in doc:
        out["lastCorrection"] = doc["lastCorrection"]
    return out


def cmd_list(root: Path, _payload: dict[str, Any]) -> dict[str, Any]:
    kind, doc, _, err = load_state(root)
    active = summary(doc) if (kind == "v1" and doc) else (None if kind == "none" else {"state": kind, "error": err})
    return {"ok": True, "active": active, "archives": [summary(d) for d in list_archives(root)]}


def cmd_adopt(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    with state_lock(root):
        kind, legacy, raw, err = load_state(root)
        if kind != "legacy" or legacy is None or raw is None:
            raise TaskError("adopt_blocked", err or f"cannot adopt state of kind {kind!r}")
        legacy_owner = legacy.get("ownerConversationId")
        legacy_owner = legacy_owner.strip() if isinstance(legacy_owner, str) else ""
        req_owner = req_str(payload, "owner") if "owner" in payload else ""
        target_owner = req_owner or legacy_owner
        if legacy_owner and target_owner and target_owner != legacy_owner and payload.get("confirmedOldEnded") is not True:
            raise TaskError("handoff_blocked", "adopting a legacy task bound to another owner requires confirmedOldEnded=true")
        doc = build_doc(root, payload, base=legacy)
        if "conversation_id" in doc:
            doc["conversation_id"] = doc["ownerConversationId"]
        _, sf, priv = state_paths(root)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        while True:
            bak = safe_subpath(root, f"{PRIVATE_REL}/legacy-backups/{stamp}-{uuid.uuid4().hex[:8]}-active-commitments.json.bak", priv)
            if not bak.exists():
                break
        atomic_write_bytes(bak, raw, dir_mode=0o700)
        atomic_write_json(sf, doc)
        return {"ok": True, "taskId": doc["taskId"], "rev": 1, "reqRev": 1, "backupPath": bak.relative_to(root).as_posix()}


def cmd_start(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    with state_lock(root):
        kind, cur, _, err = load_state(root)
        if kind in ("corrupt", "unknown_schema", "legacy"):
            raise TaskError("state_blocked", err or "adopt existing legacy state explicitly first")
        owner, archived = req_str(payload, "owner"), None
        if kind == "v1" and cur is not None:
            require_guard(cur, payload, check_owner=False)
            if not can_replace(cur, owner):
                raise TaskError("owner_mismatch", "active task belongs to another owner; release or handoff first")
            archived = archive_task(root, cur)
        doc = build_doc(root, payload)
        atomic_write_json(state_paths(root)[1], doc)
        return {"ok": True, "taskId": doc["taskId"], "rev": 1, "reqRev": 1, "archived": archived}


def cmd_progress(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    with state_lock(root):
        doc = load_v1(root)
        require_guard(doc, payload, active=True)
        bad = {"goal", "requirementsAnchor", "verbatimUserMust", "commitments", "scope", "checks"} & set(payload)
        if bad:
            raise TaskError("use_correct", f"progress changes phase/nextAction only; use correct for {sorted(bad)}")
        if "phase" not in payload and "nextAction" not in payload:
            raise TaskError("missing_field", "provide phase and/or nextAction")
        if "phase" in payload:
            doc["phase"] = req_str(payload, "phase")
        if "nextAction" in payload:
            if not isinstance(payload["nextAction"], str):
                raise TaskError("invalid_field", "nextAction must be a string")
            doc["nextAction"] = payload["nextAction"]
        save_v1(root, doc)
        return {"ok": True, "taskId": doc["taskId"], "rev": doc["rev"], "reqRev": doc["reqRev"], "phase": doc["phase"], "nextAction": doc["nextAction"]}


def cmd_correct(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    with state_lock(root):
        doc = load_v1(root)
        require_guard(doc, payload, active=True)
        reason = req_str(payload, "reason") if "reason" in payload else None
        user_words = validate_user_words(payload["userWords"]) if "userWords" in payload else None
        if reason is None and user_words is None and "verbatimUserMust" not in payload:
            raise TaskError("missing_field", "correction requires explicit reason, userWords, or verbatimUserMust")
        updates: dict[str, Any] = {}
        for key, fn in (("goal", lambda _: req_str(payload, "goal")), ("phase", lambda _: req_str(payload, "phase")),
                        ("requirementsAnchor", lambda v: v), ("commitments", lambda v: v),
                        ("verbatimUserMust", validate_verbatim), ("scope", validate_scope),
                        ("checks", lambda v: validate_checks(root, v))):
            if key in payload:
                updates[key] = fn(payload[key])
        if "nextAction" in payload:
            if not isinstance(payload["nextAction"], str):
                raise TaskError("invalid_field", "nextAction must be a string")
            updates["nextAction"] = payload["nextAction"]
        prev_req_rev = doc["reqRev"]
        prev_verbatim = list(doc.get("verbatimUserMust", []))
        prev_goal, prev_anchor = doc.get("goal"), doc.get("requirementsAnchor")
        if "requirementsAnchor" not in updates:
            if "verbatimUserMust" in updates:
                updates["requirementsAnchor"] = "; ".join(updates["verbatimUserMust"])
            elif "goal" in updates:
                updates["requirementsAnchor"] = updates["goal"]
        doc.update(updates)
        doc["reqRev"] += 1
        inv = invalidate_tickets(doc, "correction")
        entry: dict[str, Any] = {
            "reqRev": doc["reqRev"], "previousReqRev": prev_req_rev, "at": now_iso(),
            "previousVerbatimUserMust": prev_verbatim, "activeVerbatimUserMust": list(doc["verbatimUserMust"]),
            "changedFields": sorted(updates),
        }
        if reason is not None:
            entry["reason"] = reason
        if user_words is not None:
            entry["userWords"] = user_words
        if prev_goal != doc.get("goal"):
            entry["previousGoal"] = prev_goal
        if prev_anchor != doc.get("requirementsAnchor"):
            entry["previousRequirementsAnchor"] = prev_anchor
        doc.setdefault("correctionHistory", []).append(entry)
        doc["lastCorrection"] = entry
        save_v1(root, doc)
        return {"ok": True, "taskId": doc["taskId"], "rev": doc["rev"], "reqRev": doc["reqRev"],
                "invalidatedTickets": inv, "lastCorrection": entry}


def cmd_state(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    with state_lock(root):
        doc = load_v1(root)
        op, inv, inv_proofs = req_str(payload, "op"), 0, 0
        if op == "handoff":
            require_guard(doc, payload, check_owner=False)
            new_owner = req_str(payload, "newOwner")
            if not doc.get("ownerReleased") and payload.get("confirmedOldEnded") is not True:
                raise TaskError("handoff_blocked", "handoff requires prior release or confirmedOldEnded=true")
            doc["ownerConversationId"], doc["ownerReleased"] = new_owner, False
            inv = invalidate_tickets(doc, "handoff")
        elif op in ("pause", "cancel", "resume", "reopen", "release"):
            require_guard(doc, payload, check_owner=True)
            st = doc["status"]
            trans = {"pause": ({"active"}, "paused"), "cancel": ({"active", "paused"}, "canceled"),
                     "resume": ({"paused"}, "active")}
            if op == "release":
                doc["ownerReleased"] = True
                inv = invalidate_tickets(doc, "release")
            elif op == "reopen":
                if st != "canceled":
                    raise TaskError("invalid_transition", f"cannot reopen from {st}")
                doc["status"] = "active"
                inv = invalidate_tickets(doc, "reopen")
                for proof in doc.get("proofs", {}).values():
                    proof["invalidReason"], inv_proofs = "reopened", inv_proofs + 1
            elif st in trans[op][0]:
                doc["status"] = trans[op][1]
                if op in ("pause", "cancel"):
                    inv = invalidate_tickets(doc, op)
            else:
                raise TaskError("invalid_transition", f"cannot {op} from {st}")
        else:
            raise TaskError("invalid_op", f"unsupported state op: {op!r}")
        save_v1(root, doc)
        out: dict[str, Any] = {
            "ok": True, "taskId": doc["taskId"], "rev": doc["rev"], "status": doc["status"],
            "ownerConversationId": doc["ownerConversationId"], "ownerReleased": bool(doc.get("ownerReleased")),
            "invalidatedTickets": inv,
        }
        if op == "reopen":
            out["invalidatedProofs"] = inv_proofs
        return out


def cmd_restore(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    with state_lock(root):
        kind, cur, _, err = load_state(root)
        if kind in ("corrupt", "unknown_schema", "legacy"):
            raise TaskError("state_blocked", err or "adopt existing legacy state explicitly first")
        target_id, owner = req_str(payload, "taskId"), req_str(payload, "owner")
        matches = [d for d in list_archives(root) if d.get("taskId") == target_id]
        if not matches:
            raise TaskError("not_found", f"no archived task found for {target_id!r}")
        latest, archived = max(matches, key=lambda d: int(d["rev"])), None
        if kind == "v1" and cur is not None:
            if cur["taskId"] == target_id:
                raise TaskError("already_active", f"task {target_id!r} is already loaded")
            require_guard(cur, payload, check_owner=False)
            if not can_replace(cur, owner):
                raise TaskError("owner_mismatch", "active task belongs to another owner; release or handoff first")
            archived = archive_task(root, cur)
        restored = json.loads(json.dumps(latest))
        if restored.get("ownerConversationId") != owner:
            if not restored.get("ownerReleased") and payload.get("confirmedOldEnded") is not True:
                raise TaskError("handoff_blocked", "restoring another owner's unreleased task requires confirmedOldEnded=true")
            restored["ownerConversationId"], restored["ownerReleased"] = owner, False
        inv = invalidate_tickets(restored, "restored")
        restored["rev"] = int(latest["rev"]) + 1
        save_v1(root, restored, bump_rev=False)
        return {"ok": True, "taskId": restored["taskId"], "rev": restored["rev"], "reqRev": restored["reqRev"],
                "status": restored["status"], "ownerConversationId": restored["ownerConversationId"],
                "archivedPrevious": archived, "invalidatedTickets": inv}


def cmd_prepare(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    with state_lock(root):
        doc = load_v1(root)
        require_guard(doc, payload, active=True)
        check_name = req_str(payload, "check")
        spec = doc.get("checks", {}).get(check_name)
        if not spec:
            raise TaskError("unknown_check", f"check {check_name!r} is not declared")
        inv = invalidate_tickets(doc, "superseded", check_name=check_name)
        tickets = doc.setdefault("tickets", {})
        _, _, priv = state_paths(root)
        if spec.get("evidencePath"):
            while True:
                tid = f"tkt-{uuid.uuid4().hex[:12]}"
                if tid not in tickets:
                    break
            ev_rel, out_rel = spec["evidencePath"], None
        else:
            ensure_dir(priv / "evidence", 0o700)
            while True:
                tid = f"tkt-{uuid.uuid4().hex[:12]}"
                ev_rel = f"{PRIVATE_REL}/evidence/{check_name}-{tid}.json"
                out_rel = f"{PRIVATE_REL}/evidence/{check_name}-{tid}.log"
                if (tid not in tickets
                        and not safe_subpath(root, ev_rel, priv).exists()
                        and not safe_subpath(root, out_rel, priv).exists()):
                    break
        lock_file = priv / ".lock"
        os.utime(lock_file, None)
        prep_mtime_ns = lock_file.stat().st_mtime_ns
        tkt_doc: dict[str, Any] = {
            "ticketId": tid, "check": check_name, "argv": spec["argv"], "evidencePath": ev_rel,
            "reqRev": doc["reqRev"], "owner": doc["ownerConversationId"],
            "beforeInputs": fingerprint_inputs(root, spec["inputs"]), "preparedMtimeNs": prep_mtime_ns,
            "status": "pending", "createdAt": now_iso(),
        }
        if out_rel is not None:
            tkt_doc["outputPath"] = out_rel
        tickets[tid] = tkt_doc
        save_v1(root, doc)
        resp: dict[str, Any] = {
            "ok": True, "ticketId": tid, "check": check_name, "argv": spec["argv"], "evidencePath": ev_rel,
            "reqRev": doc["reqRev"], "owner": doc["ownerConversationId"], "rev": doc["rev"], "invalidatedTickets": inv,
        }
        if out_rel is not None:
            resp["outputPath"] = out_rel
        return resp


def cmd_record(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    with state_lock(root):
        doc = load_v1(root)
        require_guard(doc, payload, active=True)
        tid = req_str(payload, "ticketId")
        ticket = doc.get("tickets", {}).get(tid)
        if not ticket or ticket.get("status") != "pending":
            raise TaskError("ticket_invalid", f"pending ticket {tid!r} not found")
        spec = doc.get("checks", {}).get(ticket["check"])
        if ticket.get("owner") != doc["ownerConversationId"] or ticket.get("reqRev") != doc["reqRev"] or not spec or spec["argv"] != ticket["argv"]:
            raise TaskError("stale_ticket", "ticket no longer matches owner, requirement version, or check argv")
        ev_rel = ticket["evidencePath"]
        if "evidencePath" in payload and normalize_rel(payload["evidencePath"]) != ev_rel:
            raise TaskError("evidence_mismatch", "evidencePath does not match declared ticket path")
        ev_path = safe_subpath(root, ev_rel)
        if not ev_path.is_file():
            raise TaskError("missing_evidence", f"evidence file not found: {ev_rel}")
        ev_bytes = ev_path.read_bytes()
        try:
            res = json.loads(ev_bytes.decode("utf-8"))
        except Exception as exc:
            raise TaskError("invalid_result", f"evidence must be valid JSON: {exc}") from exc
        if (not isinstance(res, dict) or res.get("schema") != RESULT_SCHEMA
                or res.get("ticketId") != tid or res.get("argv") != ticket["argv"] or type(res.get("exitCode")) is not int):
            raise TaskError("invalid_result", "result JSON must match schema, ticketId, argv and integer exitCode")
        raw_st, ec = res.get("status"), res["exitCode"]
        if raw_st == "blocked":
            rstat = "blocked"
        elif raw_st in (None, "passed") and ec == 0:
            rstat = "passed"
        elif raw_st in (None, "failed") and (ec != 0 or raw_st == "failed"):
            rstat = "failed"
        else:
            raise TaskError("invalid_result", "result status conflicts with exitCode")
        out_rel, out_sha = res.get("outputPath"), None
        if out_rel is not None:
            out_rel = normalize_rel(out_rel)
            if ticket.get("outputPath") and out_rel != ticket["outputPath"]:
                raise TaskError("output_mismatch", "outputPath does not match declared ticket path")
            if out_rel == ev_rel:
                raise TaskError("invalid_result", "outputPath must be distinct from evidencePath")
            op = safe_subpath(root, out_rel)
            if not op.is_file():
                raise TaskError("invalid_result", f"outputPath missing: {out_rel}")
            prep_ns = ticket.get("preparedMtimeNs")
            if isinstance(prep_ns, int) and op.stat().st_mtime_ns < prep_ns:
                raise TaskError("stale_output", f"outputPath predates ticket preparation: {out_rel}")
            out_sha = sha256_file(op)
        elif rstat == "passed":
            raise TaskError("missing_output", "passing result requires fresh outputPath produced after prepare")
        elif not any(isinstance(res.get(k), str) and res[k].strip() for k in ("stdout", "stderr")):
            raise TaskError("invalid_result", "native output evidence (stdout/stderr or outputPath) required")
        after = fingerprint_inputs(root, spec["inputs"])
        drifted = after != ticket["beforeInputs"]
        ticket["status"] = "recorded"
        doc.setdefault("proofs", {})[ticket["check"]] = {
            "ticketId": tid, "check": ticket["check"], "reqRev": ticket["reqRev"], "owner": doc["ownerConversationId"],
            "argv": res["argv"], "exitCode": ec, "resultStatus": rstat, "evidencePath": ev_rel,
            "evidenceSha256": "sha256:" + hashlib.sha256(ev_bytes).hexdigest(), "outputPath": out_rel,
            "outputSha256": out_sha, "inputDrift": drifted, "inputs": after, "recordedAt": now_iso(),
        }
        save_v1(root, doc)
        return {"ok": True, "rev": doc["rev"], "check": ticket["check"], "resultStatus": rstat, "inputDrift": drifted}


def cmd_finish(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    with state_lock(root):
        doc = load_v1(root)
        if doc.get("status") == "completed":
            require_guard(doc, payload, active=False)
            archived = archive_task(root, doc)
            return {"ok": True, "taskId": doc["taskId"], "rev": doc["rev"], "status": "completed", "archived": archived}
        require_guard(doc, payload, active=True)
        head_ok, changed = diff_git_paths(doc.get("gitBaseline", {}), capture_git_state(root))
        if not head_ok:
            raise TaskError("head_changed", "Git HEAD changed since task baseline")
        out_of_scope = [p for p in changed if not path_in_scope(p, doc["scope"])]
        if out_of_scope:
            raise TaskError("out_of_scope", "changed paths outside declared scope", {"outOfScopePaths": out_of_scope})
        unmet = {k: v for k, v in evaluate_checks(root, doc).items() if v["status"] != "passed"}
        if unmet:
            raise TaskError("unmet_checks", "all named checks must currently pass", {"checks": unmet})
        doc["status"], doc["phase"], doc["nextAction"], doc["rev"] = "completed", "completed", "", doc["rev"] + 1
        doc["completedAt"] = doc["updatedAt"] = now_iso()
        if isinstance(payload.get("summary"), str):
            doc["summary"] = payload["summary"]
        sync_legacy_fields(doc)
        atomic_write_json(state_paths(root)[1], doc)
        archived = archive_task(root, doc)
        return {"ok": True, "taskId": doc["taskId"], "rev": doc["rev"], "status": "completed", "changedPaths": changed, "archived": archived}


ACTIONS = {
    "status": cmd_status, "list": cmd_list, "adopt": cmd_adopt, "start": cmd_start, "progress": cmd_progress,
    "correct": cmd_correct, "state": cmd_state, "restore": cmd_restore, "prepare": cmd_prepare,
    "record": cmd_record, "finish": cmd_finish,
}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 1 and args[0] in HELP_FLAGS:
        print(json.dumps({"ok": True, "usage": f"usage: agy_task.py <{'|'.join(ACTIONS)}|help>",
                          "actions": list(ACTIONS)}, ensure_ascii=False, separators=(",", ":")))
        return 0
    if len(args) != 1 or args[0] not in ACTIONS:
        print(json.dumps({"ok": False, "code": "usage", "error": f"usage: agy_task.py <{'|'.join(ACTIONS)}|help>"}, separators=(",", ":")))
        return 2
    try:
        if args[0] in READONLY_NO_STDIN:
            payload: dict[str, Any] = {}
        else:
            raw_in = sys.stdin.read().strip()
            payload = json.loads(raw_in) if raw_in else {}
            if not isinstance(payload, dict):
                raise TaskError("invalid_input", "stdin must be a JSON object")
        print(json.dumps(ACTIONS[args[0]](git_root(), payload), ensure_ascii=False, separators=(",", ":")))
        return 0
    except TaskError as exc:
        out: dict[str, Any] = {"ok": False, "code": exc.code, "error": exc.message}
        if exc.detail:
            out["detail"] = exc.detail
        print(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
        return 1
    except Exception as exc:
        print(json.dumps({"ok": False, "code": "internal_error", "error": str(exc)}, ensure_ascii=False, separators=(",", ":")))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
