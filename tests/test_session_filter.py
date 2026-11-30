# SPDX-License-Identifier: AGPL-3.0-or-later
"""Isolated native-index, bilingual PTY, wrapper routing, and interception tests."""
import sys
sys.dont_write_bytecode = True
from contextlib import closing
import fcntl
import hashlib
import importlib.util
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
            "import os,subprocess,sys\n"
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


class PTYProcess:
    def __init__(self, command, cwd, env, width=200, height=24):
        self.master, slave = pty.openpty()
        self.old = termios.tcgetattr(slave)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))
        self.slave = slave
        self.proc = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, cwd=cwd, env=env, start_new_session=True)
        self.output = b""
        self.drain_until(lambda: b"\x1b[H\x1b[2J" in self.output)
        self.settle()

    def settle(self):
        while select.select([self.master], [], [], 0.06)[0]:
            try:
                data = os.read(self.master, 65536)
            except OSError:
                return
            if not data:
                return
            self.output += data

    def drain_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if select.select([self.master], [], [], 0.02)[0]:
                try:
                    self.output += os.read(self.master, 65536)
                except OSError:
                    break
            if predicate():
                return
            if self.proc.poll() is not None:
                break
        if not predicate():
            raise AssertionError("PTY expected output not observed: " + self.output.decode("utf-8", errors="replace")[-1500:])

    def send(self, value):
        before = self.output.count(b"\x1b[H\x1b[2J")
        os.write(self.master, value)
        self.drain_until(lambda: self.output.count(b"\x1b[H\x1b[2J") > before or self.proc.poll() is not None)
        self.settle()

    def frame(self):
        text = self.output.decode("utf-8", errors="replace").split("\x1b[H\x1b[2J")[-1]
        return ESC_RE.sub("", text).replace("\r", "")

    def rows(self):
        return [line for line in self.frame().splitlines() if re.match(r"^[> ] [★ ] \[(?:[主分子批]|main|branch|subagent|headless|M|B|S|H)\] ", line, re.I)]

    def close(self):
        if self.proc.poll() is None:
            os.write(self.master, b"\x03")
        try:
            self.proc.wait(timeout=6)
            while select.select([self.master], [], [], 0.02)[0]:
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    break
                if not data:
                    break
                self.output += data
            if self.proc.returncode == 0:
                assert termios.tcgetattr(self.slave) == self.old, "terminal attributes were not restored"
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            os.close(self.master)
            os.close(self.slave)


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
        p_main = PTYProcess([str(HERE / "bin/agyr"), "--model", "FAKE-model"], self.project, env)
        self.addCleanup(p_main.close)
        self.assertEqual(len(p_main.rows()), 2)
        p_main.send(b"\r")
        p_main.close()
        self._cleanups.pop()
        self.assertEqual(json.loads(out_file.read_text())["argv"], ["--conversation", "main-1111", "--model", "FAKE-model"])
        out_file.unlink()

        # 2. agyb -> current project branch sessions
        p_branch = PTYProcess([str(HERE / "bin/agyb")], self.project, env)
        self.addCleanup(p_branch.close)
        self.assertEqual(len(p_branch.rows()), 1)
        self.assertIn("branch-1", p_branch.rows()[0])
        p_branch.send(b"\r")
        p_branch.close()
        self._cleanups.pop()
        self.assertEqual(json.loads(out_file.read_text())["argv"], ["--conversation", "branch-111"])
        out_file.unlink()

        # 3. agyra -> all projects & all types
        p_all = PTYProcess([str(HERE / "bin/agyra")], self.project, env)
        self.addCleanup(p_all.close)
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
        proc = PTYProcess(
            [sys.executable, "-B", str(SCRIPT), "intercept-exec", "--", "resume", "--model", "FAKE-model"],
            self.project,
            env,
        )
        self.addCleanup(proc.close)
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


class PickerPTYTests(Fixture):
    def picker(self, *args, wrapper=False, width=200, height=24, env=None):
        command = (
            [str(HERE / "bin/agy-sessions")]
            if wrapper
            else [sys.executable, "-B", str(SCRIPT), "pick", "--gemini-home", str(self.home), "--state-root", str(self.state), "--cwd", str(self.project), *args]
        )
        process = PTYProcess(command, self.project, env or self.env, width, height)
        self.addCleanup(process.close)
        return process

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
        self.assertNotEqual(termios.tcgetattr(process.slave), process.old)
        os.kill(process.proc.pid, signal.SIGTERM)
        process.proc.wait(timeout=6)
        self.assertEqual(process.proc.returncode, 128 + signal.SIGTERM)
        self.assertEqual(termios.tcgetattr(process.slave), process.old)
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
            process = PTYProcess([sys.executable, "-B", "-c", harness], self.project, self.env)
            self.addCleanup(process.close)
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
        process = PTYProcess(
            [sys.executable, "-B", str(SCRIPT), "--type", "branch", "--gemini-home", str(self.home), "--state-root", str(self.state), "--cwd", str(self.project)],
            self.project,
            self.env,
        )
        self.addCleanup(process.close)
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


if __name__ == "__main__":
    unittest.main()
