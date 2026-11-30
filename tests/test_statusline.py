# SPDX-License-Identifier: AGPL-3.0-or-later
"""Synthetic protobuf/SQLite metrics and real Node statusline integration."""
from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
METRICS = ROOT / "statusline/metrics.py"
CID = "11111111-2222-3333-4444-555555555555"
spec = importlib.util.spec_from_file_location("agy_metrics_test", METRICS)
metrics = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(metrics)
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def varint(value):
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def field(number, value):
    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    if isinstance(value, str):
        value = value.encode()
    return varint((number << 3) | 2) + varint(len(value)) + value


def timestamp(value):
    secs = int(value)
    return field(1, secs) + field(2, round((value - secs) * 1_000_000_000))


def step(inp=20, out=100, creation=0, read=80, request="r1",
         t1=100, t6=102, t7=104, t8=110):
    usage = field(2, inp) + field(3, out) + field(4, creation) + field(5, read)
    if request is not None:
        usage += field(7, request)
    result = field(9, usage)
    for number, value in ((1, t1), (6, t6), (7, t7), (8, t8)):
        if value is not None:
            result += field(number, timestamp(value))
    return result


class StatuslineFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="agy_metrics_")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conversations = self.root / "conversations"
        self.conversations.mkdir()
        self.db = self.conversations / (CID + ".db")
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            AGY_CONVERSATIONS_DIR=str(self.conversations),
            BETTER_AGY_LANG="en",
            PYTHONDONTWRITEBYTECODE="1",
        )
        for key in ("BETTER_AGY_GEMINI_HOME", "GEMINI_HOME", "LC_ALL"):
            self.env.pop(key, None)
        env_patch = mock.patch.dict(
            os.environ,
            {"HOME": str(self.home), "AGY_CONVERSATIONS_DIR": str(self.conversations)},
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        if hasattr(metrics, "CONVERSATIONS_DIR"):
            patch = mock.patch.object(metrics, "CONVERSATIONS_DIR", str(self.conversations))
            patch.start()
            self.addCleanup(patch.stop)

    def database(self, steps, db_path: Path | None = None):
        target = db_path or self.db
        target.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(target)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS steps(idx INTEGER PRIMARY KEY, step_type INTEGER, metadata BLOB)")
            db.execute("DELETE FROM steps")
            db.executemany("INSERT INTO steps VALUES(?,15,?)", enumerate(steps))

    def cli(self, payload=None, raw=None, env=None):
        result = subprocess.run(
            [sys.executable, "-S", str(METRICS)],
            input=json.dumps(payload) if raw is None else raw,
            capture_output=True,
            text=True,
            env=env or self.env,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout


class MetricsTests(StatuslineFixture):
    def test_single_step_streaming_time_wide_output_and_readonly_database(self):
        self.database([step()])
        before = hashlib.sha256(self.db.read_bytes()).digest()
        self.assertEqual(
            self.cli({"conversation_id": CID, "terminal_width": 150}),
            "⚡ 50/50 t/s · 🎯 Cache: 80%\n",
        )
        zh_env = dict(self.env, BETTER_AGY_LANG="zh-CN")
        self.assertEqual(
            self.cli({"conversation_id": CID, "terminal_width": 150}, env=zh_env),
            "⚡ 50/50 t/s · 🎯 缓存: 80%\n",
        )
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).digest(), before)

    def test_hash_in_directory_path_readonly_query_without_side_effect_file(self):
        hash_dir = self.root / "profile#2"
        hash_db = hash_dir / f"{CID}.db"
        self.database([step()], db_path=hash_db)
        before = hashlib.sha256(hash_db.read_bytes()).digest()
        env = dict(self.env, AGY_CONVERSATIONS_DIR=str(hash_dir))
        out = self.cli({"conversation_id": CID, "terminal_width": 150}, env=env)
        self.assertEqual(out, "⚡ 50/50 t/s · 🎯 Cache: 80%\n")
        self.assertFalse((self.root / "profile").exists())
        self.assertEqual(hashlib.sha256(hash_db.read_bytes()).digest(), before)

    def test_ten_step_rate_and_five_step_cache_are_weighted_and_bounded(self):
        self.database([
            step(inp=i * 10, creation=i, read=i * i * 10, out=i * i * 10,
                 t6=200, t7=200 + i, t8=230, request=f"r{i}")
            for i in range(1, 13)
        ])
        rate, cache = metrics.compute_metrics({"conversation_id": CID})
        expected_rate = round(sum(i * i * 10 for i in range(3, 13)) / sum(range(3, 13)))
        expected_cache = round(
            100 * sum(i * i * 10 for i in range(8, 13))
            / sum(i * 11 + i * i * 10 for i in range(8, 13))
        )
        self.assertEqual(rate, f"120/{expected_rate} t/s")
        self.assertEqual(cache, f"{expected_cache}%")
        self.assertNotEqual(expected_rate, round(sum(i * 10 for i in range(3, 13)) / 10))

    def test_stream_window_boundary_and_buffered_full_step_fallback(self):
        for duration, out, expected in ((0.25, 30, 120), (0.125, 30, 3), (0, 100, 10),
                                        (0.5, 500, 1000), (0.5, 501, 50)):
            with self.subTest(duration=duration, out=out):
                self.database([step(out=out, t6=102, t7=102 + duration)])
                self.assertEqual(
                    metrics.compute_metrics({"conversation_id": CID})[0],
                    f"{expected}/{expected} t/s",
                )

    def test_missing_timestamps_fallback_and_no_fabricated_rate(self):
        for overrides, expected in (
            ({"t6": None}, "10/10 t/s"),
            ({"t8": None, "t7": 102, "t6": 102}, "50/50 t/s"),
            ({"t1": None, "t6": None}, None),
            ({"t1": 110, "t6": 110, "t7": 109, "t8": 109}, None),
            ({"out": 0}, None),
        ):
            with self.subTest(overrides=overrides):
                self.database([step(**overrides)])
                self.assertEqual(metrics.compute_metrics({"conversation_id": CID})[0], expected)

    def test_duplicate_request_ids_are_counted_once_with_newest_winning(self):
        self.database([
            step(request="older", out=20, inp=80, read=20),
            step(request="same", out=100, inp=0, read=100),
            step(request="same", out=200, inp=100, read=0),
        ])
        self.assertEqual(metrics.compute_metrics({"conversation_id": CID}), ("100/55 t/s", "10%"))
        self.database([step(request=None, out=20), step(request=None, out=200)])
        self.assertEqual(metrics.compute_metrics({"conversation_id": CID})[0], "100/55 t/s")

    def test_cache_creation_tokens_are_in_denominator_and_zero_cache_is_visible(self):
        self.database([step(inp=20, creation=40, read=40)])
        self.assertEqual(metrics.compute_metrics({"conversation_id": CID})[1], "40%")
        self.database([step(inp=100, read=0)])
        self.assertEqual(metrics.compute_metrics({"conversation_id": CID})[1], "0%")

    def test_five_step_cache_uses_token_weights_instead_of_mean_percentages(self):
        pairs = [(1_000_000, 0), (90, 10), (100, 900), (50, 0), (0, 200), (50, 0)]
        self.database([step(inp=inp, read=read, request=f"cache-{i}") for i, (inp, read) in enumerate(pairs)])
        self.assertEqual(metrics.compute_metrics({"conversation_id": CID})[1], "79%")
        simple_mean = round(sum(read * 100 / (inp + read) for inp, read in pairs[-5:]) / 5)
        self.assertEqual(simple_mean, 40)

    def test_empty_database_uses_payload_current_usage_and_empty_usage_hides(self):
        self.database([])
        payload = {
            "conversation_id": CID,
            "context_window": {
                "current_usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 70,
                    "cache_creation_input_tokens": 20,
                }
            },
        }
        self.assertEqual(self.cli(payload), "🎯 Cache: 70%\n")
        for usage in ({}, {"input_tokens": 0}, {"input_tokens": -1}, {"input_tokens": "invalid"}, None):
            payload["context_window"]["current_usage"] = usage
            self.assertEqual(self.cli(payload), "")
        self.assertEqual(self.cli({"conversation_id": CID}), "")

    def test_compact_width_boundary_and_payload_types(self):
        self.database([step()])
        zh_env = dict(self.env, BETTER_AGY_LANG="zh-CN")
        for width in (1, 80, 94, 94.9):
            self.assertEqual(
                self.cli({"session_id": CID, "terminal_width": width}),
                "50/50 t/s · Cache 80%\n",
            )
            self.assertEqual(
                self.cli({"session_id": CID, "terminal_width": width}, env=zh_env),
                "50/50 t/s · 缓存 80%\n",
            )
        for width in (95, 0, -1, None, "80"):
            self.assertEqual(
                self.cli({"session_id": CID, "terminal_width": width}),
                "⚡ 50/50 t/s · 🎯 Cache: 80%\n",
            )
        for raw in ("", "   ", "null", "[]", "42", "broken", "\ufeff{}"):
            self.assertEqual(self.cli(raw=raw), "")

    def test_session_id_transcript_path_and_traversal_rejection(self):
        self.database([step()])
        for payload in (
            {"session_id": CID},
            {"conversation_id": " " + CID + " "},
            {"transcript_path": f"/some/brain/{CID}/logs/transcript.jsonl"},
            {"transcript_path": f"C:\\brain\\{CID}\\logs\\transcript.jsonl"},
        ):
            self.assertEqual(metrics.compute_metrics(payload)[0], "50/50 t/s")
        for cid in ("../escape", "bad?query", "", 1):
            self.assertIsNone(metrics.extract_conversation_id({"conversation_id": cid}))

    def test_env_override_and_default_home_path(self):
        self.database([step()])
        self.assertIn("50/50 t/s", self.cli({"conversation_id": CID}))

        default = self.home / ".gemini/antigravity-cli/conversations"
        default.mkdir(parents=True)
        shutil.copy2(self.db, default / self.db.name)
        env = dict(self.env)
        del env["AGY_CONVERSATIONS_DIR"]
        self.assertIn("50/50 t/s", self.cli({"conversation_id": CID}, env=env))

        alt_home = self.root / "alt-gemini-home"
        alt_conv = alt_home / ".gemini/antigravity-cli/conversations"
        alt_conv.mkdir(parents=True)
        shutil.copy2(self.db, alt_conv / self.db.name)
        alt_env = dict(env, BETTER_AGY_GEMINI_HOME=str(alt_home), HOME=str(self.root / "empty-home"))
        self.assertIn("50/50 t/s", self.cli({"conversation_id": CID}, env=alt_env))

    def test_malformed_metadata_missing_and_corrupt_db_are_tolerated(self):
        for body in (b"\x00", b"\x4a\xff", b"\x4a\x02\x08", b"\xff" * 20, b""):
            self.database([body])
            self.assertEqual(self.cli({"conversation_id": CID}), "")
        self.db.unlink()
        self.assertEqual(self.cli({"conversation_id": CID}), "")
        self.assertFalse(self.db.exists())
        self.db.write_bytes(b"not sqlite")
        self.assertEqual(self.cli({"conversation_id": CID}), "")

    def test_non_model_steps_and_unusable_rows_do_not_displace_metrics(self):
        self.database([step()])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO steps VALUES(99,14,?)", (step(out=999, request="ignore"),))
            db.execute("INSERT INTO steps VALUES(100,15,NULL)")
            db.execute("INSERT INTO steps VALUES(101,15,'text')")
        self.assertEqual(metrics.compute_metrics({"conversation_id": CID}), ("50/50 t/s", "80%"))


