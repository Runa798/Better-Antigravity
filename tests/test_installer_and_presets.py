# SPDX-License-Identifier: AGPL-3.0-or-later
"""Hermetic installation, doctor, presets, rollback, task enable/disable, and uninstall tests."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

try:
    from tests.test_statusline import ANSI, CID, step
except ImportError:
    from test_statusline import ANSI, CID, step

ROOT = Path(__file__).resolve().parents[1]
MODES = {
    "statusline.js": 0o755,
    "metrics.py": 0o755,
    "install.json": 0o644,
    "statusline.config.json": 0o600,
}
WRAPPER_NAMES = ("better-agy", "agyr", "agyra", "agyb", "agy-sessions")
SENSITIVE_SEED = {
    "model": "Keep-Model-V1",
    "toolPermission": "prompt",
    "permissions": {"allow": ["read"]},
    "gcp": {"project": "demo"},
    "customModelsConfig": {"endpoints": []},
}


class InstallerAndPresetsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="better_agy_install_")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for file_name in ("install.py", "install.sh", "pyproject.toml", "README.md", "LICENSE", "THIRD_PARTY_NOTICES.md"):
            src = ROOT / file_name
            if src.exists():
                shutil.copy2(src, self.repo / file_name)
        for dir_name in ("presets", "statusline", "resume", "skills"):
            shutil.copytree(
                ROOT / dir_name,
                self.repo / dir_name,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".agents"),
            )
        self.home = self.root / "home"
        self.home.mkdir()
        self.powerline = self.home / ".agy-powerline"
        self.settings = self.home / ".gemini/antigravity-cli/settings.json"
        self.state = self.home / ".local/state/better-agy"
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            BETTER_AGY_LANG="en",
            PYTHONDONTWRITEBYTECODE="1",
        )
        for key in ("BETTER_AGY_STATE_ROOT", "XDG_STATE_HOME", "BETTER_AGY_GEMINI_HOME", "GEMINI_HOME", "ZDOTDIR"):
            self.env.pop(key, None)

    def path_flags(self, *, custom_paths: bool = False) -> list[str]:
        if custom_paths:
            return [
                "--gemini-home", str(self.home),
                "--powerline-dir", str(self.powerline),
                "--local-bin", str(self.home / ".local/bin"),
                "--bashrc", str(self.home / ".bashrc"),
                "--zshrc", str(self.home / ".zshrc"),
                "--state-root", str(self.state),
            ]
        return ["--gemini-home", str(self.home)]

    def run_cli(self, *args: str, code: int = 0, env: dict[str, str] | None = None, cwd: Path | None = None):
        cmd = [sys.executable, "-B", str(self.repo / "install.py"), *args]
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=env or self.env,
            cwd=cwd or self.repo,
            timeout=10,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def run_subcmd(self, subcmd: str, *args: str, code: int = 0, include_home: bool = True):
        full = [subcmd]
        if include_home and "--gemini-home" not in args:
            full.extend(["--gemini-home", str(self.home)])
        full.extend(args)
        return self.run_cli(*full, code=code)

    def write_settings(self, value: dict, mode: int = 0o640):
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
        self.settings.chmod(mode)

    def read_settings(self) -> dict:
        return json.loads(self.settings.read_text(encoding="utf-8"))

    def backup_path_for(self, target: Path) -> Path:
        logical_target = target.parent.resolve() / target.name
        digest = hashlib.sha256(str(logical_target).encode("utf-8")).hexdigest()[:12]
        return self.state / "powerline-original" / f"{digest}-{target.name}"

    def snapshot(self) -> dict:
        result = {}
        for path in self.root.rglob("*"):
            info = path.lstat()
            result[str(path.relative_to(self.root))] = (
                stat.S_IMODE(info.st_mode),
                str(path.readlink()) if path.is_symlink() else path.read_bytes() if path.is_file() else None,
            )
        return result

    def links(self) -> dict[Path, Path]:
        return {
            **{self.home / ".local/bin" / name: self.repo / "resume/bin" / name for name in WRAPPER_NAMES},
            self.home / ".gemini/config/skills/agy-sessions": self.repo / "skills/agy-sessions",
        }

    def test_first_install_doctor_json_and_idempotent_deployment(self):
        (self.repo / ".git").mkdir()
        for name in (".bashrc", ".zshrc"):
            (self.home / name).write_text("# personal settings\nexport KEEP=1\n", encoding="utf-8")
        before = self.snapshot()
        doc_before = json.loads(self.run_subcmd("doctor", "--json", code=1).stdout)
        self.assertFalse(doc_before["complete"])
        self.assertEqual(self.snapshot(), before)

        # Backward-compatible --check flag also returns complete: False before install
        compat_before = json.loads(self.run_cli("--gemini-home", str(self.home), "--check", code=1).stdout)
        self.assertFalse(compat_before["complete"])

        # Install with shell wrapper and global task skill
        self.run_subcmd("install", "--with-shell-wrapper", "--global-task-skill")
        doc_after = json.loads(self.run_subcmd("doctor", "--json").stdout)
        self.assertTrue(doc_after["complete"], doc_after)

        for name, mode in MODES.items():
            target = self.powerline / name
            self.assertTrue(target.is_file(), target)
            self.assertFalse(target.is_symlink(), target)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), mode, target)
            if name in ("statusline.js", "metrics.py"):
                self.assertEqual(target.read_bytes(), (self.repo / "statusline" / name).read_bytes())

        install_meta = json.loads((self.powerline / "install.json").read_text(encoding="utf-8"))
        self.assertEqual(install_meta.get("version"), "1.0.0")

        config = json.loads((self.powerline / "statusline.config.json").read_text(encoding="utf-8"))
        exec_widgets = [w for w in config["widgets"] if w.get("id") == "exec"]
        self.assertEqual(len(exec_widgets), 1)
        self.assertIn(str(self.powerline / "metrics.py"), exec_widgets[0]["cmd"])
        self.assertIn(" -S ", exec_widgets[0]["cmd"])

        settings = self.read_settings()
        self.assertEqual(settings["pickerGrouping"], "grouped")
        self.assertIn(str(self.repo), settings["trustedWorkspaces"])
        self.assertEqual(settings["statusLine"]["type"], "command")
        self.assertNotIn("AGY_POWERLINE_DEBUG", settings["statusLine"]["command"])
        self.assertIn(str(self.powerline / "statusline.js"), settings["statusLine"]["command"])
        self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)

        expected_links = dict(self.links())
        expected_links[self.home / ".gemini/config/skills/agy-task"] = self.repo / "skills/agy-task"
        for target, source in expected_links.items():
            self.assertTrue(target.is_symlink(), target)
            self.assertEqual(target.resolve(), source.resolve())

        for name in (".bashrc", ".zshrc"):
            text = (self.home / name).read_text(encoding="utf-8")
            self.assertTrue(text.startswith("# personal settings\nexport KEEP=1\n"))
            self.assertEqual(text.count("# >>> better-antigravity >>>"), 1)
            self.assertEqual(text.count("# <<< better-antigravity <<<"), 1)

        snap = {k: v for k, v in self.snapshot().items() if not k.endswith("/install.json")}
        self.run_subcmd("install", "--with-shell-wrapper", "--global-task-skill")
        self.assertTrue(json.loads(self.run_subcmd("doctor", "--json").stdout)["complete"])
        after_repeat = {k: v for k, v in self.snapshot().items() if not k.endswith("/install.json")}
        self.assertEqual(after_repeat, snap)

    def test_custom_paths_and_statusline_command_renders_metrics(self):
        powerline = self.root / "custom-powerline"
        local_bin = self.root / "custom-bin"
        state = self.root / "custom-state"
        bashrc = self.root / "bashrc"
        zshrc = self.root / "zshrc"
        bashrc.write_text("alias keep='true'", encoding="utf-8")
        zshrc.write_text("", encoding="utf-8")
        bashrc.chmod(0o640)

        args = [
            "--gemini-home", str(self.home),
            "--powerline-dir", str(powerline),
            "--local-bin", str(local_bin),
            "--state-root", str(state),
            "--bashrc", str(bashrc),
            "--zshrc", str(zshrc),
            "--with-shell-wrapper",
        ]
        self.run_cli("install", *args)
        self.assertTrue(json.loads(self.run_cli("doctor", "--json", *args).stdout)["complete"])
        self.assertEqual(stat.S_IMODE(bashrc.stat().st_mode), 0o640)
        self.assertTrue(bashrc.read_text(encoding="utf-8").startswith("alias keep='true'\n"))

        if shutil.which("node"):
            command = self.read_settings()["statusLine"]["command"]
            conversations = self.home / ".gemini/antigravity-cli/conversations"
            conversations.mkdir(parents=True)
            db = sqlite3.connect(conversations / (CID + ".db"))
            try:
                with db:
                    db.execute("CREATE TABLE steps(idx INTEGER PRIMARY KEY, step_type INTEGER, metadata BLOB)")
                    db.execute("INSERT INTO steps VALUES(0, 15, ?)", (step(),))
            finally:
                db.close()
            env = dict(self.env, AGY_CONVERSATIONS_DIR=str(conversations), AGY_POWERLINE_LOG="0")
            env.pop("AGY_POWERLINE_HOME", None)
            payload = {
                "conversation_id": CID,
                "terminal_width": 200,
                "transcript_path": str(self.home / f".gemini/antigravity-cli/brain/{CID}/logs/transcript.jsonl"),
                "cwd": str(self.root),
                "model": {"display_name": "FAKE Model"},
            }
            res = subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload), capture_output=True, text=True, env=env, cwd=self.root, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("50/50 t/s", ANSI.sub("", res.stdout))

    def test_collisions_and_invalid_json_fail_before_writes(self):
        for target in self.links():
            for is_dir in (False, True):
                with self.subTest(target=target, directory=is_dir):
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.mkdir() if is_dir else target.write_text("unrelated", encoding="utf-8")
                    before = self.snapshot()
                    self.run_subcmd("install", code=2)
                    self.assertEqual(self.snapshot(), before)
                    status = json.loads(self.run_subcmd("doctor", "--json", code=2).stdout)
                    self.assertFalse(status["complete"])
                    self.assertEqual(self.snapshot(), before)
                    target.rmdir() if is_dir else target.unlink()

        for target in (self.state, self.settings):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(self.root / "missing")
            before = self.snapshot()
            self.run_subcmd("install", code=2)
            self.run_subcmd("doctor", "--json", code=2)
            self.assertEqual(self.snapshot(), before)
            target.unlink()

        self.settings.parent.mkdir(parents=True, exist_ok=True)
        for bad in ("{bad", "[]", "null"):
            self.settings.write_text(bad, encoding="utf-8")
            before = self.snapshot()
            self.run_subcmd("install", code=2)
            self.assertEqual(self.snapshot(), before)

    def test_all_four_presets_show_dry_run_keep_existing_and_sensitive_key_isolation(self):
        self.write_settings(dict(SENSITIVE_SEED, trustedWorkspaces=["/path/to/existing"]))
        self.run_subcmd("install")

        listed = json.loads(self.run_subcmd("preset", "list", "--json", "--state-root", str(self.state), include_home=False).stdout)
        names = {item["name"] for item in (listed if isinstance(listed, list) else listed.get("presets", []))}
        self.assertEqual(names, {"inline-scroll", "readable-light", "vim-power", "fullscreen-mouse"})

        # Show and --dry-run do not alter settings.json or preset-state.json
        before_settings = self.settings.read_bytes()
        shown = json.loads(self.run_subcmd("preset", "show", "vim-power", "--json").stdout)
        self.assertEqual(shown["name"], "vim-power")
        self.assertEqual(self.settings.read_bytes(), before_settings)
        self.assertFalse((self.state / "preset-state.json").exists())

        dry = json.loads(self.run_subcmd("preset", "apply", "vim-power", "--dry-run", "--json").stdout)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(self.settings.read_bytes(), before_settings)
        self.assertFalse((self.state / "preset-state.json").exists())

        expected_presets = {
            "inline-scroll": {
                "altScreenMode": "never",
                "clearScrollbackOnResize": False,
                "pickerGrouping": "grouped",
                "queuedMessages": "send-immediately",
                "notifications": True,
            },
            "readable-light": {
                "altScreenMode": "never",
                "clearScrollbackOnResize": False,
                "pickerGrouping": "grouped",
                "queuedMessages": "send-immediately",
                "notifications": True,
                "colorScheme": "colorblind-friendly light",
                "runningLightSpeed": "slow",
            },
            "vim-power": {
                "altScreenMode": "never",
                "clearScrollbackOnResize": False,
                "pickerGrouping": "grouped",
                "editorMode": "vim",
                "vimInsertFirst": True,
                "queuedMessages": "send-immediately",
            },
            "fullscreen-mouse": {
                "altScreenMode": "always",
                "copyOnSelect": True,
                "pickerGrouping": "grouped",
                "notifications": True,
            },
        }
        for preset_name, expected_vals in expected_presets.items():
            extra = ["--sync-statusline-theme"] if preset_name == "readable-light" else []
            self.run_subcmd("preset", "apply", preset_name, *extra, "--json")
            current = self.read_settings()
            for key, val in expected_vals.items():
                self.assertEqual(current.get(key), val, (preset_name, key))
            for sensitive_key, sensitive_val in SENSITIVE_SEED.items():
                self.assertEqual(current.get(sensitive_key), sensitive_val, (preset_name, sensitive_key))
            self.assertIn("/path/to/existing", current["trustedWorkspaces"])
            if preset_name == "readable-light":
                cfg = json.loads((self.powerline / "statusline.config.json").read_text(encoding="utf-8"))
                self.assertEqual(cfg["theme"], "colorblind-light")

        # --keep-existing leaves pre-existing user key untouched
        self.run_subcmd("preset", "rollback", "--json")
        s = self.read_settings()
        s["altScreenMode"] = "always"
        self.write_settings(s)
        self.run_subcmd("preset", "apply", "inline-scroll", "--keep-existing", "--json")
        self.assertEqual(self.read_settings()["altScreenMode"], "always")
        self.assertEqual(self.read_settings()["queuedMessages"], "send-immediately")

    def test_chained_preset_switch_preserves_original_and_safe_rollback_with_force(self):
        self.write_settings({
            "model": "User-Model",
            "altScreenMode": "always",
            "notifications": False,
        })
        self.run_subcmd("install")

        # Chain inline-scroll -> vim-power
        self.run_subcmd("preset", "apply", "inline-scroll", "--json")
        self.run_subcmd("preset", "apply", "vim-power", "--json")
        state = json.loads((self.state / "preset-state.json").read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE((self.state / "preset-state.json").stat().st_mode), 0o600)
        self.assertEqual(state["original_values"]["altScreenMode"], {"exists": True, "value": "always"})
        self.assertEqual(state["original_values"]["editorMode"], {"exists": False})
        self.assertEqual(self.read_settings()["notifications"], False)

        # User manually changes editorMode -> safe rollback skips editorMode and reports it
        modified = self.read_settings()
        modified["editorMode"] = "emacs"
        self.write_settings(modified)

        rb_safe = json.loads(self.run_subcmd("preset", "rollback", "--json").stdout)
        skipped_names = [item["key"] if isinstance(item, dict) else item for item in rb_safe["skipped_modified_keys"]]
        self.assertIn("editorMode", skipped_names)
        after_safe = self.read_settings()
        self.assertEqual(after_safe["editorMode"], "emacs")
        self.assertEqual(after_safe["altScreenMode"], "always")
        self.assertNotIn("vimInsertFirst", after_safe)
        self.assertNotIn("queuedMessages", after_safe)
        self.assertEqual(after_safe["model"], "User-Model")

        # --force overrides manual change and restores/removes to original
        rb_force = json.loads(self.run_subcmd("preset", "rollback", "--force", "--json").stdout)
        self.assertIn("editorMode", rb_force["restored_keys"])
        after_force = self.read_settings()
        self.assertNotIn("editorMode", after_force)
        self.assertEqual(after_force["altScreenMode"], "always")
        self.assertEqual(after_force["model"], "User-Model")
        self.assertFalse((self.state / "preset-state.json").exists())

    def test_backup_rotation_caps_at_ten_0600_files(self):
        self.write_settings({"model": "M"})
        self.run_subcmd("install")
        for preset in ("inline-scroll", "vim-power", "fullscreen-mouse", "readable-light") * 4:
            self.run_subcmd("preset", "apply", preset, "--json")
        backups = list((self.state / "backups").glob("settings-*.json"))
        self.assertEqual(len(backups), 10)
        for bak in backups:
            self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)

    def test_task_enable_disable_and_run_in_target_git_repo(self):
        target_repo = self.root / "target-app"
        target_repo.mkdir()
        subprocess.run(["git", "init", "-q", str(target_repo)], check=True)
        (target_repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(target_repo), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(target_repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init"],
            check=True,
        )

        self.run_cli("task", "enable", str(target_repo))
        skill_link = target_repo / ".agents/skills/agy-task"
        self.assertTrue(skill_link.is_symlink())
        self.assertEqual(skill_link.resolve(), (self.repo / "skills/agy-task").resolve())

        res_run = self.run_cli("task", "run", "status", cwd=target_repo)
        self.assertEqual(json.loads(res_run.stdout), {"ok": True, "state": "none"})

        self.run_cli("task", "disable", str(target_repo))
        self.assertFalse(skill_link.exists())
        self.assertFalse(skill_link.is_symlink())

    def test_sync_config_replaces_deployed_path_with_portable_placeholder(self):
        self.run_subcmd("install")
        live = self.powerline / "statusline.config.json"
        cfg = json.loads(live.read_text(encoding="utf-8"))
        cfg["theme"] = "nord"
        cfg["custom"] = {"kept": [1, 2]}
        live.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        self.run_subcmd("sync-config")
        repo_cfg = json.loads((self.repo / "statusline/statusline.config.json").read_text(encoding="utf-8"))
        self.assertEqual(repo_cfg["theme"], "nord")
        self.assertEqual(repo_cfg["custom"], {"kept": [1, 2]})
        exec_widgets = [w for w in repo_cfg["widgets"] if w.get("id") == "exec"]
        self.assertEqual(exec_widgets[0]["cmd"], "python3 -S ~/.agy-powerline/metrics.py")

    def test_uninstall_zero_residual_and_field_level_settings_restoration(self):
        (self.repo / ".git").mkdir()
        self.write_settings({
            "model": "Original-Model",
            "pickerGrouping": "flat",
            "trustedWorkspaces": ["/path/to/user-repo"],
        })
        for name in (".bashrc", ".zshrc"):
            (self.home / name).write_text("# user header\nexport KEEPED=1\n", encoding="utf-8")

        self.run_subcmd("install", "--preset", "vim-power", "--with-shell-wrapper", "--global-task-skill")

        # User adds runtime cache in powerline_dir and modifies personal keys after install
        user_cache = self.powerline / ".exec-cache.json"
        user_cache.write_text('{"cached": true}\n', encoding="utf-8")
        post_settings = self.read_settings()
        post_settings["userAddedLater"] = {"ok": True}
        post_settings["trustedWorkspaces"].append("/path/to/later-repo")
        self.write_settings(post_settings)

        self.run_subcmd("uninstall", "--json")

        for target in self.links():
            self.assertFalse(target.exists() or target.is_symlink(), target)
        task_skill = self.home / ".gemini/config/skills/agy-task"
        self.assertFalse(task_skill.exists() or task_skill.is_symlink())
        for name in MODES:
            self.assertFalse((self.powerline / name).exists())
        self.assertTrue(user_cache.is_file())

        for name in (".bashrc", ".zshrc"):
            text = (self.home / name).read_text(encoding="utf-8")
            self.assertEqual(text, "# user header\nexport KEEPED=1\n")

        restored = self.read_settings()
        self.assertEqual(restored["model"], "Original-Model")
        self.assertEqual(restored["pickerGrouping"], "flat")
        self.assertEqual(restored["userAddedLater"], {"ok": True})
        self.assertEqual(restored["trustedWorkspaces"], ["/path/to/user-repo", "/path/to/later-repo"])
        for removed_key in ("statusLine", "altScreenMode", "clearScrollbackOnResize", "editorMode", "vimInsertFirst", "queuedMessages"):
            self.assertNotIn(removed_key, restored)

        # Default uninstall cleans managed state files and removes empty state_root
        self.assertFalse(self.state.exists(), list(self.state.rglob("*")) if self.state.exists() else [])

        # Doctor confirms uninstalled state is incomplete (code 1)
        self.assertFalse(json.loads(self.run_subcmd("doctor", "--json", code=1).stdout)["complete"])

    def test_existing_powerline_files_backed_up_and_restored_on_uninstall(self):
        self.powerline.mkdir(parents=True)
        orig_js = self.powerline / "statusline.js"
        orig_js.write_bytes(b"#!/usr/bin/env node\n// custom user statusline\n")
        orig_js.chmod(0o750)
        orig_cfg = self.powerline / "statusline.config.json"
        orig_cfg.write_bytes(b'{"theme":"custom-user"}\n')
        orig_cfg.chmod(0o640)
        extra = self.powerline / "custom.txt"
        extra.write_text("keep\n", encoding="utf-8")

        self.run_subcmd("install")
        self.assertNotEqual(orig_js.read_bytes(), b"#!/usr/bin/env node\n// custom user statusline\n")
        self.assertTrue((self.state / "powerline-original").is_dir())

        self.run_subcmd("uninstall", "--json")
        self.assertEqual(orig_js.read_bytes(), b"#!/usr/bin/env node\n// custom user statusline\n")
        self.assertEqual(stat.S_IMODE(orig_js.stat().st_mode), 0o750)
        self.assertEqual(orig_cfg.read_bytes(), b'{"theme":"custom-user"}\n')
        self.assertEqual(stat.S_IMODE(orig_cfg.stat().st_mode), 0o640)
        self.assertFalse((self.powerline / "metrics.py").exists())
        self.assertFalse((self.powerline / "install.json").exists())
        self.assertEqual(extra.read_text(encoding="utf-8"), "keep\n")

        # If user replaces a deployed file with their own post-install, uninstall keeps it
        self.run_subcmd("install")
        custom_metrics = b"#!/usr/bin/env python3\n# user custom metrics\n"
        (self.powerline / "metrics.py").write_bytes(custom_metrics)
        self.run_subcmd("uninstall", "--json")
        self.assertEqual((self.powerline / "metrics.py").read_bytes(), custom_metrics)

    def test_external_symlink_collision_rejected_and_adjacent_prefix_preserved(self):
        ext_tool = self.root / "other-tool"
        ext_tool.write_text("#!/bin/sh\necho other\n", encoding="utf-8")
        adj_repo = self.root / "repo-other"
        (adj_repo / "resume/bin").mkdir(parents=True)
        adj_target = adj_repo / "resume/bin/agyr"
        adj_target.write_text("#!/bin/sh\necho adj\n", encoding="utf-8")

        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True)
        agyr_link = bin_dir / "agyr"

        for external in (ext_tool, adj_target):
            if agyr_link.is_symlink() or agyr_link.exists():
                agyr_link.unlink()
            agyr_link.symlink_to(external)
            before = self.snapshot()
            res = self.run_subcmd("install", code=2)
            self.assertIn("collision", res.stderr.lower())
            self.assertEqual(self.snapshot(), before)

        agyr_link.unlink()
        self.run_subcmd("install")

        # Simulate an adjacent-prefix symlink added in bin_dir; uninstall must not delete it
        adj_link = bin_dir / "agyb"
        adj_link.unlink()
        adj_link.symlink_to(adj_target)
        self.run_subcmd("uninstall", "--json")
        self.assertTrue(adj_link.is_symlink())
        self.assertEqual(adj_link.resolve(), adj_target.resolve())
        self.assertFalse((bin_dir / "agyr").exists() or (bin_dir / "agyr").is_symlink())

    def test_uninstall_preserves_user_replaced_statusline(self):
        self.write_settings({"model": "M", "statusLine": {"type": "command", "command": "/orig/bar"}})
        self.run_subcmd("install")
        s = self.read_settings()
        s["statusLine"] = {"type": "command", "command": "/custom/other-statusline"}
        self.write_settings(s)

        self.run_subcmd("uninstall", "--json")
        self.assertEqual(
            self.read_settings()["statusLine"],
            {"type": "command", "command": "/custom/other-statusline"},
        )

    def test_better_agy_gemini_home_isolation_and_corrupt_manifest_fails_before_writes(self):
        alt_home = self.root / "alt-home"
        alt_home.mkdir()
        alt_env = dict(self.env, BETTER_AGY_GEMINI_HOME=str(alt_home))
        self.run_cli("install", env=alt_env)
        alt_state = alt_home / ".local/state/better-agy"
        self.assertTrue((alt_state / "install-manifest.json").is_file())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.powerline.exists())

        # Mismatched settings_path in shared state_root must fail before writing
        shared_state = self.root / "shared-state"
        self.run_cli("install", "--gemini-home", str(alt_home), "--state-root", str(shared_state))
        before_home = self.snapshot()
        res_mismatch = self.run_cli("install", "--gemini-home", str(self.home), "--state-root", str(shared_state), code=2)
        self.assertIn("settings", res_mismatch.stderr.lower())
        self.assertEqual(self.snapshot(), before_home)

        # Corrupt install-manifest.json fails cleanly before any writes
        self.state.mkdir(parents=True)
        (self.state / "install-manifest.json").write_text("{corrupt", encoding="utf-8")
        before = self.snapshot()
        self.run_subcmd("install", code=2)
        self.assertEqual(self.snapshot(), before)

    def test_task_enable_disable_refuses_symlinked_agents_parent(self):
        target_repo = self.root / "symlink-repo"
        target_repo.mkdir()
        subprocess.run(["git", "init", "-q", str(target_repo)], check=True)
        ext_dir = self.root / "outside-agents"
        ext_dir.mkdir()

        # Case 1: .agents itself is a symlink outside repo
        (target_repo / ".agents").symlink_to(ext_dir, target_is_directory=True)
        self.run_cli("task", "enable", str(target_repo), code=2)
        self.run_cli("task", "disable", str(target_repo), code=2)
        self.run_subcmd("install", "--enable-task", str(target_repo), code=2)
        self.assertEqual(list(ext_dir.iterdir()), [])
        (target_repo / ".agents").unlink()

        # Case 2: .agents/skills is a symlink outside repo
        (target_repo / ".agents").mkdir()
        (target_repo / ".agents/skills").symlink_to(ext_dir, target_is_directory=True)
        self.run_cli("task", "enable", str(target_repo), code=2)
        self.run_cli("task", "disable", str(target_repo), code=2)
        self.assertEqual(list(ext_dir.iterdir()), [])

    def test_existing_agy_alias_refused_before_writes_and_commented_alias_allowed(self):
        bashrc = self.home / ".bashrc"
        bashrc.write_text("alias agy='echo hi'\n", encoding="utf-8")
        before = self.snapshot()
        res = self.run_subcmd("install", "--with-shell-wrapper", code=2)
        self.assertIn("alias agy=", res.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(bashrc.read_text(encoding="utf-8"), "alias agy='echo hi'\n")

        # Commented alias is safe and wrapper executes cleanly under bash -O expand_aliases
        bashrc.write_text("# alias agy='echo hi'\n", encoding="utf-8")
        self.run_subcmd("install", "--with-shell-wrapper")

        bash_bin = shutil.which("bash")
        if not bash_bin:
            self.skipTest("bash not available")
        fake_bin = self.root / "fake-bin"
        fake_bin.mkdir()
        fake_agy = fake_bin / "agy"
        fake_agy.write_text("#!/bin/sh\nprintf 'NATIVE:%s\\n' \"$*\"\n", encoding="utf-8")
        fake_agy.chmod(0o755)
        env = dict(self.env, PATH=f"{fake_bin}{os.pathsep}{self.env.get('PATH', '')}")
        proc = subprocess.run(
            [bash_bin, "-O", "expand_aliases", "-c", 'source "$1" && agy --version', "_", str(bashrc)],
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("NATIVE:--version", proc.stdout)

    def test_empty_home_wrapper_auto_creates_rc_and_symlinked_rc_allowed_without_wrapper(self):
        # Empty HOME + SHELL=/bin/bash creates .bashrc
        env_bash = dict(self.env, SHELL="/bin/bash")
        self.run_cli("install", "--gemini-home", str(self.home), "--with-shell-wrapper", env=env_bash)
        bashrc = self.home / ".bashrc"
        self.assertTrue(bashrc.is_file())
        self.assertEqual(stat.S_IMODE(bashrc.stat().st_mode), 0o644)
        self.assertTrue(json.loads(self.run_subcmd("doctor", "--json").stdout)["complete"])
        self.run_subcmd("uninstall", "--json")
        self.assertFalse(bashrc.exists())

        # Symlinked .bashrc is tolerated when --with-shell-wrapper is NOT enabled
        dotfiles = self.root / "dotfiles"
        dotfiles.mkdir()
        real_rc = dotfiles / "bashrc"
        real_rc.write_text("# dotfiles\n", encoding="utf-8")
        bashrc.symlink_to(real_rc)
        self.run_subcmd("install", "--no-shell-wrapper")
        self.assertTrue(json.loads(self.run_subcmd("doctor", "--json").stdout)["complete"])
        self.assertTrue(bashrc.is_symlink())
        self.assertEqual(real_rc.read_text(encoding="utf-8"), "# dotfiles\n")

    def test_uninstall_without_path_args_cleans_custom_paths_task_links_and_state(self):
        custom_pl = self.root / "custom-pl"
        custom_bin = self.root / "custom-bin"
        custom_rc = self.root / "custom-bashrc"
        custom_rc.write_text("# custom rc\n", encoding="utf-8")

        repo1 = self.root / "repo-one"
        repo2 = self.root / "repo-two"
        for repo in (repo1, repo2):
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)

        self.run_cli(
            "install",
            "--gemini-home", str(self.home),
            "--powerline-dir", str(custom_pl),
            "--local-bin", str(custom_bin),
            "--bashrc", str(custom_rc),
            "--enable-task", str(repo1),
            "--with-shell-wrapper",
            "--preset", "vim-power",
        )
        self.run_cli("task", "enable", str(repo2), "--gemini-home", str(self.home))
        (self.state / "session-type-overrides.json").write_text('{"c1": "main"}\n', encoding="utf-8")

        # Uninstall without custom --powerline-dir / --local-bin / --bashrc / --enable-task flags
        self.run_subcmd("uninstall", "--json")

        for name in MODES:
            self.assertFalse((custom_pl / name).exists())
        for name in WRAPPER_NAMES:
            self.assertFalse((custom_bin / name).exists() or (custom_bin / name).is_symlink())
        self.assertEqual(custom_rc.read_text(encoding="utf-8"), "# custom rc\n")
        for repo in (repo1, repo2):
            link = repo / ".agents/skills/agy-task"
            self.assertFalse(link.exists() or link.is_symlink())
        self.assertFalse(self.state.exists())

        # With --keep-state, session-type-overrides.json is preserved
        self.run_subcmd("install")
        overrides = self.state / "session-type-overrides.json"
        overrides.write_text('{"c1": "branch"}\n', encoding="utf-8")
        self.run_subcmd("uninstall", "--keep-state", "--json")
        self.assertTrue(overrides.is_file())
        self.assertTrue(self.state.is_dir())

    def test_keep_existing_sync_statusline_theme_rollback(self):
        self.write_settings({
            "altScreenMode": "never",
            "clearScrollbackOnResize": False,
            "pickerGrouping": "grouped",
            "queuedMessages": "send-immediately",
            "notifications": True,
            "colorScheme": "colorblind-friendly light",
            "runningLightSpeed": "slow",
        })
        self.run_subcmd("install")
        cfg_path = self.powerline / "statusline.config.json"
        orig_theme = json.loads(cfg_path.read_text(encoding="utf-8"))["theme"]

        self.run_subcmd("preset", "apply", "readable-light", "--keep-existing", "--sync-statusline-theme", "--json")
        self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["theme"], "colorblind-light")

        rb = json.loads(self.run_subcmd("preset", "rollback", "--json").stdout)
        self.assertTrue(rb["rolled_back"], rb)
        self.assertTrue(rb["statusline_theme_restored"], rb)
        self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["theme"], orig_theme)
        self.assertFalse((self.state / "preset-state.json").exists())

    def test_wheel_build_and_unpack_install(self):
        try:
            from setuptools import build_meta
        except ImportError:
            self.skipTest("setuptools not installed")

        wheel_dir = self.root / "wheelhouse"
        wheel_dir.mkdir()
        old_cwd = os.getcwd()
        try:
            os.chdir(self.repo)
            wheel_name = build_meta.build_wheel(str(wheel_dir))
        finally:
            os.chdir(old_cwd)

        wheel_path = wheel_dir / wheel_name
        self.assertTrue(wheel_path.is_file(), wheel_path)

        unpack_dir = self.root / "unpacked-wheel"
        unpack_dir.mkdir()
        with zipfile.ZipFile(wheel_path) as zf:
            zf.extractall(unpack_dir)

        for expected in (
            "install.py",
            "presets/presets.py",
            "statusline/statusline.js",
            "statusline/LICENSE.agy-powerline",
            "statusline/metrics.py",
            "statusline/statusline.config.json",
            "resume/agy_session_filter.py",
            "resume/bin/better-agy",
            "skills/agy-sessions/SKILL.md",
            "skills/agy-task/SKILL.md",
            "skills/agy-task/scripts/agy_task.py",
        ):
            self.assertTrue((unpack_dir / expected).is_file(), expected)

        wheel_home = self.root / "wheel-home"
        wheel_home.mkdir()
        env = dict(self.env, HOME=str(wheel_home))
        res_install = subprocess.run(
            [sys.executable, "-B", str(unpack_dir / "install.py"), "install", "--gemini-home", str(wheel_home)],
            cwd=unpack_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res_install.returncode, 0, res_install.stdout + res_install.stderr)

        wheel_settings = json.loads((wheel_home / ".gemini/antigravity-cli/settings.json").read_text(encoding="utf-8"))
        self.assertNotIn("trustedWorkspaces", wheel_settings)

        res_doc = subprocess.run(
            [sys.executable, "-B", str(unpack_dir / "install.py"), "doctor", "--json", "--gemini-home", str(wheel_home)],
            cwd=unpack_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res_doc.returncode, 0, res_doc.stdout + res_doc.stderr)
        self.assertTrue(json.loads(res_doc.stdout)["complete"])

    def test_uninstall_explicit_gemini_home_mismatch_rejected(self):
        other_home = self.root / "other-home"
        other_home.mkdir()
        self.run_cli("install", "--gemini-home", str(self.home), "--state-root", str(self.state))
        before = self.snapshot()
        res = self.run_cli(
            "uninstall", "--gemini-home", str(other_home), "--state-root", str(self.state), code=2
        )
        self.assertIn("settings_path", res.stderr)
        self.assertEqual(self.snapshot(), before)

        env_other = dict(self.env, BETTER_AGY_GEMINI_HOME=str(other_home))
        res_env = self.run_cli("uninstall", "--state-root", str(self.state), env=env_other, code=2)
        self.assertIn("settings_path", res_env.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_reinstall_rejects_changed_powerline_dir_until_uninstalled(self):
        self.run_subcmd("install")
        other_pl = self.root / "other-powerline"
        before = self.snapshot()
        res = self.run_subcmd("install", "--powerline-dir", str(other_pl), code=2)
        self.assertIn("uninstall", res.stderr.lower())
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(other_pl.exists())

    def test_preserved_original_backups_and_theme_sync_sha_sync(self):
        # 1. Modified pre-existing file preserves backup in powerline-original
        self.powerline.mkdir(parents=True)
        orig_js = self.powerline / "statusline.js"
        orig_js.write_bytes(b"#!/usr/bin/env node\n// original\n")
        orig_js.chmod(0o750)
        self.run_subcmd("install")

        user_js = b"#!/usr/bin/env node\n// edited after install\n"
        orig_js.write_bytes(user_js)
        uninst = json.loads(self.run_subcmd("uninstall", "--json").stdout)
        self.assertEqual(orig_js.read_bytes(), user_js)
        self.assertTrue(uninst["preserved_original_backups"])
        backup_file = Path(uninst["preserved_original_backups"][0])
        self.assertTrue(backup_file.is_file())
        self.assertEqual(backup_file.read_bytes(), b"#!/usr/bin/env node\n// original\n")

        # Clean up manually to test clean theme sync + original config restoration
        shutil.rmtree(self.state)
        orig_js.unlink()

        # 2. Pre-existing statusline.config.json + preset theme sync still restores original on uninstall
        orig_cfg = self.powerline / "statusline.config.json"
        orig_cfg.write_bytes(b'{"theme":"custom-user"}\n')
        orig_cfg.chmod(0o640)
        self.run_subcmd("install")
        self.run_subcmd("preset", "apply", "readable-light", "--sync-statusline-theme", "--json")
        self.assertEqual(json.loads(orig_cfg.read_text(encoding="utf-8"))["theme"], "colorblind-light")

        uninst2 = json.loads(self.run_subcmd("uninstall", "--json").stdout)
        self.assertEqual(uninst2["preserved_original_backups"], [])
        self.assertEqual(orig_cfg.read_bytes(), b'{"theme":"custom-user"}\n')
        self.assertEqual(stat.S_IMODE(orig_cfg.stat().st_mode), 0o640)
        self.assertFalse(self.state.exists())

    def test_sibling_site_packages_plugin_symlink_rejected_and_preserved(self):
        plugin_dir = self.repo / "unrelated_plugin"
        plugin_dir.mkdir()
        plugin_bin = plugin_dir / "agyr"
        plugin_bin.write_text("#!/bin/sh\necho plugin\n", encoding="utf-8")

        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True)
        agyr_link = bin_dir / "agyr"
        agyr_link.symlink_to(plugin_bin)

        before = self.snapshot()
        res = self.run_subcmd("install", code=2)
        self.assertIn("collision", res.stderr.lower())
        self.assertEqual(self.snapshot(), before)

        agyr_link.unlink()
        self.run_subcmd("install")
        agyr_link.unlink()
        agyr_link.symlink_to(plugin_bin)
        self.run_subcmd("uninstall", "--json")
        self.assertTrue(agyr_link.is_symlink())
        self.assertEqual(agyr_link.resolve(), plugin_bin.resolve())

    def test_uninstall_skips_symlinked_task_parent_without_deleting_external_target(self):
        target_repo = self.root / "task-repo"
        target_repo.mkdir()
        subprocess.run(["git", "init", "-q", str(target_repo)], check=True)
        self.run_subcmd("install", "--enable-task", str(target_repo))

        # Replace .agents with a symlink pointing outside the repo
        shutil.rmtree(target_repo / ".agents")
        outside = self.root / "outside-config"
        (outside / "skills").mkdir(parents=True)
        protected_link = outside / "skills/agy-task"
        protected_link.symlink_to(self.repo / "skills/agy-task")
        (target_repo / ".agents").symlink_to(outside, target_is_directory=True)

        uninst = json.loads(self.run_subcmd("uninstall", "--json").stdout)
        self.assertTrue(protected_link.is_symlink())
        self.assertIn(str(target_repo / ".agents/skills/agy-task"), uninst["skipped_unsafe_links"])

    def test_pip_console_script_better_agy_tolerated_and_preserved(self):
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True)
        console_entry = bin_dir / "better-agy"
        console_body = (
            "#!/usr/bin/env python3\n"
            "# -*- coding: utf-8 -*-\n"
            "# better-antigravity-cli console script\n"
            "import sys\n"
            "from install import main\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(main())\n"
        )
        console_entry.write_text(console_body, encoding="utf-8")
        console_entry.chmod(0o755)

        self.run_subcmd("install")
        self.assertFalse(console_entry.is_symlink())
        self.assertEqual(console_entry.read_text(encoding="utf-8"), console_body)
        doc = json.loads(self.run_subcmd("doctor", "--json").stdout)
        self.assertTrue(doc["complete"], doc)
        self.assertTrue(doc["links"][str(console_entry)])

        self.run_subcmd("uninstall", "--json")
        self.assertTrue(console_entry.is_file())
        self.assertFalse(console_entry.is_symlink())
        self.assertEqual(console_entry.read_text(encoding="utf-8"), console_body)

        # Real unrelated regular file still triggers collision error
        console_entry.write_text("#!/bin/sh\necho third-party\n", encoding="utf-8")
        self.run_subcmd("install", code=2)

    def test_primary_shell_rc_created_and_verified_even_if_other_rc_exists(self):
        bashrc = self.home / ".bashrc"
        zshrc = self.home / ".zshrc"
        bashrc.write_text("# existing bash\n", encoding="utf-8")
        env_zsh = dict(self.env, SHELL="/bin/zsh")

        self.run_cli("install", "--gemini-home", str(self.home), "--with-shell-wrapper", env=env_zsh)
        self.assertTrue(zshrc.is_file())
        self.assertIn("# >>> better-antigravity >>>", zshrc.read_text(encoding="utf-8"))
        self.assertIn("# >>> better-antigravity >>>", bashrc.read_text(encoding="utf-8"))
        self.assertTrue(json.loads(self.run_cli("doctor", "--json", "--gemini-home", str(self.home), env=env_zsh).stdout)["complete"])

        # Removing primary .zshrc causes doctor to fail complete=False even though .bashrc has block
        zshrc.unlink()
        doc_missing = json.loads(self.run_cli("doctor", "--json", "--gemini-home", str(self.home), env=env_zsh, code=1).stdout)
        self.assertFalse(doc_missing["complete"])

    def test_doctor_with_different_symlinked_python_passes(self):
        py_dir = self.root / "alt-py-bin"
        py_dir.mkdir()
        py_link = py_dir / "python3"
        py_link.symlink_to(sys.executable)

        subprocess.run(
            [str(py_link), "-B", str(self.repo / "install.py"), "install", "--gemini-home", str(self.home)],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        cfg = json.loads((self.powerline / "statusline.config.json").read_text(encoding="utf-8"))
        exec_cmd = [w["cmd"] for w in cfg["widgets"] if w.get("id") == "exec"][0]
        self.assertIn(str(py_link), exec_cmd)

        doc = json.loads(self.run_subcmd("doctor", "--json").stdout)
        self.assertTrue(doc["complete"], doc)

    def test_no_debug_payload_by_default_and_opt_in_debug_payload(self):
        self.run_subcmd("install")
        cmd_default = self.read_settings()["statusLine"]["command"]
        self.assertNotIn("AGY_POWERLINE_DEBUG", cmd_default)
        if shutil.which("node"):
            payload = {"terminal_width": 120, "cwd": str(self.root), "model": {"display_name": "FAKE"}}
            env = dict(self.env, AGY_POWERLINE_LOG="0")
            subprocess.run(["/bin/sh", "-c", cmd_default], input=json.dumps(payload), capture_output=True, text=True, env=env, cwd=self.root, timeout=10, check=True)
            self.assertFalse((self.powerline / "last-payload.json").exists())

        self.run_subcmd("install", "--debug-payload")
        cmd_dbg = self.read_settings()["statusLine"]["command"]
        self.assertIn("AGY_POWERLINE_DEBUG=1", cmd_dbg)
        self.assertTrue(json.loads(self.run_subcmd("doctor", "--json").stdout)["complete"])
        self.assertTrue(json.loads(self.run_subcmd("doctor", "--debug-payload", "--json").stdout)["complete"])

    def test_task_enable_rejects_non_git_dir_and_exact_seven_link_targets(self):
        non_git = self.root / "plain-dir"
        non_git.mkdir()
        before = self.snapshot()
        res_task = self.run_cli("task", "enable", str(non_git), code=2)
        self.assertIn("not a Git repository", res_task.stderr)
        self.run_subcmd("install", "--enable-task", str(non_git), code=2)
        self.assertEqual(self.snapshot(), before)

        # File inside resume/ that is NOT one of the 7 owned targets must be rejected on install and preserved on uninstall
        extra_resume = self.repo / "resume/other_tool"
        extra_resume.write_text("#!/bin/sh\necho unrelated\n", encoding="utf-8")
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True)
        agyr_link = bin_dir / "agyr"
        agyr_link.symlink_to(extra_resume)
        self.run_subcmd("install", code=2)

        agyr_link.unlink()
        self.run_subcmd("install")
        agyr_link.unlink()
        agyr_link.symlink_to(extra_resume)
        self.run_subcmd("uninstall", "--json")
        self.assertTrue(agyr_link.is_symlink())
        self.assertEqual(agyr_link.resolve(), extra_resume.resolve())

    def test_path_normalization_subcommand_inheritance_and_explicit_mismatch_rejections(self):
        # 1. Path normalization with sub/.. preserves original backup on reinstall
        self.powerline.mkdir(parents=True)
        (self.powerline / "sub").mkdir()
        orig_js = self.powerline / "statusline.js"
        orig_js.write_bytes(b"// orig\n")
        unnorm_pl = str(self.powerline / "sub" / ".." )
        self.run_cli("install", "--gemini-home", str(self.home), "--powerline-dir", unnorm_pl)
        self.run_cli("install", "--gemini-home", str(self.home), "--powerline-dir", str(self.powerline))
        self.assertEqual(self.backup_path_for(orig_js).read_bytes(), b"// orig\n")
        self.run_subcmd("uninstall", "--json")
        self.assertEqual(orig_js.read_bytes(), b"// orig\n")
        orig_js.unlink()

        # 2. Custom powerline_dir + local_bin inherited by doctor, preset, and sync-config
        custom_pl = self.root / "custom-pl-B"
        custom_bin = self.root / "custom-bin-B"
        stale_default_cfg = self.powerline / "statusline.config.json"
        stale_default_cfg.write_text('{"theme": "custom-A"}\n', encoding="utf-8")

        self.run_cli(
            "install",
            "--gemini-home", str(self.home),
            "--powerline-dir", str(custom_pl),
            "--local-bin", str(custom_bin),
        )
        doc = json.loads(self.run_cli("doctor", "--json", "--gemini-home", str(self.home)).stdout)
        self.assertTrue(doc["complete"], doc)

        self.run_subcmd("preset", "apply", "readable-light", "--sync-statusline-theme", "--json")
        self.assertEqual(json.loads(stale_default_cfg.read_text(encoding="utf-8"))["theme"], "custom-A")
        self.assertEqual(json.loads((custom_pl / "statusline.config.json").read_text(encoding="utf-8"))["theme"], "colorblind-light")

        # Mismatched explicit --powerline-dir or --local-bin on uninstall rejected exit 2
        other_dir = self.root / "wrong-dir"
        other_dir.mkdir()
        snap_before = self.snapshot()
        self.run_cli("uninstall", "--gemini-home", str(self.home), "--powerline-dir", str(other_dir), code=2)
        self.run_cli("uninstall", "--gemini-home", str(self.home), "--local-bin", str(other_dir), code=2)
        self.assertEqual(self.snapshot(), snap_before)

        # sync-config inherits custom_pl without --powerline-dir
        live_b = custom_pl / "statusline.config.json"
        live_obj = json.loads(live_b.read_text(encoding="utf-8"))
        live_obj["theme"] = "nord"
        live_b.write_text(json.dumps(live_obj, indent=2) + "\n", encoding="utf-8")
        self.run_subcmd("sync-config")
        self.assertEqual(json.loads((self.repo / "statusline/statusline.config.json").read_text(encoding="utf-8"))["theme"], "nord")
        self.run_subcmd("uninstall", "--json")

        # 3. ZDOTDIR + existing agy() function conflict check
        zdot = self.root / "zdot"
        zdot.mkdir()
        env_zsh = dict(self.env, SHELL="/bin/zsh", ZDOTDIR=str(zdot))
        self.run_cli("install", "--gemini-home", str(self.home), "--with-shell-wrapper", env=env_zsh)
        self.assertTrue((zdot / ".zshrc").is_file())
        self.assertFalse((self.home / ".zshrc").exists())
        self.run_cli("uninstall", "--gemini-home", str(self.home), env=env_zsh)

        rc_func = self.home / ".bashrc"
        rc_func.write_text("agy() { /custom/agy \"$@\"; }\n", encoding="utf-8")
        before_fn = self.snapshot()
        res_fn = self.run_subcmd("install", "--with-shell-wrapper", code=2)
        self.assertIn("shell function", res_fn.stderr)
        self.assertEqual(self.snapshot(), before_fn)

    def test_console_script_exec_bit_venv_deletion_and_missing_task_link_doctor_checks(self):
        # 1. Non-executable console script fails doctor and is chmod 0755'd on install
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True)
        cs = bin_dir / "better-agy"
        cs.write_text("#!/usr/bin/env python3\n# better-antigravity-cli\nfrom install import main\nimport sys\nsys.exit(main())\n", encoding="utf-8")
        cs.chmod(0o644)
        self.run_subcmd("install")
        self.assertEqual(stat.S_IMODE(cs.stat().st_mode) & 0o111, 0o111)
        cs.chmod(0o644)
        doc_no_exec = json.loads(self.run_subcmd("doctor", "--json", code=1).stdout)
        self.assertFalse(doc_no_exec["complete"])
        self.assertFalse(doc_no_exec["links"][str(cs)])
        cs.unlink()

        # 2. Deleted python_executable venv symlink fails doctor
        venv_bin = self.root / "fake-venv/bin"
        venv_bin.mkdir(parents=True)
        venv_py = venv_bin / "python3"
        venv_py.symlink_to(sys.executable)
        subprocess.run(
            [str(venv_py), "-B", str(self.repo / "install.py"), "install", "--gemini-home", str(self.home)],
            cwd=self.repo, env=self.env, check=True, timeout=10,
        )
        venv_py.unlink()
        doc_no_py = json.loads(self.run_subcmd("doctor", "--json", code=1).stdout)
        self.assertFalse(doc_no_py["complete"])
        self.run_subcmd("uninstall", "--json")

        # 3. Missing registered task_link fails doctor, and --require-agy checks agy binary
        app_repo = self.root / "app-repo"
        app_repo.mkdir()
        subprocess.run(["git", "init", "-q", str(app_repo)], check=True)
        self.run_subcmd("install", "--enable-task", str(app_repo))
        self.assertTrue(json.loads(self.run_subcmd("doctor", "--json").stdout)["complete"])
        (app_repo / ".agents/skills/agy-task").unlink()
        doc_missing_task = json.loads(self.run_subcmd("doctor", "--json", code=1).stdout)
        self.assertFalse(doc_missing_task["complete"])
        self.assertFalse(doc_missing_task["task_links"][str(app_repo / ".agents/skills/agy-task")])

        self.run_cli("task", "enable", str(app_repo), "--gemini-home", str(self.home))
        no_agy_dir = self.root / "no-agy-bin"
        no_agy_dir.mkdir(exist_ok=True)
        clean_dirs = [
            raw_p
            for raw_p in self.env.get("PATH", "").split(os.pathsep)
            if raw_p and not (Path(raw_p) / "agy").exists()
        ]
        clean_dirs.append(str(no_agy_dir))
        empty_path_env = dict(self.env, PATH=os.pathsep.join(clean_dirs))
        empty_path_env.pop("BETTER_AGY_BIN", None)
        doc_no_agy = json.loads(
            self.run_cli("doctor", "--json", "--require-agy", "--gemini-home", str(self.home), env=empty_path_env, code=1).stdout
        )
        self.assertFalse(doc_no_agy["complete"])
        fake_agy = no_agy_dir / "agy"
        fake_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_agy.chmod(0o755)
        doc_with_agy = json.loads(
            self.run_cli("doctor", "--json", "--require-agy", "--gemini-home", str(self.home), env=empty_path_env).stdout
        )
        self.assertTrue(doc_with_agy["complete"])

    def test_reinstall_preserves_custom_statusline_repeated_uninstall_symlink_and_bootstrap_protection(self):
        # 1. Reinstall preserves custom statusline.config.json & theme sync unless --reset-statusline-config
        self.run_subcmd("install")
        cfg_path = self.powerline / "statusline.config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["theme"] = "nord"
        cfg["customNote"] = "keep-me"
        custom_widgets = [
            {"id": "exec", "cmd": "python3 /opt/personal-dashboard/metrics.py"},
            {"id": "exec", "cmd": "python3 /opt/other.py --source ~/.agy-powerline/metrics.py"},
            {"id": "exec", "cmd": "python3 ~nonexistent/metrics.py"},
            {"id": "exec", "cmd": "printf '%s' '~ok'"},
        ]
        cfg["widgets"].extend(custom_widgets)
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        self.run_subcmd("install")
        after_reinstall = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(after_reinstall["theme"], "nord")
        self.assertEqual(after_reinstall["customNote"], "keep-me")
        for cw in custom_widgets:
            self.assertIn(cw, after_reinstall["widgets"])
        self.assertTrue(json.loads(self.run_subcmd("doctor", "--json").stdout)["complete"])

        # sync-config normalizes only built-in metrics.py and leaves custom exec widgets untouched
        self.run_subcmd("sync-config")
        synced_cfg = json.loads((self.repo / "statusline/statusline.config.json").read_text(encoding="utf-8"))
        for cw in custom_widgets:
            self.assertIn(cw, synced_cfg["widgets"])
        shutil.copy2(ROOT / "statusline/statusline.config.json", self.repo / "statusline/statusline.config.json")

        # uninstall --keep-presets keeps customized statusline.config.json & custom exec widgets
        self.run_subcmd("uninstall", "--keep-presets", "--json")
        self.assertTrue(cfg_path.is_file())
        after_uninst = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(after_uninst["customNote"], "keep-me")
        for cw in custom_widgets:
            self.assertIn(cw, after_uninst["widgets"])
        cfg_path.unlink()

        # --reset-statusline-config restores template cleanly while installed
        self.run_subcmd("install")
        cfg2 = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg2["customNote"] = "drop-on-reset"
        cfg_path.write_text(json.dumps(cfg2, indent=2) + "\n", encoding="utf-8")
        self.run_subcmd("install", "--reset-statusline-config")
        reset_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertNotIn("customNote", reset_cfg)
        self.run_subcmd("uninstall", "--json")

        # 2. uninstall --keep-presets restoring third-party colorblind-light config clears statusline_theme_backup
        self.powerline.mkdir(parents=True, exist_ok=True)
        cfg_path.write_bytes(b'{"theme":"colorblind-light"}\n')
        self.run_subcmd("install")
        self.run_subcmd("preset", "apply", "readable-light", "--sync-statusline-theme", "--json")
        self.run_subcmd("uninstall", "--keep-presets", "--json")
        ps = json.loads((self.state / "preset-state.json").read_text(encoding="utf-8"))
        self.assertNotIn("statusline_theme_backup", ps)
        rb = json.loads(self.run_subcmd("preset", "rollback", "--json").stdout)
        self.assertFalse(rb["statusline_theme_restored"])
        self.assertEqual(cfg_path.read_bytes(), b'{"theme":"colorblind-light"}\n')
        cfg_path.unlink()
        shutil.rmtree(self.state)

        # 3. Symlinked deployed file preserves dotfiles symlink AND original backup across repeated uninstall + reinstall
        self.powerline.mkdir(parents=True, exist_ok=True)
        js_path = self.powerline / "statusline.js"
        js_path.write_bytes(b"// orig-js\n")
        self.run_subcmd("install")
        dotfiles_js = self.root / "dotfiles-statusline.js"
        dotfiles_js.write_bytes(b"// dotfiles-js\n")
        js_path.unlink()
        js_path.symlink_to(dotfiles_js)

        u1 = json.loads(self.run_subcmd("uninstall", "--json").stdout)
        self.assertTrue(js_path.is_symlink())
        self.assertTrue(u1["preserved_original_backups"])
        js_bak = self.backup_path_for(js_path)
        self.assertTrue(js_bak.is_file())

        u2 = json.loads(self.run_subcmd("uninstall", "--json").stdout)
        self.assertTrue(u2["preserved_original_backups"])
        self.assertEqual(js_bak.read_bytes(), b"// orig-js\n")

        # Re-install fails safely on symlink collision, and if replaced with another file doesn't overwrite original backup
        self.run_subcmd("install", code=2)
        js_path.unlink()
        js_path.write_bytes(b"// temp-js\n")
        self.run_subcmd("install")
        self.assertEqual(js_bak.read_bytes(), b"// orig-js\n")
        self.run_subcmd("uninstall", "--json")
        self.assertEqual(js_path.read_bytes(), b"// orig-js\n")

        # 4. Dirty/unpushed/stashed bootstrap_checkout preserved, clean upstream clone removed
        origin_repo = self.root / "boot-origin"
        origin_repo.mkdir()
        for fname in ("install.py", "install.sh"):
            shutil.copy2(ROOT / fname, origin_repo / fname)
        for dname in ("presets", "statusline", "resume", "skills"):
            shutil.copytree(ROOT / dname, origin_repo / dname, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".agents"))
        subprocess.run(["git", "init", "-q", "-b", "main", str(origin_repo)], check=True)
        subprocess.run(["git", "-C", str(origin_repo), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(origin_repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "init"],
            check=True,
        )
        boot_repo = self.root / "boot-clone"
        subprocess.run(["git", "clone", "-q", str(origin_repo), str(boot_repo)], check=True)
        (boot_repo / ".better-agy-bootstrap").write_text("", encoding="utf-8")

        def install_from_boot():
            subprocess.run(
                [sys.executable, "-B", str(boot_repo / "install.py"), "install", "--gemini-home", str(self.home), "--bootstrap-checkout", str(boot_repo)],
                cwd=boot_repo, env=self.env, check=True, timeout=10,
            )

        # Case A: dirty working tree
        install_from_boot()
        (boot_repo / "statusline/statusline.config.json").write_text('{"modified": true}\n', encoding="utf-8")
        u_dirty = json.loads(self.run_cli("uninstall", "--gemini-home", str(self.home), "--json", cwd=self.root).stdout)
        self.assertFalse(u_dirty["bootstrap_removed"])
        self.assertEqual(u_dirty["preserved_bootstrap_checkout"], str(boot_repo))
        self.assertTrue(boot_repo.is_dir())

        # Case B: stash entry in clean working tree
        subprocess.run(["git", "-C", str(boot_repo), "stash", "push", "-qm", "wip-stash"], check=True)
        install_from_boot()
        u_stash = json.loads(self.run_cli("uninstall", "--gemini-home", str(self.home), "--json", cwd=self.root).stdout)
        self.assertFalse(u_stash["bootstrap_removed"])
        self.assertEqual(u_stash["preserved_bootstrap_checkout"], str(boot_repo))
        subprocess.run(["git", "-C", str(boot_repo), "stash", "clear"], check=True)

        # Case C: local branch commit without upstream (and even after switching back to clean main)
        subprocess.run(["git", "-C", str(boot_repo), "checkout", "-qb", "local-wip"], check=True)
        (boot_repo / "notes.txt").write_text("unpushed branch\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(boot_repo), "add", "notes.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(boot_repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "local wip"],
            check=True,
        )
        install_from_boot()
        u_no_upstream = json.loads(self.run_cli("uninstall", "--gemini-home", str(self.home), "--json", cwd=self.root).stdout)
        self.assertFalse(u_no_upstream["bootstrap_removed"])
        self.assertEqual(u_no_upstream["preserved_bootstrap_checkout"], str(boot_repo))

        subprocess.run(["git", "-C", str(boot_repo), "checkout", "-q", "main"], check=True)
        install_from_boot()
        u_other_branch = json.loads(self.run_cli("uninstall", "--gemini-home", str(self.home), "--json", cwd=self.root).stdout)
        self.assertFalse(u_other_branch["bootstrap_removed"])
        self.assertEqual(u_other_branch["preserved_bootstrap_checkout"], str(boot_repo))

        # Clean after deleting local-wip branch -> removed
        subprocess.run(["git", "-C", str(boot_repo), "branch", "-qD", "local-wip"], check=True)
        install_from_boot()
        u_clean = json.loads(self.run_cli("uninstall", "--gemini-home", str(self.home), "--json", cwd=self.root).stdout)
        self.assertTrue(u_clean["bootstrap_removed"])
        self.assertIsNone(u_clean["preserved_bootstrap_checkout"])
        self.assertFalse(boot_repo.exists())

    def test_had_original_with_user_edit_and_reinstall_keeps_edit_and_backup_on_uninstall(self):
        self.powerline.mkdir(parents=True)
        cfg_path = self.powerline / "statusline.config.json"
        cfg_path.write_bytes(b'{"theme":"pre-existing"}\n')
        cfg_path.chmod(0o640)

        self.run_subcmd("install")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["theme"] = "nord"
        cfg["userFlag"] = True
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        # Reinstall preserves user edits and marks user_customized_config=True
        self.run_subcmd("install")
        self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["theme"], "nord")

        # Uninstall MUST NOT overwrite user's edited config and MUST preserve original backup
        uninst = json.loads(self.run_subcmd("uninstall", "--json").stdout)
        self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["theme"], "nord")
        self.assertTrue(json.loads(cfg_path.read_text(encoding="utf-8"))["userFlag"])
        bak = self.backup_path_for(cfg_path)
        self.assertIn(str(bak), uninst["preserved_original_backups"])
        self.assertTrue(bak.is_file())
        self.assertEqual(bak.read_bytes(), b'{"theme":"pre-existing"}\n')

    def test_backup_names_isolated_across_directories_and_only_restored_removed(self):
        dir_a = self.root / "powerline-a"
        dir_b = self.root / "powerline-b"
        dir_a.mkdir()
        dir_b.mkdir()
        orig_a = dir_a / "statusline.js"
        orig_a.write_bytes(b"// orig-A\n")

        self.run_cli("install", "--gemini-home", str(self.home), "--powerline-dir", str(dir_a))
        # Modify A so its backup stays preserved after uninstalling A
        orig_a.write_bytes(b"// user-edited-A\n")
        uninst_a = json.loads(self.run_cli("uninstall", "--gemini-home", str(self.home), "--json").stdout)
        bak_a = self.backup_path_for(orig_a)
        self.assertIn(str(bak_a), uninst_a["preserved_original_backups"])
        self.assertTrue(bak_a.is_file())

        # Now install into empty dir_b (had_original=False) — must not mistake A's backup for B's!
        self.run_cli("install", "--gemini-home", str(self.home), "--powerline-dir", str(dir_b))
        uninst_b = json.loads(self.run_cli("uninstall", "--gemini-home", str(self.home), "--json").stdout)
        self.assertFalse((dir_b / "statusline.js").exists())
        self.assertIn(str(bak_a), uninst_b["preserved_original_backups"])
        self.assertTrue(bak_a.is_file())
        self.assertEqual(bak_a.read_bytes(), b"// orig-A\n")

    def test_task_link_repo_root_symlink_swap_rejected_on_uninstall(self):
        work1 = self.root / "work-one"
        work2 = self.root / "work-two"
        for w in (work1, work2):
            w.mkdir()
            subprocess.run(["git", "init", "-q", str(w)], check=True)
        self.run_subcmd("install", "--enable-task", str(work1))
        self.run_cli("task", "enable", str(work2), "--gemini-home", str(self.home))

        shutil.rmtree(work1)
        work1.symlink_to(work2, target_is_directory=True)
        uninst = json.loads(self.run_subcmd("uninstall", "--json").stdout)
        self.assertIn(str(work1 / ".agents/skills/agy-task"), uninst["skipped_unsafe_links"])
        # Because work2 had its own legitimate registered task_link in the manifest, work2's own entry removes work2;
        # verify with work2 NOT registered in manifest so work1 symlink swap does NOT touch work2!
        work3 = self.root / "work-three"
        work3.mkdir()
        subprocess.run(["git", "init", "-q", str(work3)], check=True)
        work4 = self.root / "work-four"
        work4.mkdir()
        (work4 / ".agents/skills").mkdir(parents=True)
        protected = work4 / ".agents/skills/agy-task"
        protected.symlink_to(self.repo / "skills/agy-task")
        self.run_subcmd("install", "--enable-task", str(work3))
        shutil.rmtree(work3)
        work3.symlink_to(work4, target_is_directory=True)
        uninst2 = json.loads(self.run_subcmd("uninstall", "--json").stdout)
        self.assertTrue(protected.is_symlink())
        self.assertIn(str(work3 / ".agents/skills/agy-task"), uninst2["skipped_unsafe_links"])

    def test_orchestrator_planner_executor_independent_tracking_and_rollback(self):
        self.write_settings({"model": "M"})
        self.run_subcmd("install")

        # Only --planner set -> user manually sets executor -> apply new --planner -> rollback leaves executor intact
        self.run_subcmd("preset", "apply", "inline-scroll", "--planner", "P1", "--json")
        s = self.read_settings()
        s["orchestrator"]["executor"] = "E-USER"
        self.write_settings(s)

        self.run_subcmd("preset", "apply", "inline-scroll", "--planner", "P2", "--json")
        self.assertEqual(self.read_settings()["orchestrator"], {"planner": "P2", "executor": "E-USER"})

        rb = json.loads(self.run_subcmd("preset", "rollback", "--json").stdout)
        self.assertIn("orchestrator.planner", rb["restored_keys"])
        self.assertEqual(rb["skipped_modified_keys"], [])
        self.assertEqual(self.read_settings()["orchestrator"], {"executor": "E-USER"})

        # Both --planner & --executor set -> user edits only executor -> partial rollback removes planner, skips executor -> --force removes empty orchestrator
        self.write_settings({"model": "M"})
        self.run_subcmd("preset", "apply", "inline-scroll", "--planner", "P1", "--executor", "E1", "--json")
        s2 = self.read_settings()
        s2["orchestrator"]["executor"] = "E-MOD"
        self.write_settings(s2)

        rb_partial = json.loads(self.run_subcmd("preset", "rollback", "--json").stdout)
        self.assertIn("orchestrator.planner", rb_partial["restored_keys"])
        self.assertEqual([item["key"] for item in rb_partial["skipped_modified_keys"]], ["orchestrator.executor"])
        self.assertEqual(self.read_settings()["orchestrator"], {"executor": "E-MOD"})

        rb_force = json.loads(self.run_subcmd("preset", "rollback", "--force", "--json").stdout)
        self.assertIn("orchestrator.executor", rb_force["restored_keys"])
        self.assertNotIn("orchestrator", self.read_settings())

        # Pre-existing empty orchestrator container stays empty dict after rollback
        self.write_settings({"model": "M", "orchestrator": {}})
        self.run_subcmd("preset", "apply", "inline-scroll", "--planner", "P1", "--json")
        self.run_subcmd("preset", "rollback", "--json")
        self.assertEqual(self.read_settings().get("orchestrator"), {})


if __name__ == "__main__":
    unittest.main()
