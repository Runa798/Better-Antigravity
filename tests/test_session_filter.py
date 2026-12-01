# SPDX-License-Identifier: AGPL-3.0-or-later
"""Isolated native-index, bilingual PTY, wrapper routing, and interception tests."""
import sys
sys.dont_write_bytecode = True
from contextlib import closing, nullcontext, redirect_stdout
import errno
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import pty
import re
import select
import signal
import sqlite3
import struct
import subprocess
import tempfile
import termios
import time
from types import SimpleNamespace
import unicodedata
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "resume"
SCRIPT = HERE / "agy_session_filter.py"
ESC_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def load_session_module():
    spec = importlib.util.spec_from_file_location("agy_session_filter", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["agy_session_filter"] = module
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


_PENDIN_MASK = getattr(termios, "PENDIN", 0) | (0x20000000 if sys.platform == "darwin" else 0)


def _normalize_termios(attrs):
    """Mask kernel-internal tty state bits (e.g., XNU PENDIN) when comparing termios attrs."""
    return [attrs[0], attrs[1], attrs[2], attrs[3] & ~_PENDIN_MASK, *attrs[4:]]


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sf = load_session_module()

    def setUp(self):
        self.sf = self.__class__.sf
        self.temp = tempfile.TemporaryDirectory(prefix="FAKE_agy_filter_")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.native = self.home / ".gemini/antigravity-cli"
        self.native.mkdir(parents=True)
        self.state = self.root / "state"
        self.project = self.root / "project"
        (self.project / ".git").mkdir(parents=True)
        self.other = self.root / "other"
        (self.other / ".git").mkdir(parents=True)
        self.db = self.native / "conversation_summaries.db"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "CREATE TABLE conversation_summaries ("
                + ", ".join(
                    name + (" INTEGER" if name in ("step_count", "nesting_depth", "last_user_input_step_index") else " TEXT")
                    for name in self.sf.COLUMNS
                )
                + ")"
            )
        self.history = self.native / "history.jsonl"
        self.history.write_text("not-json\n[]\nnull\n", encoding="utf-8")
        (self.native / "annotations").mkdir()
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            BETTER_AGY_STATE_ROOT=str(self.state),
            BETTER_AGY_LANG="zh-CN",
            PYTHONDONTWRITEBYTECODE="1",
        )
        for key in ("AGY_SESSION_FILTER_ENTRY", "BETTER_AGY_BIN", "LC_ALL"):
            self.env.pop(key, None)
        env_patch = mock.patch.dict(
            os.environ,
            {"HOME": str(self.home), "BETTER_AGY_STATE_ROOT": str(self.state), "BETTER_AGY_LANG": "zh-CN"},
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def add(self, cid, **values):
        row = dict.fromkeys(self.sf.COLUMNS, "")
        row.update(
            conversation_id=cid,
            title="",
            preview="",
            step_count=2,
            last_modified_time="2026-11-26 08:46:14.040706419+00:00",
            workspace_uris=json.dumps([self.project.as_uri() + "/"]),
            nesting_depth=0,
            last_user_input_step_index=-1,
        )
        row.update(values)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "INSERT INTO conversation_summaries VALUES (" + ",".join("?" for _ in self.sf.COLUMNS) + ")",
                [row[key] for key in self.sf.COLUMNS],
            )
        return cid

    def hist(self, **values):
        row = {"type": "user", "timestamp": 1700000000, "workspace": str(self.project)}
        row.update(values)
        with self.history.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    def discover(self, include_empty=False, cwd=None):
        return self.sf.discover_sessions(self.home, self.state, cwd or self.project, include_empty)

    def by_id(self, **kw):
        return {row["conversation_id"]: row for row in self.discover(**kw)}

    def cli(self, *args, env=None, cwd=None):
        cwd = cwd or self.project
        command = [sys.executable, "-B", str(SCRIPT), *args]
        if args and args[0] in ("list", "show", "tag", "pick"):
            command.extend(["--gemini-home", str(self.home), "--state-root", str(self.state), "--cwd", str(cwd)])
        return subprocess.run(command, capture_output=True, text=True, timeout=6, env=env or self.env, cwd=cwd)

    def seed(self):
        self.add("main-1111", title="当前中文主会话", preview="主会话内容", step_count=138, last_modified_time="2026-11-26T09:01:00.900000111Z")
        self.add("main-2222", title="第二主会话", preview="第二段", last_modified_time="2026-11-26T09:01:00.100000999Z")
        self.add("branch-111", title="当前分会话 [branch]", preview="分线内容")
        self.add("child-1111", title="内部子代理", parent_conversation_id="main-1111")
        self.add("batch-1111", preview="批处理正文", agent_name="Custom Auditor")
        self.add("other-main", title="外部主会话", workspace_uris=json.dumps([str(self.other)]))
        self.add("other-branch", title="外部分会话", workspace_uris=json.dumps([str(self.other)]))
        self.add("empty-child", step_count=0, parent_conversation_id="main-1111")
        return self.by_id()

    def make_fake_agy(self):
        bin_dir = self.root / "fake-bin"
        bin_dir.mkdir(exist_ok=True)
        out_file = self.root / "fake-agy-exec.json"
        fake_agy = bin_dir / "agy"
        fake_agy.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"Path({str(out_file)!r}).write_text(json.dumps({{'argv': sys.argv[1:], 'cwd': os.getcwd()}}), encoding='utf-8')\n"
            "print('FAKE_AGY_EXEC:' + json.dumps(sys.argv[1:]), flush=True)\n",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)
        return bin_dir, fake_agy, out_file

    def _outcome_failure_count(self) -> int:
        outcome = getattr(self, "_outcome", None)
        result = getattr(outcome, "result", None) if outcome is not None else None
        outcome_errors = sum(
            1
            for item in (getattr(outcome, "errors", ()) or ())
            if (item[1] if isinstance(item, tuple) and len(item) >= 2 else item) is not None
        )
        return (
            len(getattr(result, "failures", ()) or ())
            + len(getattr(result, "errors", ()) or ())
            + outcome_errors
        )

    def _track_pty(self, process):
        baseline = self._outcome_failure_count()

        def _cleanup():
            outcome = getattr(self, "_outcome", None)
            prior_failed = self._outcome_failure_count() > baseline or bool(
                getattr(outcome, "expectedFailure", None)
            )
            process.close(check=not prior_failed)

        self.addCleanup(_cleanup)
        return process


