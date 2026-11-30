# SPDX-License-Identifier: AGPL-3.0-or-later
"""Safe terminal interaction preset engine for Better Antigravity."""

from .presets import (
    ALLOWED_PRESET_KEYS,
    FORBIDDEN_KEYS,
    MAX_BACKUPS,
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

__all__ = [
    "ALLOWED_PRESET_KEYS",
    "FORBIDDEN_KEYS",
    "MAX_BACKUPS",
    "PRESETS",
    "PresetError",
    "apply_preset",
    "build_preset_patch",
    "build_tracked_patch",
    "clear_statusline_theme_backup",
    "default_state_root",
    "get_preset_state",
    "get_setting_value",
    "list_presets",
    "rollback_preset",
    "show_preset",
]