class NodeIntegrationTests(StatuslineFixture):
    def setUp(self):
        super().setUp()
        self.node_bin = shutil.which("node")
        if not self.node_bin:
            self.skipTest("node binary not available")
        self.runtime = self.root / "powerline"
        shutil.copytree(ROOT / "statusline", self.runtime)
        config_path = self.runtime / "statusline.config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        for widget in config["widgets"]:
            if widget.get("id") == "exec":
                widget["cmd"] = f"{shlex.quote(sys.executable)} -S {shlex.quote(str(self.runtime / 'metrics.py'))}"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        self.dump = self.root / "dump.json"
        self.env.update(
            AGY_POWERLINE_HOME=str(self.runtime),
            AGY_POWERLINE_LOG="0",
            AGY_POWERLINE_COLOR="truecolor",
            AGY_POWERLINE_DUMP_PAYLOAD=str(self.dump),
        )
        self.env.pop("NO_COLOR", None)
        (self.root / "private-project").mkdir()
        self.payload = {
            "model": {"id": "fake-model", "display_name": "FAKE Model"},
            "conversation_id": CID,
            "session_id": "private-session",
            "transcript_path": f"{self.home}/.gemini/antigravity-cli/brain/{CID}/logs/transcript.jsonl",
            "email": "private@example.invalid",
            "token": "FAKE_PRIVATE_SECRET",
            "cwd": str(self.root / "private-project"),
            "workspace": {"project_dir": str(self.root / "private-project")},
            "conversation_title": "private-work-title",
            "terminal_width": 200,
            "context_window": {"used_percentage": 25},
            "quota": {
                "five_hour": {"remaining_fraction": 0.8},
                "weekly": {"remaining_fraction": 0.6},
            },
        }

    def node(self, payload=None, raw=None):
        result = subprocess.run(
            [self.node_bin, str(self.runtime / "statusline.js")],
            input=json.dumps(payload or self.payload) if raw is None else raw,
            capture_output=True,
            text=True,
            env=self.env,
            cwd=self.root,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_node_renders_real_exec_metrics_and_sanitized_private_dump(self):
        self.database([step()])
        result = self.node()
        self.assertEqual(result.stderr, "")
        self.assertIn("\x1b[", result.stdout)
        text = ANSI.sub("", result.stdout)
        self.assertIn("FAKE Model", text)
        self.assertIn("50/50 t/s", text)
        self.assertIn("Cache: 80%", text)
        data = json.loads(self.dump.read_text(encoding="utf-8"))
        self.assertEqual(data["model"]["display_name"], "FAKE Model")
        self.assertEqual(data["context_window"]["used_percentage"], 25)
        for private in (
            CID,
            "private-session",
            "private@example.invalid",
            "FAKE_PRIVATE_SECRET",
            "private-project",
            "private-work-title",
        ):
            self.assertNotIn(private, self.dump.read_text(encoding="utf-8"))
        self.assertEqual(self.dump.stat().st_mode & 0o777, 0o600)
        self.assertTrue((self.runtime / ".exec-cache.json").is_file())
        self.assertFalse((ROOT / "statusline/.exec-cache.json").exists())

    def test_node_bad_stdin_stays_alive_and_dump_does_not_copy_raw_input(self):
        result = self.node(raw='{"secret":"FAKE_MALFORMED_SECRET"')
        self.assertIn("invalid JSON", ANSI.sub("", result.stdout))
        self.assertTrue(json.loads(self.dump.read_text(encoding="utf-8"))["invalid_json"])
        self.assertNotIn("FAKE_MALFORMED_SECRET", self.dump.read_text(encoding="utf-8"))

    def test_node_empty_stdin_and_zero_usage(self):
        self.assertEqual(self.node(raw="").stdout, "")
        self.assertFalse(self.dump.exists())
        result = self.node()
        self.assertTrue(ANSI.sub("", result.stdout).strip())
        self.assertNotIn("t/s", ANSI.sub("", result.stdout))


if __name__ == "__main__":
    unittest.main()