class DiscoveryTests(Fixture):
    def test_display_title_precedence_parent_lookup_and_fallbacks(self):
        self.add("child-named", parent_conversation_id=" parent-title-1111 ", agent_name=" self ")
        self.add("parent-title-1111", title=" 父会话标题 ", preview="不采用的预览")
        self.add("parent-preview-2222", preview=" \n父会话预览首行\n第二行 ")
        self.add("parent-blank-3333")
        cases = [
            ("own-title", {"title": " 自有标题 ", "preview": "预览", "parent_conversation_id": "parent-title-1111"}, "自有标题"),
            ("own-preview", {"title": " \t", "preview": " \n预览首行\n第二行 ", "parent_conversation_id": "parent-title-1111"}, "预览首行"),
            ("child-default", {"parent_conversation_id": "parent-title-1111"}, "subagent ← 父会话标题 (parent-t)"),
            ("child-preview", {"parent_conversation_id": "parent-preview-2222", "agent_name": "reviewer"}, "reviewer ← 父会话预览首行 (parent-p)"),
            ("child-missing", {"parent_conversation_id": "missing-parent", "agent_name": "worker"}, "worker ← missing-"),
            ("child-blank", {"parent_conversation_id": "parent-blank-3333"}, "subagent ← parent-b"),
            ("agent-only", {"agent_name": " Auditor "}, "Auditor"),
            ("typed-subagent", {"agent_name": " named-child "}, "named-child"),
            ("untitled", {}, "(无标题会话)"),
        ]
        for cid, values, _ in cases:
            self.add(cid, **values)
        self.sf.save_override(self.state, "typed-subagent", "subagent")
        rows = self.by_id()
        self.assertEqual(rows["child-named"]["display_title"], "self ← 父会话标题 (parent-t)")
        for cid, _, expected in cases:
            self.assertEqual(rows[cid]["display_title"], expected, cid)
        self.assertEqual(rows["own-title"]["title"], " 自有标题 ")
        self.assertEqual(rows["own-preview"]["preview"], " \n预览首行\n第二行 ")
        self.assertEqual({row["conversation_id"] for row in self.sf.filter_sessions(rows.values(), types="subagent", query="父会话标题")}, {"child-named", "child-default"})
        self.assertEqual([row["conversation_id"] for row in self.sf.filter_sessions(rows.values(), types="subagent", query="SELF")], ["child-named"])

    def test_timestamp_nanoseconds_nulls_and_order(self):
        self.add("older", title="old", last_modified_time="2026-11-26 08:46:14.040706419+00:00")
        self.add("newer", title="new", last_modified_time="2026-11-26T08:46:14.140706999Z")
        self.add("nulls", title=None, preview=None, step_count=None, last_modified_time=None, workspace_uris=None, agent_name=None, nesting_depth=None, last_user_input_step_index=None)
        rows = self.discover(True)
        self.assertEqual([row["conversation_id"] for row in rows], ["newer", "older", "nulls"])
        self.assertLess(self.sf.parse_timestamp("2026-11-26T00:00:00.000001001Z"), self.sf.parse_timestamp("2026-11-26T00:00:00.000002001+00:00"))
        self.assertEqual(rows[-1]["last_user_input_step_index"], -1)
        self.assertEqual(self.sf.parse_timestamp("invalid"), 0)
        self.assertEqual(self.sf.parse_timestamp("2026-11-26T00:00:00.1Z"), self.sf.parse_timestamp("2026-11-26T00:00:00.100000+00:00"))
        self.assertEqual(self.sf.parse_timestamp("2026-11-26T00:00:00.1234+00:00"), self.sf.parse_timestamp("2026-11-26T00:00:00.123400Z"))

    def test_missing_database_and_table(self):
        self.assertEqual(self.sf.discover_sessions(self.root / "absent"), [])
        self.db.unlink()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE unrelated(a)")
        self.assertEqual(self.discover(), [])

    def test_readonly_source_and_wal_are_not_omitted(self):
        self.add("base", title="base")
        before = file_hash(self.db)
        self.assertEqual(len(self.discover()), 1)
        self.assertEqual(file_hash(self.db), before)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            row = dict.fromkeys(self.sf.COLUMNS, "")
            row.update(conversation_id="wal-row", title="wal", step_count=1, last_user_input_step_index=-1)
            db.execute("INSERT INTO conversation_summaries VALUES (" + ",".join("?" for _ in self.sf.COLUMNS) + ")", [row[k] for k in self.sf.COLUMNS])
            db.commit()
            self.assertTrue(Path(str(self.db) + "-wal").exists())
            self.assertIn("wal-row", self.by_id())

    def test_history_cid_first_prompt_and_one_turn_without_cid(self):
        self.add("known", preview="another")
        self.hist(conversationId="known", display="/model")
        self.hist(conversationId="known", display="首条用户输入")
        self.hist(conversationId="known", display="later")
        self.add("one-turn", preview="  新的一轮输入内容  ")
        self.hist(display="新的一轮输入内容")
        self.add("slash-only", preview="/help")
        self.hist(display="/help")
        rows = self.by_id()
        self.assertEqual(rows["known"]["type"], "main")
        self.assertEqual(rows["known"]["hist_first_prompt"], "首条用户输入")
        self.assertEqual(rows["one-turn"]["type"], "main")
        self.assertEqual(rows["slash-only"]["type"], "headless")

    def test_classification_signals_and_precedence(self):
        cases = [
            ("title-main", {"title": "main"}, "main"),
            ("step-main", {"last_user_input_step_index": 0}, "main"),
            ("parent", {"parent_conversation_id": "p", "battle_id": "battle", "title": "分会话", "agent_name": "agent"}, "subagent"),
            ("depth", {"nesting_depth": 1, "title": "main"}, "subagent"),
            ("battle", {"battle_id": "b", "agent_name": "agent"}, "branch"),
            ("group", {"group_id": "g"}, "branch"),
            ("prompt-branch", {"preview": "专项分线会话"}, "branch"),
            ("title-branch", {"title": "[FoRk] test"}, "branch"),
            ("history-branch", {}, "branch"),
            ("subpath", {"title": "nested", "workspace_uris": json.dumps([str(self.project / "src")])}, "main"),
            ("worktree", {"title": "worktree", "workspace_uris": json.dumps([str(self.root / ".gemini/antigravity-cli/worktrees/name")])}, "branch"),
            ("dash-worktree", {"title": "worktree", "workspace_uris": json.dumps([str(self.root / "repo-worktrees/name")])}, "branch"),
            ("nested-worktree", {"title": "worktree", "workspace_uris": json.dumps([str(self.project / "workspace/v2-production-worktrees/content")])}, "branch"),
            ("slash-worktree", {"title": "worktree", "workspace_uris": json.dumps([str(self.project / "worktrees/name")])}, "branch"),
            ("path-without-interactive", {"workspace_uris": json.dumps([str(self.project / "worktrees/name")])}, "headless"),
            ("named", {"agent_name": "Custom Tool", "title": "named", "workspace_uris": json.dumps([str(self.project / "src")])}, "headless"),
            ("unnamed", {"preview": "one batch prompt"}, "headless"),
            ("space-fields", {"title": "main", "parent_conversation_id": " ", "agent_name": "\t", "battle_id": " ", "group_id": " "}, "main"),
        ]
        for cid, values, expected in cases:
            self.add(cid, **values)
        self.hist(conversationId="history-branch", display="分线会话：research")
        for cwd in (self.project, self.project / "src", self.other, self.root, self.home):
            rows = self.by_id(cwd=cwd)
            for cid, _, expected in cases:
                with self.subTest(cwd=cwd, cid=cid):
                    self.assertEqual(rows[cid]["type"], expected)
        self.add("tag", parent_conversation_id="p", title="分会话")
        ann = self.native / "annotations/tag.pbtxt"
        ann.write_bytes(b'tags: "noise"\ntags: "session:main"\npinned: true\nstarred: true\narchived: true\n\xff')
        before = file_hash(ann)
        self.assertEqual(self.by_id()["tag"]["type"], "main")
        self.sf.save_override(self.state, "tag", "headless")
        self.assertEqual(self.by_id()["tag"]["type"], "headless")
        self.assertEqual(file_hash(ann), before)
        self.assertTrue(all(self.by_id()["tag"][key] for key in ("pinned", "starred", "archived")))

    def test_project_paths_exact_subpath_and_gitdir_resolution(self):
        self.add("exact", title="exact", workspace_uris=json.dumps([self.project.as_uri() + "/"]))
        self.add("space", title="space", workspace_uris=json.dumps([(self.project / "有 空格").as_uri()]))
        self.add("not-prefix", title="other", workspace_uris=json.dumps([str(self.project) + "-other"]))
        self.add("both", title="both", workspace_uris=json.dumps([str(self.project), str(self.project / "sub")]))
        self.add("bad", title="bad", workspace_uris="malformed")
        rows = self.by_id()
        self.assertTrue(rows["exact"]["exact_match"])
        self.assertFalse(rows["both"]["subpath_match"])
        self.assertEqual(rows["both"]["type"], "main")
        self.assertTrue(rows["space"]["subpath_match"])
        self.assertEqual(rows["space"]["workspace_paths"], [str(self.project / "有 空格")])
        self.assertFalse(rows["not-prefix"]["in_project"])
        self.assertEqual(rows["bad"]["workspace_paths"], [])
        worktree = self.root / "worktree"
        worktree.mkdir()
        gitdir = self.project / ".git/worktrees/feature"
        gitdir.mkdir(parents=True)
        (worktree / ".git").write_text("gitdir: ../project/.git/worktrees/feature\n")
        nested = worktree / "src"
        nested.mkdir()
        self.assertEqual(self.sf.resolve_project_root(nested), self.project)
        self.assertEqual(self.sf.resolve_project_root(self.other / "missing"), self.other)
        plain = self.root / "plain"
        plain.mkdir()
        with mock.patch.object(Path, "is_dir", return_value=False), mock.patch.object(Path, "is_file", return_value=False):
            self.assertEqual(self.sf.resolve_project_root(plain), plain)
        self.assertEqual(self.sf.normalize_path("file:///"), "/")

    def test_non_git_parents_only_match_exact_workspaces(self):
        self.project = self.home / "projects/project"
        self.other = self.home / "projects/other"
        for repo in (self.project, self.other):
            (repo / ".git").mkdir(parents=True)
        nested = self.project / "src"
        nested.mkdir()
        self.seed()
        for cid, workspace in (
            ("root-main", self.root),
            ("home-main", self.home),
            ("projects-main", self.home / "projects"),
            ("nested-main", nested),
            ("prefix-main", Path(str(self.project) + "-other")),
        ):
            self.add(cid, title=cid, workspace_uris=json.dumps([str(workspace)]))
        expected_types = {cid: row["type"] for cid, row in self.by_id().items()}
        expected_project_ids = {"main-1111", "main-2222", "branch-111", "child-1111", "batch-1111", "nested-main"}
        cases = (
            (self.root, {"root-main"}),
            (self.home, {"home-main"}),
            (self.home / "projects", {"projects-main"}),
            (self.project, expected_project_ids),
            (nested, expected_project_ids),
        )
        for cwd, expected_current in cases:
            with self.subTest(cwd=cwd):
                with mock.patch.object(self.sf, "resolve_project_root", return_value=self.project if cwd == nested else cwd):
                    rows = self.by_id(cwd=cwd)
                self.assertEqual({cid: row["type"] for cid, row in rows.items()}, expected_types)
                for cid in ("main-1111", "main-2222", "other-main", "nested-main", "prefix-main"):
                    self.assertEqual(rows[cid]["type"], "main", cid)
                self.assertEqual({row["conversation_id"] for row in self.sf.filter_sessions(rows.values(), project="current")}, expected_current)
                self.assertEqual(rows["nested-main"]["subpath_match"], cwd in (self.project, nested))
                if not (cwd / ".git").exists() and cwd != nested:
                    self.assertTrue(all(not row["subpath_match"] for row in rows.values()))

    def test_empty_opt_in_and_invalid_overrides(self):
        self.add("empty", step_count=0)
        self.add("whitespace", step_count=-1, title=" \t", preview="\n")
        self.add("real", title="real")
        self.assertEqual(set(self.by_id()), {"real"})
        self.assertEqual(len(self.discover(True)), 3)
        self.state.mkdir()
        path = self.state / "session-type-overrides.json"
        for contents in ("[1]", '{"real":null}', '{"real":[]}', "broken"):
            path.write_text(contents)
            self.assertEqual(self.by_id()["real"]["type"], "main")

    def test_override_auto_atomic_modes_and_native_hashes(self):
        self.add("main", title="main")
        ann = self.native / "annotations/main.pbtxt"
        ann.write_text('tags: "session:branch"\n')
        before = (file_hash(self.db), file_hash(ann), file_hash(self.history))
        self.sf.save_override(self.state, "main", "main")
        path = self.state / "session-type-overrides.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.by_id()["main"]["type"], "main")
        self.sf.save_override(self.state, "main", "auto")
        self.assertEqual(json.loads(path.read_text()), {})
        self.assertEqual(self.by_id()["main"]["type"], "branch")
        self.assertEqual(list(self.state.glob(".session-type-*")), [])
        self.assertEqual((file_hash(self.db), file_hash(ann), file_hash(self.history)), before)

    def test_symlink_project_and_workspace_aliases_match_equivalently(self):
        real_root = self.root / "real-root"
        real_proj = real_root / "proj"
        (real_proj / ".git").mkdir(parents=True)
        (real_proj / "sub").mkdir()
        alias_root = self.root / "alias-root"
        alias_root.symlink_to(real_root)
        alias_proj = alias_root / "proj"
        direct_alias = self.root / "direct-alias"
        direct_alias.symlink_to(real_proj)
        sub_alias = self.root / "sub-alias"
        sub_alias.symlink_to(real_proj / "sub")

        self.add("real-exact", title="real exact", workspace_uris=json.dumps([real_proj.as_uri()]))
        self.add("alias-exact", title="alias exact", workspace_uris=json.dumps([alias_proj.as_uri() + "/"]))
        self.add("direct-sub", title="direct sub", workspace_uris=json.dumps([(direct_alias / "sub").as_uri()]))
        self.add("outside", title="outside", workspace_uris=json.dumps([self.other.as_uri()]))

        for cwd in (real_proj, alias_proj, direct_alias, sub_alias):
            with self.subTest(cwd=cwd):
                rows = self.by_id(cwd=cwd)
                self.assertTrue(rows["real-exact"]["exact_match"])
                self.assertTrue(rows["alias-exact"]["exact_match"])
                self.assertTrue(rows["direct-sub"]["subpath_match"])
                self.assertFalse(rows["outside"]["in_project"])
                self.assertEqual(rows["alias-exact"]["workspace_paths"], [str(alias_proj)])
                self.assertEqual(rows["real-exact"]["workspace_paths"], [str(real_proj)])

        self.assertEqual(self.sf.resolve_project_root(sub_alias).resolve(), real_proj.resolve())
        self.assertEqual(self.sf.resolve_project_root(alias_proj / "sub"), alias_proj)
        plain_alias = alias_root / "plain"
        plain_alias.mkdir()
        with mock.patch.object(Path, "is_dir", return_value=False), mock.patch.object(Path, "is_file", return_value=False):
            self.assertEqual(self.sf.resolve_project_root(plain_alias), plain_alias)

    def test_resolve_project_root_prevents_parent_git_shadow_and_follows_dotdot_traversal(self):
        outer_with_git = self.root / "outer-with-git"
        (outer_with_git / ".git").mkdir(parents=True)
        (outer_with_git / "other" / ".git").mkdir(parents=True)

        repo = self.root / "real-repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "sub" / "deep").mkdir(parents=True)
        (repo / "other").mkdir()

        sub_link = outer_with_git / "link"
        sub_link.symlink_to(repo / "sub")
        repo_alias = outer_with_git / "repo-alias"
        repo_alias.symlink_to(repo)

        # Physical .git of symlink target wins; outer .git must never shadow it.
        self.assertEqual(self.sf.resolve_project_root(sub_link), repo.resolve())
        self.assertEqual(self.sf.resolve_project_root(sub_link / "deep"), repo.resolve())
        # Valid unshadowed repo alias preserves its logical alias spelling.
        self.assertEqual(self.sf.resolve_project_root(repo_alias / "sub"), repo_alias)

        # `..` after symlink follows OS traversal (`link` -> repo/sub, `..` -> repo), not lexical abspath.
        self.assertEqual(self.sf.resolve_project_root(sub_link / ".." / "other"), repo.resolve())
        (repo / "other" / ".git").mkdir()
        self.assertEqual(self.sf.resolve_project_root(sub_link / ".." / "other"), (repo / "other").resolve())

        with mock.patch.object(Path, "is_dir", return_value=False), mock.patch.object(Path, "is_file", return_value=False):
            self.assertEqual(self.sf.resolve_project_root(sub_link / ".." / "other"), (repo / "other").resolve())

    def test_canonical_path_skips_remote_urls_and_history_matches_symlinked_workspaces(self):
        real_proj = self.root / "real-hist-proj"
        (real_proj / ".git").mkdir(parents=True)
        alias_proj = self.root / "alias-hist-proj"
        alias_proj.symlink_to(real_proj)

        prev_cwd = os.getcwd()
        os.chdir(self.project)
        self.addCleanup(os.chdir, prev_cwd)

        remote_uri = "vscode-remote://ssh-remote+box/remote/workspace"
        self.assertEqual(self.sf._canonical_path(remote_uri), remote_uri)
        self.assertFalse(self.sf._canonical_path(remote_uri).startswith(str(self.project)))

        self.add("remote-ws", title="remote", workspace_uris=json.dumps(["vscode-remote://ssh-remote+box" + str(self.project / "sub")]))
        self.add("remote-rel", title="remote2", workspace_uris=json.dumps([remote_uri]))
        self.add("sym-hist-1", preview="via symlink prompt", workspace_uris=json.dumps([real_proj.as_uri()]))
        self.hist(workspace=str(alias_proj), display="via symlink prompt")
        self.add("sym-hist-2", preview="via real prompt", workspace_uris=json.dumps([alias_proj.as_uri()]))
        self.hist(workspace=str(real_proj), display="via real prompt")

        for cwd in (self.project, real_proj, alias_proj, self.other):
            with self.subTest(cwd=cwd):
                rows = self.by_id(cwd=cwd)
                self.assertFalse(rows["remote-ws"]["in_project"])
                self.assertFalse(rows["remote-ws"]["exact_match"])
                self.assertFalse(rows["remote-ws"]["subpath_match"])
                self.assertFalse(rows["remote-rel"]["in_project"])
                self.assertEqual(rows["sym-hist-1"]["type"], "main")
                self.assertEqual(rows["sym-hist-2"]["type"], "main")

    def test_annotations_fallback_when_scandir_raises_permission_error(self):
        self.add("ann-fallback", preview="body", parent_conversation_id="parent-1")
        ann = self.native / "annotations/ann-fallback.pbtxt"
        ann.write_text('starred: true\npinned: true\ntags: "session:main"\n', encoding="utf-8")

        with mock.patch("os.scandir", side_effect=PermissionError("denied")):
            rows = self.by_id()

        self.assertTrue(rows["ann-fallback"]["starred"])
        self.assertTrue(rows["ann-fallback"]["pinned"])
        self.assertEqual(rows["ann-fallback"]["tags"], ["session:main"])
        self.assertEqual(rows["ann-fallback"]["type"], "main")

    def test_symlinked_worktree_gitdir_and_remote_file_uri(self):
        gitdir = self.project / ".git/worktrees/feature"
        gitdir.mkdir(parents=True)

        wt_link_target = self.root / "wt-link"
        wt_link_target.symlink_to(gitdir)
        wt_via_link = self.root / "wt-via-link"
        (wt_via_link / "src").mkdir(parents=True)
        (wt_via_link / ".git").write_text("gitdir: ../wt-link\n", encoding="utf-8")

        other_wt = self.other / ".git/worktrees/alias"
        other_wt.parent.mkdir(parents=True)
        other_wt.symlink_to(gitdir)
        wt_via_other_alias = self.root / "wt-via-other-alias"
        wt_via_other_alias.mkdir()
        (wt_via_other_alias / ".git").write_text("gitdir: ../other/.git/worktrees/alias\n", encoding="utf-8")

        submod_target = self.project / ".git/modules/submod"
        submod_target.mkdir(parents=True)
        submod_link = self.root / "submod-link"
        submod_link.symlink_to(submod_target)
        submod = self.root / "submod"
        submod.mkdir()
        (submod / ".git").write_text("gitdir: ../submod-link\n", encoding="utf-8")

        self.assertEqual(self.sf.resolve_project_root(wt_via_link).resolve(), self.project.resolve())
        self.assertEqual(self.sf.resolve_project_root(wt_via_link / "src").resolve(), self.project.resolve())
        self.assertEqual(self.sf.resolve_project_root(wt_via_other_alias).resolve(), self.project.resolve())
        self.assertEqual(self.sf.resolve_project_root(submod).resolve(), submod.resolve())

        remote_file = "file://buildbox" + str(self.project)
        self.assertEqual(self.sf.normalize_path(remote_file + "/"), remote_file)
        self.assertEqual(self.sf._canonical_path(remote_file), remote_file)
        self.assertEqual(self.sf.normalize_path("file://localhost" + str(self.project) + "/"), str(self.project))
        self.assertEqual(self.sf.normalize_path("file://LOCALHOST" + str(self.project)), str(self.project))

        self.add("remote-file-exact", title="remote file", workspace_uris=json.dumps([remote_file]))
        self.add("remote-file-sub", title="remote file sub", workspace_uris=json.dumps([remote_file + "/sub"]))
        self.add("local-host-file", title="localhost file", workspace_uris=json.dumps(["file://localhost" + str(self.project) + "/"]))

        for cwd in (self.project, self.other):
            with self.subTest(cwd=cwd):
                rows = self.by_id(cwd=cwd)
                self.assertFalse(rows["remote-file-exact"]["in_project"])
                self.assertFalse(rows["remote-file-exact"]["exact_match"])
                self.assertFalse(rows["remote-file-exact"]["subpath_match"])
                self.assertFalse(rows["remote-file-sub"]["in_project"])
                self.assertEqual(rows["local-host-file"]["exact_match"], cwd == self.project)


