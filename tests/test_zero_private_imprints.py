# SPDX-License-Identifier: AGPL-3.0-or-later
"""Open-source repository hygiene, license, SPDX, and asset integrity gate."""
from __future__ import annotations

import os
import re
import subprocess
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ALLOWED_HOME_USERS = frozenset({"user", "alex"})
ALLOWED_EMAIL_DOMAINS = frozenset({"example.com", "example.invalid", "users.noreply.github.com"})

HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])(?:/home|/Users)/([A-Za-z0-9._-]+)(?:/|$|\b)")
RFC1918_RE = re.compile(
    r"(?<![0-9.])(?:10\.(?:\d{1,3}\.){2}\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?![0-9.])"
)
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})(?![A-Za-z0-9-])")

SPDX_AGPL = "SPDX-License-Identifier: AGPL-3.0-or-later"
SVG_ASSETS = (
    "assets/hero-demo.svg",
    "assets/architecture-dark.svg",
    "assets/architecture-light.svg",
)


def iter_repo_files() -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(ROOT, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames if d not in (".git", "__pycache__", ".pytest_cache", "build", "dist")
        )
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.suffix == ".pyc":
                continue
            files.append(path)
    return files


def scan_hygiene_violations(text: str) -> list[str]:
    violations: list[str] = []
    for match in HOME_PATH_RE.finditer(text):
        user = match.group(1)
        if user not in ALLOWED_HOME_USERS:
            violations.append(f"non-placeholder home path: {match.group(0)}")
    for match in RFC1918_RE.finditer(text):
        octets = [int(part) for part in match.group(0).split(".")]
        if all(0 <= octet <= 255 for octet in octets):
            violations.append(f"private IPv4 literal: {match.group(0)}")
    for match in EMAIL_RE.finditer(text):
        domain = match.group(1).casefold()
        if domain not in ALLOWED_EMAIL_DOMAINS:
            violations.append(f"non-placeholder email domain: {domain}")
    return violations


class RepositoryHygieneTests(unittest.TestCase):
    def test_all_repository_files_pass_hygiene_checks(self):
        findings: dict[str, list[str]] = {}
        for path in iter_repo_files():
            rel = path.relative_to(ROOT).as_posix()
            if path.is_symlink():
                hits = scan_hygiene_violations(os.readlink(path))
            else:
                text = path.read_bytes().decode("utf-8", errors="ignore")
                hits = scan_hygiene_violations(text)
            if hits:
                findings[rel] = sorted(set(hits))
        self.assertEqual(findings, {}, f"repository hygiene violations found: {findings}")

    def test_git_history_passes_hygiene_checks(self):
        if not (ROOT / ".git").exists():
            self.skipTest("no .git directory present")
        refs = subprocess.run(
            ["git", "-C", str(ROOT), "for-each-ref", "--count=1", "--format=%(refname)", "refs/heads", "refs/tags"],
            capture_output=True,
            text=True,
            check=True,
        )
        if not refs.stdout.strip():
            self.skipTest("repository has no commits yet")
        log_proc = subprocess.run(
            ["git", "-C", str(ROOT), "log", "--all", "--format=%H%n%an%n%ae%n%cn%n%ce%n%s%n%b"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        hits = sorted(set(scan_hygiene_violations(log_proc.stdout)))
        self.assertEqual(hits, [], f"git history hygiene violations found: {hits}")

    def test_spdx_headers_licenses_and_svg_assets(self):
        missing_spdx: list[str] = []
        for path in iter_repo_files():
            rel = path.relative_to(ROOT).as_posix()
            is_first_party_script = (
                path.suffix == ".py"
                or rel == "install.sh"
                or rel.startswith("resume/bin/")
            )
            if is_first_party_script:
                head = path.read_text(encoding="utf-8", errors="ignore")[:512]
                if SPDX_AGPL not in head:
                    missing_spdx.append(rel)
        self.assertEqual(missing_spdx, [], f"missing AGPL SPDX header in: {missing_spdx}")

        license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("GNU AFFERO GENERAL PUBLIC LICENSE", license_text)

        notices_text = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.assertIn("MIT License", notices_text)
        self.assertIn("agy-powerline", notices_text)

        bundle_head = (ROOT / "statusline/statusline.js").read_text(encoding="utf-8")[:2048]
        self.assertIn("SPDX-License-Identifier: MIT", bundle_head)

        for rel in SVG_ASSETS:
            svg_path = ROOT / rel
            self.assertTrue(svg_path.is_file(), rel)
            root = ET.fromstring(svg_path.read_text(encoding="utf-8"))
            self.assertTrue(root.tag.endswith("svg"), (rel, root.tag))


if __name__ == "__main__":
    unittest.main()
