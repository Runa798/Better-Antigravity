# SPDX-License-Identifier: AGPL-3.0-or-later
"""Built-in safe terminal presets, backup/state tracking, and field-level rollback."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Any

MAX_BACKUPS = 10
STATE_SCHEMA = "better-agy-preset-state/v1"

ALLOWED_PRESET_KEYS = frozenset(
    {
        "altScreenMode",
        "clearScrollbackOnResize",
        "pickerGrouping",
        "queuedMessages",
        "notifications",
        "colorScheme",
        "runningLightSpeed",
        "editorMode",
        "vimInsertFirst",
        "copyOnSelect",
    }
)

FORBIDDEN_KEYS = frozenset(
    {
        "model",
        "toolPermission",
        "permissions",
        "trustedWorkspaces",
        "gcp",
        "customModelsConfig",
        "customModels",
        "statusLine",
        "mcpServers",
        "hooks",
    }
)

PRESETS: dict[str, dict[str, Any]] = {
    "inline-scroll": {
        "title": "Native Scrollback & Instant Queue (Default Recommended)",
        "summary": "Keep native terminal scrollback, grouped picker, instant queued messages, and notifications.",
        "statusline_theme": None,
        "values": {
            "altScreenMode": "never",
            "clearScrollbackOnResize": False,
            "pickerGrouping": "grouped",
            "queuedMessages": "send-immediately",
            "notifications": True,
        },
    },
    "readable-light": {
        "title": "High-Contrast Colorblind-Friendly Light",
        "summary": "Native scrollback with colorblind-friendly light scheme and slow indicator pulse.",
        "statusline_theme": "colorblind-light",
        "values": {
            "altScreenMode": "never",
            "clearScrollbackOnResize": False,
            "pickerGrouping": "grouped",
            "queuedMessages": "send-immediately",
            "notifications": True,
            "colorScheme": "colorblind-friendly light",
            "runningLightSpeed": "slow",
        },
    },
    "vim-power": {
        "title": "Modal Editing with Insert-First Flow",
        "summary": "Native scrollback with Vim modal editing starting in insert mode.",
        "statusline_theme": None,
        "values": {
            "altScreenMode": "never",
            "clearScrollbackOnResize": False,
            "pickerGrouping": "grouped",
            "editorMode": "vim",
            "vimInsertFirst": True,
            "queuedMessages": "send-immediately",
        },
    },
    "fullscreen-mouse": {
        "title": "Full-Screen Mouse Selection & Auto-Copy",
        "summary": "Alternate-screen TUI mode with automatic copy-on-select and notifications.",
        "statusline_theme": None,
        "values": {
            "altScreenMode": "always",
            "copyOnSelect": True,
            "pickerGrouping": "grouped",
            "notifications": True,
        },
    },
}


class PresetError(ValueError):
    """Raised when preset arguments, target paths, or settings files are invalid."""


def _norm_abs(path: str | Path) -> Path:
    return Path(os.path.normpath(os.path.abspath(os.path.expanduser(str(path)))))


def default_state_root(gemini_home: Path | None = None) -> Path:
    override = os.environ.get("BETTER_AGY_STATE_ROOT", "").strip()
    if override:
        return _norm_abs(override)
    if gemini_home is not None:
        return _norm_abs(gemini_home) / ".local/state/better-agy"
    env_gh = os.environ.get("BETTER_AGY_GEMINI_HOME", "").strip()
    if env_gh:
        return _norm_abs(env_gh) / ".local/state/better-agy"
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = _norm_abs(xdg) if xdg else Path.home() / ".local/state"
    return base / "better-agy"


def _check_parent_dirs(path: Path) -> None:
    for parent in path.parents:
        if (parent.exists() or parent.is_symlink()) and not parent.is_dir():
            raise PresetError(f"parent directory collision: {parent}")


def validate_directory_path(path: Path) -> None:
    _check_parent_dirs(path)
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise PresetError(f"expected a non-symlink directory: {path}")


def validate_regular_file(path: Path) -> None:
    _check_parent_dirs(path)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise PresetError(f"expected a regular non-symlink file: {path}")


def read_json_object(path: Path) -> dict[str, Any]:
    validate_regular_file(path)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise PresetError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise PresetError(f"JSON root must be an object: {path}")
    return data


def _json_bytes(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _ensure_private_dir(path: Path) -> None:
    validate_directory_path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)


def _atomic_write_bytes(path: Path, body: bytes, mode: int) -> None:
    validate_regular_file(path)
    if path.exists() and path.read_bytes() == body and stat.S_IMODE(path.stat().st_mode) == mode:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".better-agy-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.lexists(tmp_name):
            os.unlink(tmp_name)


ORCHESTRATOR_SUBKEYS = frozenset({"orchestrator.planner", "orchestrator.executor"})


def get_setting_value(settings: dict[str, Any], key: str) -> tuple[bool, Any]:
    if key in ORCHESTRATOR_SUBKEYS:
        sub = key.split(".", 1)[1]
        orch = settings.get("orchestrator")
        if isinstance(orch, dict) and sub in orch:
            return True, orch[sub]
        return False, None
    if key in settings:
        return True, settings[key]
    return False, None


def _set_setting_value(settings: dict[str, Any], key: str, value: Any) -> None:
    if key in ORCHESTRATOR_SUBKEYS:
        sub = key.split(".", 1)[1]
        orch = settings.get("orchestrator")
        if orch is None:
            orch = {}
            settings["orchestrator"] = orch
        elif not isinstance(orch, dict):
            raise PresetError("'orchestrator' in settings.json must be an object")
        orch[sub] = copy.deepcopy(value)
        return
    settings[key] = copy.deepcopy(value)


def _pop_setting_value(settings: dict[str, Any], key: str, *, remove_empty_parent: bool = True) -> None:
    if key in ORCHESTRATOR_SUBKEYS:
        sub = key.split(".", 1)[1]
        orch = settings.get("orchestrator")
        if isinstance(orch, dict):
            orch.pop(sub, None)
            if remove_empty_parent and not orch:
                settings.pop("orchestrator", None)
        return
    settings.pop(key, None)


def _validate_model_name(flag: str, value: str) -> str:
    cleaned = value.strip() if isinstance(value, str) else ""
    if not cleaned or any(ord(ch) < 32 for ch in cleaned):
        raise PresetError(f"invalid model identifier for {flag}")
    return cleaned


def build_tracked_patch(
    name: str,
    *,
    planner: str | None = None,
    executor: str | None = None,
) -> dict[str, Any]:
    if name not in PRESETS:
        available = ", ".join(PRESETS)
        raise PresetError(f"unknown preset '{name}' (available: {available})")
    patch = copy.deepcopy(PRESETS[name]["values"])
    allowed = set(ALLOWED_PRESET_KEYS)
    if planner is not None:
        allowed.add("orchestrator.planner")
        patch["orchestrator.planner"] = _validate_model_name("--planner", planner)
    if executor is not None:
        allowed.add("orchestrator.executor")
        patch["orchestrator.executor"] = _validate_model_name("--executor", executor)
    for key in patch:
        if key in FORBIDDEN_KEYS or key not in allowed:
            raise PresetError(f"preset key '{key}' is not permitted by allowlist")
    return patch


def build_preset_patch(
    name: str,
    *,
    existing_settings: dict[str, Any] | None = None,
    planner: str | None = None,
    executor: str | None = None,
) -> dict[str, Any]:
    tracked = build_tracked_patch(name, planner=planner, executor=executor)
    patch: dict[str, Any] = {}
    orch_updates: dict[str, str] = {}
    for key, val in tracked.items():
        if key in ORCHESTRATOR_SUBKEYS:
            orch_updates[key.split(".", 1)[1]] = val
        else:
            patch[key] = val
    if orch_updates:
        current_orch = (existing_settings or {}).get("orchestrator")
        if current_orch is not None and not isinstance(current_orch, dict):
            raise PresetError("'orchestrator' in settings.json must be an object")
        orch = copy.deepcopy(current_orch) if isinstance(current_orch, dict) else {}
        orch.update(orch_updates)
        patch["orchestrator"] = orch
    return patch


def get_preset_state(state_root: Path, settings_path: Path | None = None) -> dict[str, Any] | None:
    state_file = state_root / "preset-state.json"
    validate_regular_file(state_file)
    if not state_file.exists():
        return None
    data = read_json_object(state_file)
    if settings_path is not None and "settings_path" in data:
        recorded = data.get("settings_path")
        if not isinstance(recorded, str) or Path(recorded).expanduser().resolve() != Path(settings_path).expanduser().resolve():
            raise PresetError(f"preset-state belongs to different settings_path: {recorded} != {settings_path}")
    return data


def _backup_settings(settings_path: Path, backups_dir: Path) -> Path:
    _ensure_private_dir(backups_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S-%fZ")
    backup_path = backups_dir / f"settings-{stamp}.json"
    raw = settings_path.read_bytes() if settings_path.exists() else b"{}\n"
    _atomic_write_bytes(backup_path, raw, 0o600)
    backups = sorted(
        (p for p in backups_dir.iterdir() if p.is_file() and not p.is_symlink() and p.name.startswith("settings-") and p.name.endswith(".json")),
        key=lambda p: p.name,
    )
    for obsolete in backups[:-MAX_BACKUPS]:
        obsolete.unlink(missing_ok=True)
    return backup_path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sync_manifest_statusline_hash(
    state_root: Path,
    cfg_path: Path,
    old_sha: str,
    new_sha: str,
) -> None:
    if old_sha == new_sha:
        return
    manifest_path = state_root / "install-manifest.json"
    validate_regular_file(manifest_path)
    if not manifest_path.exists():
        return
    manifest = read_json_object(manifest_path)
    entries = manifest.get("deployed_files")
    if not isinstance(entries, list):
        return
    cfg_resolved = cfg_path.resolve()
    changed = False
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            continue
        if Path(entry["path"]).expanduser().resolve() == cfg_resolved and entry.get("installed_sha256") == old_sha:
            entry["installed_sha256"] = new_sha
            changed = True
    if changed:
        _atomic_write_bytes(manifest_path, _json_bytes(manifest), 0o600)


def _plan_statusline_sync(
    preset_name: str,
    powerline_dir: Path | None,
    prev_state: dict[str, Any] | None,
) -> tuple[Path | None, dict[str, Any] | None, dict[str, Any] | None, str | None]:
    if powerline_dir is None:
        return None, None, None, None
    cfg_path = powerline_dir / "statusline.config.json"
    validate_regular_file(cfg_path)
    if not cfg_path.exists():
        return None, None, None, None
    cfg = read_json_object(cfg_path)
    desired_theme = PRESETS[preset_name].get("statusline_theme")
    prev_backup = (prev_state or {}).get("statusline_theme_backup")
    if desired_theme is None:
        if isinstance(prev_backup, dict) and prev_backup.get("applied") == cfg.get("theme"):
            desired_theme = prev_backup.get("value")
        else:
            return None, None, None, None
    if desired_theme is None and isinstance(prev_backup, dict) and prev_backup.get("exists") is False:
        new_cfg = dict(cfg)
        new_cfg.pop("theme", None)
        backup_record = dict(prev_backup, applied=None)
        return cfg_path, new_cfg, backup_record, None
    if not isinstance(desired_theme, str) or not desired_theme:
        return None, None, None, None
    if isinstance(prev_backup, dict) and "exists" in prev_backup:
        orig_record = {
            "exists": bool(prev_backup["exists"]),
            "value": prev_backup.get("value"),
        }
    else:
        orig_record = {
            "exists": "theme" in cfg,
            "value": cfg.get("theme"),
        }
    new_cfg = dict(cfg)
    new_cfg["theme"] = desired_theme
    backup_record = {
        **orig_record,
        "applied": desired_theme,
        "config_path": str(cfg_path),
    }
    return cfg_path, new_cfg, backup_record, desired_theme


def list_presets(state_root: Path | None = None) -> list[dict[str, Any]]:
    active = None
    if state_root is not None:
        validate_directory_path(state_root)
        state = get_preset_state(state_root)
        if state:
            active = state.get("active_preset")
    return [
        {
            "name": name,
            "title": meta["title"],
            "summary": meta["summary"],
            "statusline_theme": meta["statusline_theme"],
            "values": copy.deepcopy(meta["values"]),
            "active": name == active,
        }
        for name, meta in PRESETS.items()
    ]


def clear_statusline_theme_backup(state_root: Path, *, settings_path: Path | None = None) -> None:
    validate_directory_path(state_root)
    state_file = state_root / "preset-state.json"
    state = get_preset_state(state_root, settings_path=settings_path)
    if not isinstance(state, dict) or "statusline_theme_backup" not in state:
        return
    updated = dict(state)
    updated.pop("statusline_theme_backup", None)
    if updated.get("partially_rolled_back") and not updated.get("original_values"):
        state_file.unlink(missing_ok=True)
        return
    _atomic_write_bytes(state_file, _json_bytes(updated), 0o600)


def show_preset(
    name: str,
    *,
    settings_path: Path,
    planner: str | None = None,
    executor: str | None = None,
) -> dict[str, Any]:
    current = read_json_object(settings_path)
    patch = build_tracked_patch(name, planner=planner, executor=executor)
    preview = []
    for key, target in patch.items():
        had_key, old_val = get_setting_value(current, key)
        action = "unchanged" if (had_key and old_val == target) else ("update" if had_key else "add")
        preview.append(
            {
                "key": key,
                "action": action,
                "current": old_val if had_key else None,
                "current_exists": had_key,
                "target": target,
            }
        )
    return {
        "name": name,
        "title": PRESETS[name]["title"],
        "summary": PRESETS[name]["summary"],
        "values": patch,
        "changes": preview,
    }


def apply_preset(
    name: str,
    *,
    settings_path: Path,
    state_root: Path,
    powerline_dir: Path | None = None,
    dry_run: bool = False,
    keep_existing: bool = False,
    sync_statusline_theme: bool = False,
    planner: str | None = None,
    executor: str | None = None,
) -> dict[str, Any]:
    validate_directory_path(state_root)
    backups_dir = state_root / "backups"
    validate_directory_path(backups_dir)
    settings_existed = settings_path.exists()
    current = read_json_object(settings_path)
    prev_state = get_preset_state(state_root, settings_path=settings_path)

    patch = build_tracked_patch(name, planner=planner, executor=executor)
    if any(k in ORCHESTRATOR_SUBKEYS for k in patch) and "orchestrator" in current and not isinstance(current["orchestrator"], dict):
        raise PresetError("'orchestrator' in settings.json must be an object")

    new_settings = copy.deepcopy(current)
    prev_orig = (prev_state or {}).get("original_values", {}) if isinstance(prev_state, dict) else {}
    prev_applied = (prev_state or {}).get("applied_values", {}) if isinstance(prev_state, dict) else {}
    orch_existed = (
        bool(prev_state.get("orchestrator_container_existed", "orchestrator" in current))
        if isinstance(prev_state, dict)
        else ("orchestrator" in current)
    )

    original_values: dict[str, Any] = {}
    applied_values: dict[str, Any] = {}
    changes: list[dict[str, Any]] = []
    kept_existing_keys: list[str] = []

    # Restore keys managed by a previous preset that are absent from the new preset
    # unless the user manually customized them in the meantime.
    for key, prev_val in prev_applied.items():
        if key in patch:
            continue
        cur_exists, cur_val = get_setting_value(new_settings, key)
        if cur_exists and cur_val == prev_val and key in prev_orig:
            orig_entry = prev_orig[key]
            if orig_entry.get("exists"):
                restored_val = copy.deepcopy(orig_entry.get("value"))
                _set_setting_value(new_settings, key, restored_val)
                changes.append({"key": key, "action": "restore", "before": prev_val, "after": restored_val})
            else:
                _pop_setting_value(new_settings, key, remove_empty_parent=not orch_existed)
                changes.append({"key": key, "action": "remove", "before": prev_val, "after": None})

    for key, target_val in patch.items():
        cur_exists, cur_existing = get_setting_value(new_settings, key)
        if keep_existing and cur_exists:
            kept_existing_keys.append(key)
            if key in prev_orig and key in prev_applied and cur_existing == prev_applied[key]:
                original_values[key] = copy.deepcopy(prev_orig[key])
                applied_values[key] = copy.deepcopy(prev_applied[key])
            continue

        orig_exists, orig_current = get_setting_value(current, key)
        if key in prev_orig:
            original_values[key] = copy.deepcopy(prev_orig[key])
        elif orig_exists:
            original_values[key] = {"exists": True, "value": copy.deepcopy(orig_current)}
        else:
            original_values[key] = {"exists": False}

        had_before, before_val = get_setting_value(new_settings, key)
        before_copy = copy.deepcopy(before_val) if had_before else None
        _set_setting_value(new_settings, key, target_val)
        applied_values[key] = copy.deepcopy(target_val)
        if not had_before or before_copy != target_val:
            changes.append(
                {
                    "key": key,
                    "action": "update" if had_before else "add",
                    "before": before_copy,
                    "after": target_val,
                }
            )

    cfg_path, new_cfg, theme_backup, synced_theme = (
        _plan_statusline_sync(name, powerline_dir, prev_state)
        if sync_statusline_theme
        else (None, None, None, None)
    )

    result: dict[str, Any] = {
        "preset": name,
        "dry_run": dry_run,
        "keep_existing": keep_existing,
        "settings_path": str(settings_path),
        "state_root": str(state_root),
        "changes": changes,
        "kept_existing_keys": kept_existing_keys,
        "applied_values": applied_values,
        "statusline_theme_synced": synced_theme,
        "backup_file": None,
    }

    if dry_run:
        return result

    _ensure_private_dir(state_root)
    backup_file = _backup_settings(settings_path, backups_dir)
    result["backup_file"] = str(backup_file)

    settings_mode = stat.S_IMODE(settings_path.stat().st_mode) if settings_existed else 0o600
    _atomic_write_bytes(settings_path, _json_bytes(new_settings), settings_mode)

    if cfg_path is not None and new_cfg is not None:
        old_cfg_sha = _file_sha256(cfg_path)
        cfg_mode = stat.S_IMODE(cfg_path.stat().st_mode)
        _atomic_write_bytes(cfg_path, _json_bytes(new_cfg), cfg_mode)
        _sync_manifest_statusline_hash(state_root, cfg_path, old_cfg_sha, _file_sha256(cfg_path))

    state_payload: dict[str, Any] = {
        "schema": STATE_SCHEMA,
        "active_preset": name,
        "applied_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "settings_path": str(settings_path),
        "settings_existed": prev_state.get("settings_existed", settings_existed) if isinstance(prev_state, dict) else settings_existed,
        "orchestrator_container_existed": orch_existed,
        "original_values": original_values,
        "applied_values": applied_values,
        "backup_file": str(backup_file),
    }
    if theme_backup is not None:
        state_payload["statusline_theme_backup"] = theme_backup
    elif isinstance(prev_state, dict) and "statusline_theme_backup" in prev_state:
        state_payload["statusline_theme_backup"] = prev_state["statusline_theme_backup"]

    _atomic_write_bytes(state_root / "preset-state.json", _json_bytes(state_payload), 0o600)
    return result


def rollback_preset(
    *,
    settings_path: Path,
    state_root: Path,
    powerline_dir: Path | None = None,
    force: bool = False,
    create_backup: bool = True,
) -> dict[str, Any]:
    validate_directory_path(state_root)
    state = get_preset_state(state_root, settings_path=settings_path)
    state_file = state_root / "preset-state.json"
    if not state or (not state.get("original_values") and state.get("statusline_theme_backup") is None):
        return {
            "rolled_back": False,
            "active_preset": None,
            "restored_keys": [],
            "skipped_modified_keys": [],
            "statusline_theme_restored": False,
            "message": "no active preset state",
        }

    settings_existed = settings_path.exists()
    current = read_json_object(settings_path)
    new_settings = copy.deepcopy(current)

    original_values = state.get("original_values", {})
    applied_values = state.get("applied_values", {})
    orch_existed = bool(state.get("orchestrator_container_existed", False))
    restored_keys: list[str] = []
    skipped_modified_keys: list[dict[str, Any]] = []
    remaining_orig: dict[str, Any] = {}
    remaining_applied: dict[str, Any] = {}

    for key, orig_info in original_values.items():
        if key in FORBIDDEN_KEYS:
            continue
        expected = applied_values.get(key)
        cur_exists, cur_val = get_setting_value(current, key)
        unmodified = cur_exists and cur_val == expected
        if unmodified or force:
            if orig_info.get("exists"):
                _set_setting_value(new_settings, key, orig_info.get("value"))
            else:
                _pop_setting_value(new_settings, key, remove_empty_parent=not orch_existed)
            restored_keys.append(key)
        else:
            skipped_modified_keys.append(
                {
                    "key": key,
                    "expected": expected,
                    "current": cur_val if cur_exists else None,
                    "current_exists": cur_exists,
                }
            )
            remaining_orig[key] = orig_info
            remaining_applied[key] = expected

    backup_file: str | None = None
    if new_settings != current and settings_existed:
        if create_backup:
            backup_file = str(_backup_settings(settings_path, state_root / "backups"))
        _atomic_write_bytes(
            settings_path,
            _json_bytes(new_settings),
            stat.S_IMODE(settings_path.stat().st_mode),
        )

    theme_restored = False
    theme_skipped = False
    theme_backup = state.get("statusline_theme_backup")
    if isinstance(theme_backup, dict):
        cfg_path = Path(theme_backup["config_path"]) if theme_backup.get("config_path") else (
            powerline_dir / "statusline.config.json" if powerline_dir else None
        )
        if cfg_path is not None:
            if powerline_dir is not None and cfg_path.expanduser().parent.resolve() != powerline_dir.resolve():
                raise PresetError(
                    f"statusline theme backup path differs from powerline_dir: {cfg_path.parent.resolve()} != {powerline_dir.resolve()}"
                )
            validate_regular_file(cfg_path)
            if cfg_path.exists():
                cfg = read_json_object(cfg_path)
                if cfg.get("theme") == theme_backup.get("applied") or force:
                    new_cfg = dict(cfg)
                    if theme_backup.get("exists"):
                        new_cfg["theme"] = theme_backup.get("value")
                    else:
                        new_cfg.pop("theme", None)
                    if new_cfg != cfg:
                        old_cfg_sha = _file_sha256(cfg_path)
                        _atomic_write_bytes(cfg_path, _json_bytes(new_cfg), stat.S_IMODE(cfg_path.stat().st_mode))
                        _sync_manifest_statusline_hash(state_root, cfg_path, old_cfg_sha, _file_sha256(cfg_path))
                    theme_restored = True
                else:
                    theme_skipped = True
                    skipped_modified_keys.append(
                        {
                            "key": "statusline.config.json:theme",
                            "expected": theme_backup.get("applied"),
                            "current": cfg.get("theme"),
                            "current_exists": "theme" in cfg,
                        }
                    )

    if remaining_orig or theme_skipped:
        partial_state = {
            "schema": STATE_SCHEMA,
            "active_preset": None,
            "partially_rolled_back": True,
            "settings_path": str(settings_path),
            "settings_existed": state.get("settings_existed", settings_existed),
            "orchestrator_container_existed": orch_existed,
            "original_values": remaining_orig,
            "applied_values": remaining_applied,
        }
        if theme_skipped and isinstance(theme_backup, dict):
            partial_state["statusline_theme_backup"] = theme_backup
        _atomic_write_bytes(state_file, _json_bytes(partial_state), 0o600)
    elif state_file.exists():
        state_file.unlink()

    return {
        "rolled_back": True,
        "previous_preset": state.get("active_preset"),
        "restored_keys": restored_keys,
        "skipped_modified_keys": skipped_modified_keys,
        "statusline_theme_restored": theme_restored,
        "backup_file": backup_file,
    }