class CLITests(Fixture):
    def test_parent_cwd_list_main_and_show_preserve_cross_project_types(self):
        self.seed()
        self.add("home-main", title="home", workspace_uris=json.dumps([str(self.home)]))
        self.add("root-main", title="root", workspace_uris=json.dumps([str(self.root)]))
        expected = {"main-1111", "main-2222", "other-main", "home-main", "root-main"}
        for cwd in (self.root, self.home, self.project, self.other):
            with self.subTest(cwd=cwd):
                result = self.cli("list", "--all", "--type", "main", "--limit", "0", "--json", cwd=cwd)
                self.assertEqual(result.returncode, 0, result.stderr)
                data = json.loads(result.stdout)
                self.assertEqual(data["count"], len(expected))
                self.assertEqual({row["conversation_id"] for row in data["sessions"]}, expected)
                for cid in ("main-1111", "other-main"):
                    shown = self.cli("show", cid, "--json", cwd=cwd)
                    self.assertEqual(shown.returncode, 0, shown.stderr)
                    self.assertEqual(json.loads(shown.stdout)["type"], "main")

    def test_subagent_display_title_in_text_json_and_search(self):
        self.add("child-1111", parent_conversation_id="main-1111", agent_name=" self ")
        self.add("main-1111", title=" AI Workflow Optimization ", workspace_uris=json.dumps([str(self.other)]))
        expected = "self ← AI Workflow Optimization (main-111)"
        result = self.cli("list", "--current", "--type", "subagent")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[1].split("\t")[-1], expected)
        for query in ("AI Workflow Optimization", "SELF", "self ←", "main-111"):
            with self.subTest(query=query):
                result = self.cli("list", "--current", "--type", "subagent", "--query", query, "--json")
                self.assertEqual(result.returncode, 0, result.stderr)
                data = json.loads(result.stdout)
                self.assertEqual(data["count"], 1)
                self.assertEqual(data["sessions"][0]["display_title"], expected)

    def test_non_tty_picker_rejects_before_opening_available_dev_tty(self):
        for stdin_tty, stdout_tty in ((False, False), (True, False), (False, True)):
            with self.subTest(stdin_tty=stdin_tty, stdout_tty=stdout_tty):
                with mock.patch.object(self.sf.sys, "stdin") as stdin, mock.patch.object(self.sf.sys, "stdout") as stdout, mock.patch("builtins.open", mock.mock_open()) as terminal_open:
                    stdin.isatty.return_value = stdin_tty
                    stdout.isatty.return_value = stdout_tty
                    with self.assertRaises(self.sf.InteractiveTerminalRequired) as raised:
                        self.sf.run_picker(cwd=self.project, gemini_home=self.home, state_root=self.state)
                    self.assertIn("interactive terminal required", str(raised.exception))
                    terminal_open.assert_not_called()

    def test_piped_picker_with_inherited_controlling_terminal(self):
        harness = (
            "import fcntl,os,subprocess,sys,termios\n"
            "if hasattr(termios,'TIOCSCTTY'):\n"
            "    try:\n"
            "        fcntl.ioctl(0,termios.TIOCSCTTY,0)\n"
            "    except OSError:\n"
            "        pass\n"
            "with open(os.ttyname(0),'r+b',buffering=0), open('/dev/tty','r+b',buffering=0):\n"
            "    print('CONTROLLING_TTY_AVAILABLE',flush=True)\n"
            "    result=subprocess.run(sys.argv[1:],stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=3)\n"
            "sys.stdout.write(result.stdout)\n"
            "sys.stderr.write(result.stderr)\n"
            "sys.exit(result.returncode)\n"
        )
        master, slave = pty.openpty()
        try:
            result = subprocess.run(
                [sys.executable, "-B", "-c", harness, sys.executable, "-B", str(SCRIPT)],
                stdin=slave,
                capture_output=True,
                text=True,
                cwd=self.project,
                env=self.env,
                start_new_session=True,
                timeout=6,
            )
        finally:
            os.close(master)
            os.close(slave)
        self.assertEqual(result.stdout, "CONTROLLING_TTY_AVAILABLE\n")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("interactive terminal required", result.stderr)

    def test_list_json_all_current_types_queries_limits_and_text(self):
        self.seed()

        def rows(*args):
            result = self.cli("list", "--json", *args)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        result = rows()
        self.assertEqual(result["count"], 7)
        self.assertEqual(result["type_filter"], "all")
        self.assertEqual(result["project_filter"], "all")
        self.assertEqual(rows("--current", "--type", "main")["count"], 2)
        for kind, count in (("main", 3), ("branch", 2), ("subagent", 1), ("headless", 1)):
            self.assertEqual(rows("--type", kind)["count"], count)
        self.assertEqual(rows("--project", str(self.project), "--type", "branch,subagent")["count"], 2)
        self.assertEqual(rows("--project", "all", "--type", "all", "--limit", "0")["count"], 7)
        self.assertEqual(rows("--include-empty", "--limit", "0")["count"], 8)
        self.assertEqual(rows("--limit", "1")["count"], 1)
        for query in ("中文", "MAIN-111", "主会话内容", "Custom Auditor", str(self.other)):
            self.assertGreater(rows("--query", query)["count"], 0)
        self.hist(conversationId="main-2222", display="隐含首条输入")
        self.assertEqual(rows("--query", "隐含首条")["count"], 1)
        text = self.cli("list", "--current", "--type", "main")
        self.assertIn("ID\tTYPE\tPROJECT\tSTEPS\tUPDATED\tTITLE / PREVIEW", text.stdout)
        self.assertIn("当前中文主会话", text.stdout)
        invalid = self.cli("list", "--type", "wrong", "--json")
        self.assertEqual(invalid.returncode, 2)
        self.assertEqual(invalid.stdout, "")

    def test_show_exact_prefix_ambiguity_children_and_transcript(self):
        self.seed()
        transcript = self.native / "brain/main-1111/.system_generated/logs/transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n")
        result = self.cli("show", "main-111", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        row = json.loads(result.stdout)
        self.assertEqual(row["conversation_id"], "main-1111")
        self.assertEqual(set(row["child_conversation_ids"]), {"child-1111", "empty-child"})
        self.assertEqual(row["transcript_path"], str(transcript))
        self.assertTrue(row["transcript_exists"])
        self.assertEqual(row["db_path"], str(self.db))
        for prefix, error in (("main-", "ambiguous"), ("missing", "missing")):
            result = self.cli("show", prefix)
            self.assertEqual(result.returncode, 2)
            self.assertIn(error, result.stderr)
        self.add("main-", title="exact ID")
        self.assertEqual(json.loads(self.cli("show", "main-", "--json").stdout)["conversation_id"], "main-")
        self.assertIn("parent_conversation_id", self.cli("show", "child-1111").stdout)

    def test_tag_text_json_auto_and_sources_unchanged(self):
        self.seed()
        before = (file_hash(self.db), file_hash(self.history))
        result = self.cli("tag", "main-111", "branch", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"conversation_id": "main-1111", "override": "branch"})
        self.assertEqual(self.by_id()["main-1111"]["type"], "branch")
        self.assertIn("main-1111: auto", self.cli("tag", "main-1111", "auto").stdout)
        self.assertEqual(self.by_id()["main-1111"]["type"], "main")
        self.assertEqual((file_hash(self.db), file_hash(self.history)), before)

    def test_noninteractive_default_and_wrapper_noargs_list(self):
        self.seed()
        result = self.cli()
        self.assertEqual(result.returncode, 2)
        self.assertIn("interactive terminal required", result.stderr)
        result = subprocess.run([str(HERE / "bin/agy-sessions")], env=self.env, cwd=self.project, capture_output=True, text=True, timeout=6)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("other-main", result.stdout)
        explicit = subprocess.run([str(HERE / "bin/agy-sessions"), "list", "--type", "headless", "--json"], env=self.env, cwd=self.project, capture_output=True, text=True, timeout=6)
        self.assertEqual(json.loads(explicit.stdout)["count"], 1)

    def test_agy_sessions_flag_defaults_to_list_for_noninteractive_and_limit(self):
        self.seed()
        flag_json = subprocess.run(
            [str(HERE / "bin/agy-sessions"), "--current", "--type", "main", "--json"],
            env=self.env,
            cwd=self.project,
            capture_output=True,
            text=True,
            timeout=6,
        )
        self.assertEqual(flag_json.returncode, 0, flag_json.stderr)
        data = json.loads(flag_json.stdout)
        self.assertEqual(data["count"], 2)
        self.assertEqual({row["conversation_id"] for row in data["sessions"]}, {"main-1111", "main-2222"})

        limit_non_tty = subprocess.run(
            [str(HERE / "bin/agy-sessions"), "--limit", "1"],
            env=self.env,
            cwd=self.project,
            capture_output=True,
            text=True,
            timeout=6,
        )
        self.assertEqual(limit_non_tty.returncode, 0, limit_non_tty.stderr)
        self.assertEqual(len(limit_non_tty.stdout.splitlines()), 2)

    def test_check_transcript_lazy_probing_in_discover_and_cli(self):
        self.seed()
        transcript = self.native / "brain/main-1111/.system_generated/logs/transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n", encoding="utf-8")

        default_rows = self.by_id()
        self.assertTrue(default_rows["main-1111"]["transcript_exists"])
        self.assertFalse(default_rows["main-2222"]["transcript_exists"])

        fast_rows = {
            row["conversation_id"]: row
            for row in self.sf.discover_sessions(self.home, self.state, self.project, check_transcript=False)
        }
        self.assertEqual(set(fast_rows), set(default_rows))
        self.assertFalse(fast_rows["main-1111"]["transcript_exists"])
        self.assertEqual(fast_rows["main-1111"]["transcript_path"], str(transcript))

        probed_transcripts = []
        orig_is_file = Path.is_file

        def spy_is_file(path_obj):
            if path_obj.name == "transcript.jsonl":
                probed_transcripts.append(str(path_obj))
            return orig_is_file(path_obj)

        with mock.patch.object(Path, "is_file", spy_is_file):
            # Table list skips transcript probing completely
            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    self.sf.main(["list", "--gemini-home", str(self.home), "--state-root", str(self.state), "--cwd", str(self.project)]),
                    0,
                )
            self.assertEqual(probed_transcripts, [])

            # JSON list probes only the returned slice (limit 1)
            probed_transcripts.clear()
            res_json = self.cli("list", "--current", "--type", "main", "--limit", "1", "--json")
            self.assertEqual(res_json.returncode, 0, res_json.stderr)
            self.assertTrue(json.loads(res_json.stdout)["sessions"][0]["transcript_exists"])

            out_json = io.StringIO()
            with redirect_stdout(out_json):
                self.assertEqual(
                    self.sf.main(["list", "--current", "--type", "main", "--limit", "1", "--json", "--gemini-home", str(self.home), "--state-root", str(self.state), "--cwd", str(self.project)]),
                    0,
                )
            self.assertTrue(json.loads(out_json.getvalue())["sessions"][0]["transcript_exists"])
            self.assertEqual(probed_transcripts, [str(transcript)])

            # Show probes only the selected session
            probed_transcripts.clear()
            show_json = io.StringIO()
            with redirect_stdout(show_json):
                self.assertEqual(
                    self.sf.main(["show", "main-111", "--json", "--gemini-home", str(self.home), "--state-root", str(self.state), "--cwd", str(self.project)]),
                    0,
                )
            self.assertTrue(json.loads(show_json.getvalue())["transcript_exists"])
            self.assertEqual(probed_transcripts, [str(transcript)])

    def test_list_relative_project_resolves_against_cwd_and_preserves_nonlocal_projects(self):
        work = self.root / "work"
        repo = work / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "sub").mkdir()
        work_link = self.root / "work-link"
        work_link.symlink_to(work)
        decoy_repo = self.other / "repo"
        (decoy_repo / ".git").mkdir(parents=True)

        prev_cwd = os.getcwd()
        os.chdir(self.other)
        self.addCleanup(os.chdir, prev_cwd)

        self.add("work-repo-main", title="work repo", workspace_uris=json.dumps([repo.as_uri()]))
        self.add("work-repo-sub", title="work sub", workspace_uris=json.dumps([(repo / "sub").as_uri()]))
        self.add("decoy-repo-main", title="decoy repo", workspace_uris=json.dumps([decoy_repo.as_uri()]))
        self.add("remote-id-sess", title="remote id", project_id="remote-proj", workspace_uris="[]")
        self.add("remote-uri-sess", title="remote uri", workspace_uris=json.dumps(["file://buildbox/work/repo"]))

        def run_list(cwd_arg, project_arg):
            res = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPT),
                    "list",
                    "--gemini-home",
                    str(self.home),
                    "--state-root",
                    str(self.state),
                    "--cwd",
                    str(cwd_arg),
                    "--project",
                    project_arg,
                    "--json",
                ],
                cwd=self.other,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=6,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            return json.loads(res.stdout)

        self.assertEqual(
            {row["conversation_id"] for row in run_list(work, "repo")["sessions"]},
            {"work-repo-main", "work-repo-sub"},
        )
        self.assertEqual(
            {row["conversation_id"] for row in run_list(work_link, "./repo")["sessions"]},
            {"work-repo-main", "work-repo-sub"},
        )
        self.assertEqual(
            {row["conversation_id"] for row in run_list(work, "remote-proj")["sessions"]},
            {"remote-id-sess"},
        )
        self.assertEqual(
            {row["conversation_id"] for row in run_list(work, "file://buildbox/work/repo")["sessions"]},
            {"remote-uri-sess"},
        )
        self.assertEqual(run_list(work, "nonexistent-rel-proj")["count"], 0)


class PTYProcess:
    def __init__(self, command, cwd, env, width=200, height=24, grace_timeout=2.0, term_timeout=0.8):
        self.master = None
        self.slave = None
        self.proc = None
        self.output = b""
        self._closed = False
        self.forced_kill = False
        self.grace_timeout = grace_timeout
        self.term_timeout = term_timeout
        master, slave = pty.openpty()
        self.master = master
        self.slave = slave
        try:
            os.set_blocking(master, False)
            self.old = termios.tcgetattr(slave)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))
            self.proc = subprocess.Popen(
                command,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=cwd,
                env=env,
                start_new_session=True,
            )
            self.drain_until(lambda: b"\x1b[H\x1b[2J" in self.output)
            self.settle()
        except BaseException:
            self.close(check=False)
            raise

    def _write_all(self, data, timeout=2.0, raise_on_timeout=True):
        if self.master is None or not data:
            return True
        view = memoryview(data)
        deadline = time.monotonic() + timeout
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if raise_on_timeout:
                    raise AssertionError(
                        f"PTY write timed out after {timeout:.2f}s with {len(view)} bytes remaining"
                    )
                return False
            try:
                _, writable, _ = select.select([], [self.master], [], min(0.05, remaining))
            except InterruptedError:
                continue
            except OSError:
                return False
            if not writable:
                if self.proc is not None and self.proc.poll() is not None:
                    return False
                continue
            try:
                written = os.write(self.master, view)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                return False
            if written <= 0:
                return False
            view = view[written:]
        return True

    def _drain_until_exit(self, timeout):
        if self.proc is None:
            return True
        deadline = time.monotonic() + timeout
        while self.proc.poll() is None and time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            if self.master is not None:
                try:
                    if select.select([self.master], [], [], min(0.05, remaining))[0]:
                        data = os.read(self.master, 65536)
                        if data:
                            self.output += data
                            continue
                        try:
                            self.proc.wait(timeout=max(0.0, deadline - time.monotonic()))
                        except subprocess.TimeoutExpired:
                            pass
                        break
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    time.sleep(min(0.02, remaining))
            else:
                time.sleep(min(0.02, remaining))
        return self.proc.poll() is not None

    def settle(self, timeout=2.0, interval=0.06):
        if self.master is None:
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = min(interval, max(0.0, deadline - time.monotonic()))
            if not select.select([self.master], [], [], remaining)[0]:
                return
            try:
                data = os.read(self.master, 65536)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                return
            if not data:
                return
            self.output += data

    def drain_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            eof = False
            if select.select([self.master], [], [], min(0.02, remaining))[0]:
                try:
                    data = os.read(self.master, 65536)
                except (BlockingIOError, InterruptedError):
                    data = None
                except OSError:
                    data = b""
                if data is not None:
                    if not data:
                        eof = True
                    else:
                        self.output += data
            if predicate():
                return
            if self.proc.poll() is not None:
                self.settle(timeout=0.2, interval=0.02)
                break
            if eof:
                try:
                    self.proc.wait(timeout=min(0.5, max(0.0, deadline - time.monotonic())))
                except subprocess.TimeoutExpired:
                    pass
                break
        if not predicate():
            raise AssertionError("PTY expected output not observed: " + self.output.decode("utf-8", errors="replace")[-1500:])

    def send(self, value, timeout=5.0):
        before = self.output.count(b"\x1b[H\x1b[2J")
        self._write_all(value, timeout=timeout, raise_on_timeout=True)
        self.drain_until(lambda: self.output.count(b"\x1b[H\x1b[2J") > before or self.proc.poll() is not None, timeout=timeout)
        self.settle()

    def frame(self):
        text = self.output.decode("utf-8", errors="replace").split("\x1b[H\x1b[2J")[-1]
        return ESC_RE.sub("", text).replace("\r", "")

    def rows(self):
        return [line for line in self.frame().splitlines() if re.match(r"^[> ] [★ ] \[(?:[主分子批]|main|branch|subagent|headless|M|B|S|H)\] ", line, re.I)]

    def _kill_child(self, sig):
        if self.proc is None or self.proc.poll() is not None:
            return
        try:
            os.killpg(self.proc.pid, sig)
        except OSError:
            pass
        try:
            if sig == signal.SIGTERM:
                self.proc.terminate()
            else:
                self.proc.kill()
        except OSError:
            pass

    def close(self, *, check=True, grace_timeout=None, term_timeout=None, kill_timeout=2.0):
        if self._closed:
            return
        self._closed = True
        grace = self.grace_timeout if grace_timeout is None else grace_timeout
        term_wait = self.term_timeout if term_timeout is None else term_timeout
        term_attrs = None
        term_error = None
        try:
            if self.proc is not None:
                if self.proc.poll() is None and self.master is not None:
                    self._write_all(b"\x03", timeout=0.5, raise_on_timeout=False)
                if self.proc.poll() is None:
                    self._drain_until_exit(grace)
                if self.proc.poll() is None:
                    self.forced_kill = True
                    self._kill_child(signal.SIGTERM)
                    self._drain_until_exit(term_wait)
                if self.proc.poll() is None:
                    self.forced_kill = True
                    self._kill_child(signal.SIGKILL)
                    try:
                        self.proc.wait(timeout=kill_timeout)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
                if self.proc.poll() is not None and not self.forced_kill:
                    self.settle(timeout=0.2, interval=0.02)
                    if self.proc.returncode == 0 and self.slave is not None:
                        try:
                            term_attrs = termios.tcgetattr(self.slave)
                        except termios.error as exc:
                            exc_errno = getattr(exc, "errno", None)
                            if exc_errno is None and exc.args and isinstance(exc.args[0], int):
                                exc_errno = exc.args[0]
                            # XNU revokes controlling tty on /bin/sh wrapper session-leader exit
                            # after run_picker already restored terminal and emitted restore escapes.
                            if not (
                                sys.platform == "darwin"
                                and exc_errno == errno.ENOTTY
                                and b"\x1b[?25h\x1b[?1049l" in self.output
                            ):
                                term_error = exc
        finally:
            if self.proc is not None and self.proc.poll() is None:
                self.forced_kill = True
                self._kill_child(signal.SIGKILL)
                try:
                    self.proc.wait(timeout=kill_timeout)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            for fd_name in ("slave", "master"):
                fd = getattr(self, fd_name, None)
                if fd is not None:
                    setattr(self, fd_name, None)
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        if check:
            if self.forced_kill:
                raise AssertionError("PTY child did not exit cleanly and required forced kill")
            if term_error is not None:
                raise AssertionError(f"failed to inspect terminal attributes: {term_error}") from term_error
            if term_attrs is not None:
                assert _normalize_termios(term_attrs) == _normalize_termios(self.old), "terminal attributes were not restored"


class RoutingAndInterceptionTests(Fixture):
    def test_resolve_native_agy_prefers_env_and_skips_non_executable(self):
        non_exec_dir = self.root / "non-exec"
        non_exec_dir.mkdir()
        bad_agy = non_exec_dir / "agy"
        bad_agy.write_text("#!/bin/sh\necho bad\n", encoding="utf-8")
        bad_agy.chmod(0o644)

        exec_dir, fake_agy, _ = self.make_fake_agy()
        with mock.patch.dict(os.environ, {"BETTER_AGY_BIN": str(fake_agy), "PATH": str(non_exec_dir)}):
            self.assertEqual(self.sf.resolve_native_agy(), str(fake_agy))

        clean_env = dict(os.environ)
        clean_env.pop("BETTER_AGY_BIN", None)
        clean_env["PATH"] = f"{non_exec_dir}{os.pathsep}{exec_dir}"
        with mock.patch.dict(os.environ, clean_env, clear=True):
            self.assertEqual(self.sf.resolve_native_agy(), str(fake_agy))

        with mock.patch.dict(os.environ, {"PATH": str(non_exec_dir)}, clear=True):
            self.assertEqual(self.sf.resolve_native_agy(), "agy")

    def test_agyr_agyra_agyb_wrappers_invoke_fake_native_agy(self):
        self.seed()
        bin_dir, fake_agy, out_file = self.make_fake_agy()
        env = dict(self.env, PATH=str(bin_dir) + os.pathsep + self.env.get("PATH", ""))

        # Non-TTY wrappers refuse before invoking native agy
        for wrapper in ("agyr", "agyra", "agyb"):
            proc = subprocess.run([str(HERE / "bin" / wrapper)], env=env, cwd=self.project, capture_output=True, text=True, timeout=5)
            self.assertEqual(proc.returncode, 2, (wrapper, proc.stderr))
            self.assertIn("interactive terminal required", proc.stderr)
            self.assertFalse(out_file.exists())

        # 1. agyr -> current project main sessions
        p_main = self._track_pty(PTYProcess([str(HERE / "bin/agyr"), "--model", "FAKE-model"], self.project, env))
        self.assertEqual(len(p_main.rows()), 2)
        p_main.send(b"\r")
        p_main.close()
        self._cleanups.pop()
        self.assertEqual(json.loads(out_file.read_text())["argv"], ["--conversation", "main-1111", "--model", "FAKE-model"])
        out_file.unlink()

        # 2. agyb -> current project branch sessions
        p_branch = self._track_pty(PTYProcess([str(HERE / "bin/agyb")], self.project, env))
        self.assertEqual(len(p_branch.rows()), 1)
        self.assertIn("branch-1", p_branch.rows()[0])
        p_branch.send(b"\r")
        p_branch.close()
        self._cleanups.pop()
        self.assertEqual(json.loads(out_file.read_text())["argv"], ["--conversation", "branch-111"])
        out_file.unlink()

        # 3. agyra -> all projects & all types
        p_all = self._track_pty(PTYProcess([str(HERE / "bin/agyra")], self.project, env))
        self.assertEqual(len(p_all.rows()), 7)
        p_all.send(b"\r")
        p_all.close()
        self._cleanups.pop()
        self.assertEqual(json.loads(out_file.read_text())["argv"], ["--conversation", "main-1111"])

    def test_intercept_exec_routes_interactive_resume_and_bypasses_explicit_args(self):
        self.seed()
        bin_dir, fake_agy, out_file = self.make_fake_agy()
        env = dict(self.env, BETTER_AGY_BIN=str(fake_agy), PATH=str(bin_dir) + os.pathsep + self.env.get("PATH", ""))

        # Verify intercept-exec subcommand directly
        passthrough_cases = [
            (["-r", "main-1111"], ["-r", "main-1111"]),
            (["--resume", "main-1111"], ["--resume", "main-1111"]),
            (["--resume=main-1111"], ["--resume=main-1111"]),
            (["-p", "hello"], ["-p", "hello"]),
            (["--conversation", "main-1111"], ["--conversation", "main-1111"]),
            (["--native", "resume"], ["resume"]),
            (["resume", "--help"], ["resume", "--help"]),
            (["--model", "resume"], ["--model", "resume"]),
            (["resume", "550e8400-e29b-41d4-a716-446655440000"], ["resume", "550e8400-e29b-41d4-a716-446655440000"]),
            (["resume", "main-1111"], ["resume", "main-1111"]),
            (["resume", "--project", "all", "550e8400-e29b-41d4-a716-446655440000"], ["resume", "--project", "all", "550e8400-e29b-41d4-a716-446655440000"]),
        ]
        for given, expected in passthrough_cases:
            if out_file.exists():
                out_file.unlink()
            res = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "intercept-exec", "--", *given],
                cwd=self.project,
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(res.returncode, 0, (given, res.stderr))
            self.assertEqual(json.loads(out_file.read_text())["argv"], expected, given)

        # Interactive resume without ID in non-TTY rejects instead of calling native agy directly
        if out_file.exists():
            out_file.unlink()
        for resume_args in (["resume"], ["-r"], ["--resume"]):
            res = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "intercept-exec", "--", *resume_args],
                cwd=self.project,
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(res.returncode, 2, (resume_args, res.stderr))
            self.assertIn("interactive terminal required", res.stderr)
            self.assertFalse(out_file.exists())

        # Interactive resume in PTY picks session and execs native agy
        proc = self._track_pty(
            PTYProcess(
                [sys.executable, "-B", str(SCRIPT), "intercept-exec", "--", "resume", "--model", "FAKE-model"],
                self.project,
                env,
            )
        )
        proc.send(b"\r")
        proc.close()
        self._cleanups.pop()
        self.assertEqual(json.loads(out_file.read_text())["argv"], ["--conversation", "main-1111", "--model", "FAKE-model"])

    def test_explicit_resume_positional_id_bypasses_picker(self):
        explicit_uuid = "550e8400-e29b-41d4-a716-446655440000"
        for argv in (
            ["resume", explicit_uuid],
            ["resume", "--type", "branch", explicit_uuid],
            ["resume", "--project", "all", explicit_uuid],
        ):
            chk = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "should-intercept", "--", *argv],
                cwd=self.project,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(chk.returncode, 0, (argv, chk.stderr))
            self.assertFalse(json.loads(chk.stdout)["intercept"], (argv, chk.stdout))

        interactive_chk = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "should-intercept", "--", "resume", "--type", "main"],
            cwd=self.project,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(interactive_chk.returncode, 0, interactive_chk.stderr)
        self.assertTrue(json.loads(interactive_chk.stdout)["intercept"])

    def test_remote_agent_and_nonlocal_project_passthrough(self):
        self.seed()
        bin_dir, fake_agy, out_file = self.make_fake_agy()
        env = dict(self.env, BETTER_AGY_BIN=str(fake_agy), PATH=str(bin_dir) + os.pathsep + self.env.get("PATH", ""))

        cases = [
            (["resume", "--remote-agent", "--project", "remote-proj"], {}, ["--remote-agent", "--project", "remote-proj"]),
            (["--remote-agent", "-r", "--project=remote-id"], {}, ["--remote-agent", "--project=remote-id"]),
            (["resume", "--project", "remote-proj", "--remote-agent"], {}, ["--project", "remote-proj", "--remote-agent"]),
            (["resume", "--remote-agent", "--project", str(self.project)], {}, ["--remote-agent", "--project", str(self.project)]),
            (["resume", "--project", "missing-remote-proj"], {}, ["--project", "missing-remote-proj"]),
            (["resume", "--project", str(self.project)], {"project": str(self.project)}, []),
            (["resume", "--project", "all"], {"project": "all"}, []),
            (["resume", "--project", "current"], {"project": "current"}, []),
        ]
        for argv, expected_picker, expected_remaining in cases:
            with self.subTest(argv=argv):
                should_pick, picker, remaining = self.sf.resolve_resume_picker_args(argv, cwd=self.project)
                self.assertTrue(should_pick)
                self.assertEqual(picker, expected_picker)
                self.assertEqual(remaining, expected_remaining)

        proc = self._track_pty(
            PTYProcess(
                [sys.executable, "-B", str(SCRIPT), "intercept-exec", "--", "resume", "--remote-agent", "--project", "remote-proj"],
                self.project,
                env,
            )
        )
        proc.send(b"\r")
        proc.close()
        self._cleanups.pop()
        self.assertEqual(
            json.loads(out_file.read_text())["argv"],
            ["--conversation", "main-1111", "--remote-agent", "--project", "remote-proj"],
        )

    def test_resolve_resume_picker_args_resolves_relative_local_project_against_cwd(self):
        sub_dir = self.project / "sub"
        sub_dir.mkdir()
        link_dir = self.root / "cwd-link"
        link_dir.symlink_to(sub_dir)
        (self.project / "sibling").mkdir()

        prev_cwd = os.getcwd()
        os.chdir(self.other)
        self.addCleanup(os.chdir, prev_cwd)

        cases = [
            (["resume", "--project", "./sub"], self.project, {"project": str(sub_dir)}, []),
            (["--resume", "--project=."], self.project, {"project": str(self.project)}, []),
            (["resume", "--project", "../sibling"], link_dir, {"project": str((self.project / "sibling").resolve())}, []),
            (["resume", "--remote-agent", "--project", "./sub"], self.project, {}, ["--remote-agent", "--project", "./sub"]),
            (["resume", "--project", "missing-rel-dir"], self.project, {}, ["--project", "missing-rel-dir"]),
        ]
        for argv, cwd_val, expected_picker, expected_remaining in cases:
            with self.subTest(argv=argv, cwd=cwd_val):
                should_pick, picker, remaining = self.sf.resolve_resume_picker_args(argv, cwd=cwd_val)
                self.assertTrue(should_pick)
                self.assertEqual(picker, expected_picker)
                self.assertEqual(remaining, expected_remaining)

        chk = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "should-intercept", "--cwd", str(self.project), "--", "resume", "--project", "./sub"],
            cwd=self.other,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)
        self.assertEqual(json.loads(chk.stdout)["picker"], {"project": str(sub_dir)})


class PickerPTYTests(Fixture):
    def picker(self, *args, wrapper=False, width=200, height=24, env=None):
        command = (
            [str(HERE / "bin/agy-sessions")]
            if wrapper
            else [sys.executable, "-B", str(SCRIPT), "pick", "--gemini-home", str(self.home), "--state-root", str(self.state), "--cwd", str(self.project), *args]
        )
        return self._track_pty(PTYProcess(command, self.project, env or self.env, width, height))

    def test_english_and_chinese_picker_labels_switch_by_locale(self):
        self.seed()
        en_env = dict(self.env, BETTER_AGY_LANG="en_US.UTF-8", LANG="en_US.UTF-8")
        en_proc = self.picker(env=en_env)
        en_frame = en_proc.frame()
        for expected in ("main", "branch", "subagent", "headless", "Up/Down Select  Tab Type  Ctrl+P Scope  F2 Tag  Enter Resume  Esc Cancel"):
            self.assertIn(expected, en_frame)
        en_proc.send("__no_such_session__".encode())
        self.assertIn("No matching sessions", en_proc.frame())
        en_proc.send(b"\x1b")
        en_proc.send(b"\x1b")
        en_proc.close()
        self._cleanups.pop()

        zh_proc = self.picker(env=self.env)
        zh_frame = zh_proc.frame()
        for expected in ("主会话", "分会话", "子代理", "批处理", "↑↓ 选择  Tab 类型  Ctrl+P 项目  F2 标记  Enter 恢复  Esc 取消"):
            self.assertIn(expected, zh_frame)
        zh_proc.send("__no_such_session__".encode())
        self.assertIn("暂无匹配会话", zh_proc.frame())
        zh_proc.send(b"\x1b")
        zh_proc.send(b"\x1b")

    def test_subagent_tab_displays_parent_title_and_filters_by_parent_or_agent(self):
        self.add("child-1111", parent_conversation_id="main-1111", agent_name="self")
        self.add("main-1111", title="AI Workflow Optimization")
        self.add("other-child", parent_conversation_id="other-parent", agent_name="reviewer")
        self.add("other-parent", preview="Another Parent\nSecond Line")
        process = self.picker()
        process.send(b"\t\t")
        self.assertIn("● 子代理 (2)", process.frame())
        self.assertEqual(len(process.rows()), 2)
        self.assertTrue(any("self ← AI Workflow Optimization (main-111)" in row for row in process.rows()))
        self.assertTrue(any("reviewer ← Another Parent (other-pa)" in row for row in process.rows()))
        for query in ("AI Workflow Optimization", "SELF"):
            process.send(query.encode())
            self.assertEqual(len(process.rows()), 1)
            self.assertIn("self ← AI Workflow Optimization (main-111)", process.rows()[0])
            process.send(b"\x15")
        process.send(b"\x03")

    def test_default_rows_tabs_scope_tag_utf8_enter_and_exec(self):
        self.seed()
        _, fake_agy, out_file = self.make_fake_agy()
        env = dict(self.env, BETTER_AGY_BIN=str(fake_agy))
        before_db = file_hash(self.db)
        process = self.picker("--exec", "--", "--model", "FAKE-model", "--effort=high", env=env)
        rows = process.rows()
        self.assertEqual(len(rows), 2, rows)
        self.assertTrue(all("[主]" in row for row in rows))
        self.assertNotIn("外部", "\n".join(rows))
        process.send(b"\t")
        self.assertEqual(len(process.rows()), 1)
        self.assertIn("当前分会话", process.rows()[0])
        process.send(b"\x10")
        self.assertEqual(len(process.rows()), 2)
        self.assertIn("[other]", "\n".join(process.rows()))
        process.send(b"\x1bOQ")
        override = json.loads((self.state / "session-type-overrides.json").read_text())
        self.assertEqual(len(override), 1)
        cid = next(iter(override))
        self.assertEqual(override[cid], "main")
        self.assertIn("已标记", process.frame())
        self.assertIn("分会话 (1)", process.frame())
        process.send(b"\x1b[Z")
        self.assertTrue(all("[主]" in row for row in process.rows()))
        encoded = "中文错".encode("utf-8")
        os.write(process.master, encoded[:1])
        os.write(process.master, encoded[1:])
        process.drain_until(lambda: "搜索: 中文错" in process.frame())
        process.send(b"\x7f")
        self.assertIn("搜索: 中文█", process.frame())
        self.assertEqual(len(process.rows()), 1)
        self.assertIn("当前中文主会话", process.rows()[0])
        process.send(b"\r")
        process.close()
        self._cleanups.pop()
        self.assertEqual(process.proc.returncode, 0)
        result = json.loads(out_file.read_text())
        self.assertEqual(result["argv"], ["--conversation", "main-1111", "--model", "FAKE-model", "--effort=high"])
        self.assertEqual(file_hash(self.db), before_db)
        self.assertIn(b"\x1b[?25h\x1b[?1049l", process.output)

    def test_sigterm_restores_terminal_without_launch(self):
        self.seed()
        _, fake_agy, out_file = self.make_fake_agy()
        env = dict(self.env, BETTER_AGY_BIN=str(fake_agy))
        process = self.picker("--exec", env=env)
        self.assertNotEqual(_normalize_termios(termios.tcgetattr(process.slave)), _normalize_termios(process.old))
        os.kill(process.proc.pid, signal.SIGTERM)
        process.proc.wait(timeout=6)
        self.assertEqual(process.proc.returncode, 128 + signal.SIGTERM)
        self.assertEqual(_normalize_termios(termios.tcgetattr(process.slave)), _normalize_termios(process.old))
        process.close()
        self._cleanups.pop()
        self.assertIn(b"\x1b[?25h\x1b[?1049l", process.output)
        self.assertFalse(out_file.exists())

    def test_original_sigterm_handler_restored_after_selection_and_cancel(self):
        self.seed()
        harness = (
            "import json,signal,sys\n"
            f"sys.path.insert(0,{str(HERE)!r})\n"
            "import agy_session_filter as sf\n"
            "def original_handler(signum, frame):\n    pass\n"
            "signal.signal(signal.SIGTERM,original_handler)\n"
            f"cid=sf.run_picker(cwd={str(self.project)!r},gemini_home={str(self.home)!r},state_root={str(self.state)!r})\n"
            "print('HANDLER_RESULT '+json.dumps({'same':signal.getsignal(signal.SIGTERM) is original_handler,'cid':cid}),flush=True)\n"
        )
        for key, expected in ((b"\r", "main-1111"), (b"\x1b", None)):
            process = self._track_pty(PTYProcess([sys.executable, "-B", "-c", harness], self.project, self.env))
            process.send(key)
            process.close()
            self._cleanups.pop()
            self.assertEqual(process.proc.returncode, 0)
            text = ESC_RE.sub("", process.output.decode("utf-8", errors="replace"))
            result = json.loads(text.split("HANDLER_RESULT ", 1)[1].strip())
            self.assertEqual(result, {"same": True, "cid": expected})

    def test_key_variants_paging_scope_tag_and_resize(self):
        self.seed()
        for i in range(18):
            self.add(
                f"long-{i:02}",
                title=f"长标题{i:02} " + "宽字符" * 80 + "\x1b[2J\nnot-a-row",
                last_modified_time=f"2026-11-26T09:02:{i:02}Z",
            )
        process = self.picker(width=80, height=15)
        self.assertEqual(len(process.rows()), 7)
        self.assertIn("2步", process.rows()[0])
        self.assertIn("ago", process.rows()[0])
        self.assertIn("long-17", process.rows()[0])
        self.assertTrue(all(self.sf.display_width(line) <= 79 for line in process.rows()))
        process.send(b"\x1bOB")
        self.assertTrue(process.rows()[1].startswith(">"))
        process.send(b"\x1bOA")
        self.assertTrue(process.rows()[0].startswith(">"))
        process.send(b"\x1b[B")
        self.assertTrue(process.rows()[1].startswith(">"))
        process.send(b"\x1b[A")
        self.assertTrue(process.rows()[0].startswith(">"))
        process.send(b"\x1b[6~")
        self.assertIn("长标题10", process.rows()[0])
        process.send(b"\x1b[5~")
        self.assertIn("长标题17", process.rows()[0])
        process.send(b"\x1b[C")
        self.assertIn("长标题10", process.rows()[0])
        process.send(b"\x1b[D")
        self.assertIn("长标题17", process.rows()[0])
        process.send(b"\x1bOR")
        self.assertIn("全部项目", process.frame())
        process.send(b"\x1b[13~")
        self.assertIn("[项目: project]", process.frame())
        process.send(b"\x02")
        self.assertIn("已标记", process.frame())
        process.send(b"\t")
        self.assertTrue(all("[分]" in row for row in process.rows()))
        process.send(b"\x1b[12~")
        self.assertIn("主会话", process.frame())
        fcntl.ioctl(process.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 5, 18, 0, 0))
        process.send(b"\x15")
        for line in process.frame().splitlines():
            self.assertLessEqual(
                sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in line),
                17,
            )
        process.send(b"\x04")

    def test_all_type_tabs_stars_and_query_edit_keys(self):
        self.seed()
        (self.native / "annotations/main-1111.pbtxt").write_text("pinned: true\n")
        process = self.picker()
        self.assertIn("★ [主]", process.rows()[0])
        for label, count in (("分", 1), ("子", 1), ("批", 1)):
            process.send(b"\t")
            self.assertEqual(len(process.rows()), count)
            self.assertTrue(all(f"[{label}]" in row for row in process.rows()))
        process.send(b"\t")
        self.assertEqual(len(process.rows()), 5)
        process.send("中文x".encode())
        process.drain_until(lambda: "搜索: 中文x" in process.frame())
        process.send(b"\x08")
        self.assertIn("搜索: 中文█", process.frame())
        self.assertEqual(len(process.rows()), 1)
        process.send(b"\x15")
        self.assertEqual(len(process.rows()), 5)
        process.send(b"\x03")

    def test_explicit_default_pick_flags_and_wrapper_tty_exec(self):
        self.seed()
        process = self._track_pty(
            PTYProcess(
                [sys.executable, "-B", str(SCRIPT), "--type", "branch", "--gemini-home", str(self.home), "--state-root", str(self.state), "--cwd", str(self.project)],
                self.project,
                self.env,
            )
        )
        self.assertEqual(len(process.rows()), 1)
        self.assertIn("[分]", process.rows()[0])
        process.send(b"\r")
        process.close()
        self._cleanups.pop()
        self.assertIn(b"branch-111", process.output)

        bin_dir, _, out_file = self.make_fake_agy()
        env = dict(self.env, PATH=str(bin_dir) + os.pathsep + self.env.get("PATH", ""))
        process = self.picker(wrapper=True, env=env)
        self.assertEqual(len(process.rows()), 2)
        process.send(b"\r")
        process.close()
        self._cleanups.pop()
        self.assertEqual(json.loads(out_file.read_text())["argv"], ["--conversation", "main-1111"])

    def test_narrow_terminal_renders_cleanly_and_pty_cleanup_is_idempotent(self):
        self.seed()
        for width, height in ((10, 6), (4, 4)):
            with self.subTest(width=width, height=height):
                process = self.picker(width=width, height=height)
                for line in process.frame().splitlines():
                    self.assertLessEqual(self.sf.display_width(line), max(1, width - 1))
                process.send(b"\x1b")
                process.close()
                process.close()  # idempotent double close must not raise EBADF
                self._cleanups.pop()

        with self.assertRaises(AssertionError):
            PTYProcess([sys.executable, "-B", "-c", "import sys; sys.exit(1)"], self.project, self.env)

        process = self.picker()
        with mock.patch("select.select", return_value=([process.master], [], [])), mock.patch("os.read", return_value=b"x"):
            start = time.monotonic()
            process.settle(timeout=0.05, interval=0.01)
            self.assertLess(time.monotonic() - start, 1.0)
        process.send(b"\x1b")
        process.close()
        self._cleanups.pop()

        master, slave = pty.openpty()
        output = b""
        proc = None
        try:
            proc = subprocess.Popen(
                [str(HERE / "bin/agy-sessions"), "--limit", "1"],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=self.project,
                env=self.env,
                start_new_session=True,
            )
            os.close(slave)
            slave = None
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if select.select([master], [], [], 0.05)[0]:
                    try:
                        chunk = os.read(master, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    output += chunk
                elif proc.poll() is not None:
                    break
            self.assertEqual(proc.wait(timeout=5), 0, output.decode("utf-8", errors="replace"))
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            if slave is not None:
                os.close(slave)
            os.close(master)
        self.assertEqual(len(output.splitlines()), 2, output.decode("utf-8", errors="replace"))

    def test_run_picker_sigterm_right_after_setraw_and_tcsanow_preserves_unread_input(self):
        self.seed()
        master, slave = pty.openpty()
        output = b""
        proc = None
        try:
            old = termios.tcgetattr(slave)
            # Harness triggers SIGTERM immediately after tty.setraw returns, before alt-screen/loop.
            sigterm_harness = (
                "import os,signal,sys,termios,tty\n"
                f"sys.path.insert(0,{str(HERE)!r})\n"
                "import agy_session_filter as sf\n"
                "orig_setraw=tty.setraw\n"
                "seen=[]\n"
                "def wrapped_setraw(fd, when=termios.TCSAFLUSH):\n"
                "    seen.append(when)\n"
                "    orig_setraw(fd, when=when)\n"
                "    os.kill(os.getpid(), signal.SIGTERM)\n"
                "tty.setraw=wrapped_setraw\n"
                "try:\n"
                f"    sf.run_picker(cwd={str(self.project)!r},gemini_home={str(self.home)!r},state_root={str(self.state)!r})\n"
                "finally:\n"
                "    sys.stderr.write('SETRAW_WHEN=' + repr(seen) + '\\n')\n"
                "    sys.stderr.flush()\n"
            )
            proc = subprocess.Popen(
                [sys.executable, "-B", "-c", sigterm_harness],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=self.project,
                env=self.env,
                start_new_session=True,
            )
            deadline = time.monotonic() + 5.0
            while proc.poll() is None and time.monotonic() < deadline:
                if select.select([master], [], [], 0.05)[0]:
                    try:
                        chunk = os.read(master, 65536)
                        if chunk:
                            output += chunk
                    except OSError:
                        pass
            self.assertEqual(proc.wait(timeout=2), 128 + signal.SIGTERM)
            while select.select([master], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master, 65536)
                    if not chunk:
                        break
                    output += chunk
                except OSError:
                    break
            self.assertEqual(_normalize_termios(termios.tcgetattr(slave)), _normalize_termios(old))
            self.assertIn(f"SETRAW_WHEN=[{termios.TCSANOW}]", output.decode("utf-8", errors="replace"))
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)
            os.close(slave)
            os.close(master)

        # Pre-typed Enter written before tty.setraw must not be flushed/discarded by TCSAFLUSH.
        pretyped_harness = (
            "import os,sys,termios,tty\n"
            f"sys.path.insert(0,{str(HERE)!r})\n"
            "import agy_session_filter as sf\n"
            "orig_setraw=tty.setraw\n"
            "def wrapped_setraw(fd, when=termios.TCSAFLUSH):\n"
            "    os.write(int(os.environ['PRETYPE_MASTER']), b'\\r')\n"
            "    return orig_setraw(fd, when=when)\n"
            "tty.setraw=wrapped_setraw\n"
            f"cid=sf.run_picker(cwd={str(self.project)!r},gemini_home={str(self.home)!r},state_root={str(self.state)!r})\n"
            "print('PICKED=' + str(cid), flush=True)\n"
        )
        m2, s2 = pty.openpty()
        p2 = None
        try:
            env2 = dict(self.env, PRETYPE_MASTER=str(m2))
            p2 = subprocess.Popen(
                [sys.executable, "-B", "-c", pretyped_harness],
                stdin=s2,
                stdout=s2,
                stderr=s2,
                cwd=self.project,
                env=env2,
                pass_fds=(m2,),
                start_new_session=True,
            )
            out2 = b""
            dl2 = time.monotonic() + 5.0
            while p2.poll() is None and time.monotonic() < dl2:
                if select.select([m2], [], [], 0.05)[0]:
                    try:
                        chunk = os.read(m2, 65536)
                        if chunk:
                            out2 += chunk
                    except OSError:
                        pass
            self.assertEqual(p2.wait(timeout=2), 0)
            while select.select([m2], [], [], 0.05)[0]:
                try:
                    chunk = os.read(m2, 65536)
                    if not chunk:
                        break
                    out2 += chunk
                except OSError:
                    break
            self.assertIn("PICKED=main-1111", ESC_RE.sub("", out2.decode("utf-8", errors="replace")))
        finally:
            if p2 is not None and p2.poll() is None:
                try:
                    os.killpg(p2.pid, signal.SIGTERM)
                except OSError:
                    p2.terminate()
                try:
                    p2.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(p2.pid, signal.SIGKILL)
                    except OSError:
                        p2.kill()
                    try:
                        p2.wait(timeout=2)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
            os.close(s2)
            os.close(m2)

    def test_run_picker_sigterm_on_full_blocked_pty_exits_promptly(self):
        for i in range(40):
            self.add(f"main-{i:02}", title=f"Blocked PTY Session {i:02} " + "X" * 160)
            self.add(f"branch-{i:02}", title=f"Blocked PTY Branch {i:02} [branch] " + "Y" * 160)

        master, slave = pty.openpty()
        proc = None
        try:
            old = termios.tcgetattr(slave)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 200, 0, 0))
            os.set_blocking(master, False)
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPT),
                    "pick",
                    "--gemini-home",
                    str(self.home),
                    "--state-root",
                    str(self.state),
                    "--cwd",
                    str(self.project),
                ],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=self.project,
                env=self.env,
                start_new_session=True,
            )
            output = b""
            deadline = time.monotonic() + 5.0
            while b"\x1b[H\x1b[2J" not in output and time.monotonic() < deadline:
                if select.select([master], [], [], 0.02)[0]:
                    try:
                        chunk = os.read(master, 65536)
                        if chunk:
                            output += chunk
                    except (BlockingIOError, OSError):
                        pass
                if proc.poll() is not None:
                    break
            self.assertIn(b"\x1b[H\x1b[2J", output)

            # Stop reading from master and drive redraws until slave PTY output queue is full.
            fill_deadline = time.monotonic() + 3.0
            while time.monotonic() < fill_deadline and select.select([], [slave], [], 0)[1]:
                if select.select([], [master], [], 0.02)[1]:
                    try:
                        os.write(master, b"\t")
                    except (BlockingIOError, OSError):
                        break
                time.sleep(0.02)
            self.assertEqual(select.select([], [slave], [], 0)[1], [])

            start = time.monotonic()
            os.kill(proc.pid, signal.SIGTERM)
            rc = proc.wait(timeout=1.0)
            elapsed = time.monotonic() - start
            self.assertEqual(rc, 128 + signal.SIGTERM)
            self.assertLess(elapsed, 1.0)
            self.assertEqual(_normalize_termios(termios.tcgetattr(slave)), _normalize_termios(old))
            self.assertTrue(os.get_blocking(slave))
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=2)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            os.close(slave)
            os.close(master)

    def test_pick_relative_project_resolves_against_cwd(self):
        work = self.root / "work"
        repo = work / "repo"
        (repo / ".git").mkdir(parents=True)
        decoy_repo = self.other / "repo"
        (decoy_repo / ".git").mkdir(parents=True)

        prev_cwd = os.getcwd()
        os.chdir(self.other)
        self.addCleanup(os.chdir, prev_cwd)

        self.add("work-repo-main", title="Work Repo Session", workspace_uris=json.dumps([repo.as_uri()]))
        self.add("decoy-repo-main", title="Decoy Repo Session", workspace_uris=json.dumps([decoy_repo.as_uri()]))
        self.add("remote-proj-main", title="Remote Project Session", project_id="remote-proj", workspace_uris="[]")

        proc = self._track_pty(
            PTYProcess(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPT),
                    "pick",
                    "--gemini-home",
                    str(self.home),
                    "--state-root",
                    str(self.state),
                    "--cwd",
                    str(work),
                    "--project",
                    "repo",
                ],
                self.other,
                self.env,
            )
        )
        rows = proc.rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertIn("Work Repo Session", rows[0])
        self.assertNotIn("Decoy Repo Session", proc.frame())
        proc.send(b"\r")
        proc.close()
        self._cleanups.pop()
        self.assertEqual(proc.proc.returncode, 0)
        self.assertIn("work-repo-main", proc.frame())

        remote_proc = self._track_pty(
            PTYProcess(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPT),
                    "pick",
                    "--gemini-home",
                    str(self.home),
                    "--state-root",
                    str(self.state),
                    "--cwd",
                    str(work),
                    "--project",
                    "remote-proj",
                ],
                self.other,
                self.env,
            )
        )
        remote_rows = remote_proc.rows()
        self.assertEqual(len(remote_rows), 1, remote_rows)
        self.assertIn("Remote Project Session", remote_rows[0])
        remote_proc.send(b"\r")
        remote_proc.close()
        self._cleanups.pop()
        self.assertEqual(remote_proc.proc.returncode, 0)
        self.assertIn("remote-proj-main", remote_proc.frame())

    def test_pty_process_fails_on_hung_child_and_bounded_send_without_masking_failures(self):
        hung_script = (
            "import signal,sys,time\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "sys.stdout.write('\\x1b[H\\x1b[2J')\n"
            "sys.stdout.flush()\n"
            "time.sleep(30)\n"
        )
        hung_proc = PTYProcess([sys.executable, "-B", "-c", hung_script], self.project, self.env, grace_timeout=0.15, term_timeout=0.15)
        with self.assertRaisesRegex(AssertionError, "PTY child did not exit cleanly and required forced kill"):
            hung_proc.close()
        self.assertTrue(hung_proc.forced_kill)
        self.assertIsNotNone(hung_proc.proc.poll())
        self.assertIsNone(hung_proc.master)
        self.assertIsNone(hung_proc.slave)
        hung_proc.close()  # idempotent even after forced kill

        # Bounded non-blocking write times out instead of hanging when slave never reads stdin.
        blocked_script = (
            "import signal,sys,time,tty\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            "tty.setraw(0)\n"
            "sys.stdout.write('\\x1b[H\\x1b[2J')\n"
            "sys.stdout.flush()\n"
            "time.sleep(30)\n"
        )
        blocked_proc = PTYProcess([sys.executable, "-B", "-c", blocked_script], self.project, self.env, grace_timeout=0.1, term_timeout=0.1)
        try:
            start = time.monotonic()
            with self.assertRaisesRegex(AssertionError, "PTY write timed out"):
                blocked_proc.send(b"x" * 65536, timeout=0.2)
            self.assertLess(time.monotonic() - start, 2.0)
        finally:
            blocked_proc.close(check=False)

        # Verify tracked cleanup fails on hung child if test body passed,
        # and does not mask/duplicate failures if test body already failed.
        outer = self

        class InnerHungTests(Fixture):
            sf = outer.sf

            def test_hung_cleanup_fails(self):
                self._track_pty(
                    PTYProcess(
                        [sys.executable, "-B", "-c", hung_script],
                        outer.project,
                        outer.env,
                        grace_timeout=0.15,
                        term_timeout=0.15,
                    )
                )

            def test_earlier_failure_not_masked(self):
                self._track_pty(
                    PTYProcess(
                        [sys.executable, "-B", "-c", hung_script],
                        outer.project,
                        outer.env,
                        grace_timeout=0.15,
                        term_timeout=0.15,
                    )
                )
                self.fail("earlier test failure")

        res_hung = unittest.TestResult()
        InnerHungTests("test_hung_cleanup_fails").run(res_hung)
        self.assertEqual(len(res_hung.failures), 1)
        self.assertEqual(len(res_hung.errors), 0)
        self.assertIn("PTY child did not exit cleanly and required forced kill", res_hung.failures[0][1])

        res_masked = unittest.TestResult()
        InnerHungTests("test_earlier_failure_not_masked").run(res_masked)
        self.assertEqual(len(res_masked.failures), 1)
        self.assertEqual(len(res_masked.errors), 0)
        self.assertIn("earlier test failure", res_masked.failures[0][1])
        self.assertNotIn("required forced kill", res_masked.failures[0][1])

        # Verify Python 3.10 _outcome.errors tuples containing (test, None) are not counted as failures.
        def make_py310_outcome(errors):
            return SimpleNamespace(
                result=SimpleNamespace(failures=[], errors=[]),
                errors=list(errors),
                expectedFailure=None,
                success=True,
                testPartExecutor=lambda *_a, **_kw: nullcontext(),
            )

        mock_case = InnerHungTests("test_hung_cleanup_fails")
        mock_case._outcome = make_py310_outcome([(mock_case, None), (mock_case, None)])
        self.assertEqual(mock_case._outcome_failure_count(), 0)
        mock_case._outcome.errors.append((mock_case, (AssertionError, AssertionError("boom"), None)))
        self.assertEqual(mock_case._outcome_failure_count(), 1)

        clean_spy = mock.Mock()
        mock_case._outcome = make_py310_outcome([(mock_case, None)])
        mock_case._cleanups = []
        mock_case._track_pty(clean_spy)
        mock_case._outcome.errors.append((mock_case, None))
        mock_case.doCleanups()
        clean_spy.close.assert_called_once_with(check=True)

        fail_spy = mock.Mock()
        mock_case._outcome = make_py310_outcome([(mock_case, None)])
        mock_case._cleanups = []
        mock_case._track_pty(fail_spy)
        mock_case._outcome.errors.append((mock_case, (AssertionError, AssertionError("boom"), None)))
        mock_case.doCleanups()
        fail_spy.close.assert_called_once_with(check=False)


if __name__ == "__main__":
    unittest.main()
