# SPDX-License-Identifier: AGPL-3.0-or-later
"""Focused regression tests for skills/agy-task/scripts/agy_task.py."""
from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
import pty
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "skills/agy-task/scripts/agy_task.py"
SPEC = importlib.util.spec_from_file_location("agy_task_module", TOOL)
agy_task = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(agy_task)


def make_value(extra_checks: dict | None = None, **overrides):
    checks = {
        "accept": {"argv": [sys.executable, "check.py"], "inputs": ["product.txt", "check.py"]},
    }
    if extra_checks:
        checks.update(extra_checks)
    val = {
        "goal": "Verify existing project output",
        "owner": "owner-a",
        "verbatimUserMust": ["Preserve the scope"],
        "scope": ["product.txt"],
        "checks": checks,
    }
    val.update(overrides)
    return val


class TaskContinuityFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="agy_task_test_")
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True, timeout=15)
        (self.repo / "product.txt").write_text("before\n", encoding="utf-8")
        (self.repo / "check.py").write_text(
            "from pathlib import Path\n"
            "p = Path('product.txt').read_text(encoding='utf-8')\n"
            "print(p, end='')\n"
            "raise SystemExit(0 if p == 'approved\\n' else 1)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True, timeout=15)
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "-qm", "init"],
            check=True,
            timeout=15,
        )

    def run_cli(self, verb: str, payload: dict | None = None, timeout: float = 10.0) -> tuple[int, dict]:
        stdin_text = None if verb in ("status", "list", "help", "-h", "--help") and payload is None else json.dumps(payload or {})
        proc = subprocess.run(
            [sys.executable, "-B", str(TOOL), verb],
            cwd=self.repo,
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        self.assertEqual(proc.stderr, "", f"unexpected stderr: {proc.stderr}")
        return proc.returncode, json.loads(proc.stdout)

    def guard(self, task_id: str, rev: int, owner: str = "owner-a") -> dict:
        return {"expectedTaskId": task_id, "expectedRev": rev, "owner": owner}

    def run_check_and_write(self, ticket: dict, use_output_path: bool = True) -> int:
        out = subprocess.run(ticket["argv"], cwd=self.repo, text=True, capture_output=True, timeout=15)
        ev_path = self.repo / ticket["evidencePath"]
        ev_path.parent.mkdir(parents=True, exist_ok=True)
        res = {
            "schema": "agy-task-result/v1",
            "ticketId": ticket["ticketId"],
            "argv": ticket["argv"],
            "exitCode": out.returncode,
        }
        if use_output_path:
            log_rel = ticket.get("outputPath") or (ticket["evidencePath"].removesuffix(".json") + ".log")
            log_path = self.repo / log_rel
            log_path.write_text((out.stdout + out.stderr) or "ok\n", encoding="utf-8")
            res["outputPath"] = log_rel
        else:
            res["stdout"] = out.stdout
            res["stderr"] = out.stderr
        ev_path.write_text(json.dumps(res), encoding="utf-8")
        return out.returncode

    def start_and_pass(self, **overrides) -> tuple[str, int, dict]:
        _, task = self.run_cli("start", make_value(**overrides))
        self.assertTrue(task["ok"], task)
        (self.repo / "product.txt").write_text("approved\n", encoding="utf-8")
        _, tkt = self.run_cli("prepare", self.guard(task["taskId"], task["rev"]) | {"check": "accept"})
        self.assertTrue(tkt["ok"], tkt)
        self.assertEqual(self.run_check_and_write(tkt), 0)
        _, rec = self.run_cli("record", self.guard(task["taskId"], tkt["rev"]) | {"ticketId": tkt["ticketId"]})
        self.assertTrue(rec["ok"], rec)
        self.assertEqual(rec["resultStatus"], "passed")
        return task["taskId"], rec["rev"], tkt


class OwnershipAndLifecycleTests(TaskContinuityFixture):
    def test_released_owner_rejected_on_all_guarded_ops_and_handoff_reacquires(self):
        task_id, rev, _ = self.start_and_pass()
        _, pending = self.run_cli("prepare", self.guard(task_id, rev) | {"check": "accept"})
        self.assertTrue(pending["ok"], pending)
        _, rel = self.run_cli("state", self.guard(task_id, pending["rev"]) | {"op": "release"})
        self.assertTrue(rel["ok"], rel)
        self.assertTrue(rel["ownerReleased"])
        self.assertEqual(rel["invalidatedTickets"], 1)

        fresh_rev = rel["rev"]
        g = self.guard(task_id, fresh_rev)
        guarded_calls = [
            ("progress", g | {"phase": "late"}),
            ("correct", g | {"reason": "late fix", "scope": ["product.txt"]}),
            ("prepare", g | {"check": "accept"}),
            ("record", g | {"ticketId": pending["ticketId"]}),
            ("finish", g),
            ("state", g | {"op": "pause"}),
            ("state", g | {"op": "cancel"}),
            ("state", g | {"op": "resume"}),
            ("state", g | {"op": "reopen"}),
            ("state", g | {"op": "release"}),
        ]
        for verb, payload in guarded_calls:
            code, res = self.run_cli(verb, payload)
            self.assertEqual(code, 1, (verb, payload, res))
            self.assertEqual(res["code"], "owner_released", (verb, payload, res))

        # Reacquire via explicit handoff (same owner)
        _, reacq = self.run_cli(
            "state",
            {"expectedTaskId": task_id, "expectedRev": fresh_rev, "op": "handoff", "newOwner": "owner-a"},
        )
        self.assertTrue(reacq["ok"], reacq)
        self.assertFalse(reacq["ownerReleased"])
        self.assertEqual(reacq["ownerConversationId"], "owner-a")

        # Ticket invalidated by release cannot be recorded even after reacquire
        self.assertEqual(self.run_check_and_write(pending), 0)
        _, late_rec = self.run_cli("record", self.guard(task_id, reacq["rev"]) | {"ticketId": pending["ticketId"]})
        self.assertFalse(late_rec["ok"])
        self.assertEqual(late_rec["code"], "ticket_invalid")

        # Owner can now write again
        _, prog = self.run_cli("progress", self.guard(task_id, reacq["rev"]) | {"phase": "resumed"})
        self.assertTrue(prog["ok"], prog)

    def test_pause_cancel_handoff_invalidate_pending_tickets(self):
        _, task = self.run_cli("start", make_value())
        tid, rev = task["taskId"], task["rev"]

        # Pause invalidates pending ticket
        _, t_pause = self.run_cli("prepare", self.guard(tid, rev) | {"check": "accept"})
        _, paused = self.run_cli("state", self.guard(tid, t_pause["rev"]) | {"op": "pause"})
        self.assertTrue(paused["ok"] and paused["invalidatedTickets"] == 1, paused)
        _, resumed = self.run_cli("state", self.guard(tid, paused["rev"]) | {"op": "resume"})
        self.assertTrue(resumed["ok"], resumed)
        self.assertEqual(self.run_check_and_write(t_pause), 1)
        _, rec = self.run_cli("record", self.guard(tid, resumed["rev"]) | {"ticketId": t_pause["ticketId"]})
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["code"], "ticket_invalid")

        # Cancel invalidates pending ticket
        _, t_cancel = self.run_cli("prepare", self.guard(tid, resumed["rev"]) | {"check": "accept"})
        _, canceled = self.run_cli("state", self.guard(tid, t_cancel["rev"]) | {"op": "cancel"})
        self.assertTrue(canceled["ok"] and canceled["invalidatedTickets"] == 1, canceled)
        _, reopened = self.run_cli("state", self.guard(tid, canceled["rev"]) | {"op": "reopen"})
        self.assertTrue(reopened["ok"], reopened)
        self.assertEqual(self.run_check_and_write(t_cancel), 1)
        _, rec = self.run_cli("record", self.guard(tid, reopened["rev"]) | {"ticketId": t_cancel["ticketId"]})
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["code"], "ticket_invalid")

        # Handoff (even direct confirmedOldEnded=True to same owner) invalidates pending ticket
        _, t_handoff = self.run_cli("prepare", self.guard(tid, reopened["rev"]) | {"check": "accept"})
        _, handed = self.run_cli(
            "state",
            {"expectedTaskId": tid, "expectedRev": t_handoff["rev"], "op": "handoff",
             "newOwner": "owner-a", "confirmedOldEnded": True},
        )
        self.assertTrue(handed["ok"] and handed["invalidatedTickets"] == 1, handed)
        self.assertEqual(self.run_check_and_write(t_handoff), 1)
        _, rec = self.run_cli("record", self.guard(tid, handed["rev"]) | {"ticketId": t_handoff["ticketId"]})
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["code"], "ticket_invalid")

    def test_canceled_requires_explicit_reopen_and_invalidates_old_proof(self):
        task_id, rev, first_tkt = self.start_and_pass()
        first_ev = self.repo / first_tkt["evidencePath"]
        first_bytes = first_ev.read_bytes()

        # Reopen rejected while active
        _, bad_reopen = self.run_cli("state", self.guard(task_id, rev) | {"op": "reopen"})
        self.assertFalse(bad_reopen["ok"])
        self.assertEqual(bad_reopen["code"], "invalid_transition")

        # Cancel
        _, canceled = self.run_cli("state", self.guard(task_id, rev) | {"op": "cancel"})
        self.assertTrue(canceled["ok"], canceled)

        # Resume rejected on canceled task
        _, bad_resume = self.run_cli("state", self.guard(task_id, canceled["rev"]) | {"op": "resume"})
        self.assertFalse(bad_resume["ok"])
        self.assertEqual(bad_resume["code"], "invalid_transition")

        # Explicit reopen succeeds and invalidates old proof
        _, reopened = self.run_cli("state", self.guard(task_id, canceled["rev"]) | {"op": "reopen"})
        self.assertTrue(reopened["ok"], reopened)
        self.assertEqual(reopened["status"], "active")
        self.assertEqual(reopened["invalidatedProofs"], 1)

        _, st = self.run_cli("status")
        self.assertEqual(st["checks"]["accept"]["status"], "stale")
        self.assertEqual(st["checks"]["accept"]["reason"], "reopened")

        # Finish blocked until re-verified
        _, fin_blocked = self.run_cli("finish", self.guard(task_id, reopened["rev"]))
        self.assertFalse(fin_blocked["ok"])
        self.assertEqual(fin_blocked["code"], "unmet_checks")

        # Fresh verification passes and preserves earlier proof file
        _, second_tkt = self.run_cli("prepare", self.guard(task_id, reopened["rev"]) | {"check": "accept"})
        self.assertNotEqual(second_tkt["evidencePath"], first_tkt["evidencePath"])
        self.assertEqual(self.run_check_and_write(second_tkt), 0)
        _, rec = self.run_cli("record", self.guard(task_id, second_tkt["rev"]) | {"ticketId": second_tkt["ticketId"]})
        self.assertTrue(rec["ok"], rec)
        _, fin = self.run_cli("finish", self.guard(task_id, rec["rev"]))
        self.assertTrue(fin["ok"], fin)
        self.assertEqual(first_ev.read_bytes(), first_bytes)

    def test_legacy_watchdog_fields_quieted_when_inactive_and_restored_on_reactivation(self):
        sf = self.repo / ".agents/active-commitments.json"
        sf.parent.mkdir(parents=True, exist_ok=True)
        commitments = [{"id": "c1", "status": "pending", "text": "Keep legacy commitment"}]
        sf.write_text(json.dumps({
            "goal": "Legacy adopted goal",
            "ownerConversationId": "owner-a",
            "requirementsAnchor": "Exact anchor text",
            "verbatimUserMust": ["Exact user requirement"],
            "commitments": commitments,
            "unknownLegacyMeta": {"keep": True, "tags": ["v0"]},
        }), encoding="utf-8")

        _, adopted = self.run_cli("adopt", make_value(
            goal="Legacy adopted goal",
            requirementsAnchor="Exact anchor text",
            verbatimUserMust=["Exact user requirement"],
            commitments=commitments,
        ))
        self.assertTrue(adopted["ok"], adopted)
        tid, rev = adopted["taskId"], adopted["rev"]

        def read_raw(path: Path = sf) -> dict:
            return json.loads(path.read_text(encoding="utf-8"))

        def assert_active_raw(raw: dict):
            self.assertEqual(raw.get("requirementsAnchor"), "Exact anchor text")
            self.assertEqual(raw.get("verbatimUserMust"), ["Exact user requirement"])
            self.assertEqual(raw.get("commitments"), commitments)
            self.assertNotIn("storedRequirements", raw)
            self.assertEqual(raw.get("unknownLegacyMeta"), {"keep": True, "tags": ["v0"]})

        def assert_quiet_raw_and_status(expected_state: str, raw: dict):
            for k in ("requirementsAnchor", "verbatimUserMust", "commitments"):
                self.assertNotIn(k, raw)
            self.assertEqual(raw.get("unknownLegacyMeta"), {"keep": True, "tags": ["v0"]})
            _, st = self.run_cli("status")
            self.assertEqual(st["state"], expected_state)
            self.assertEqual(st["requirementsAnchor"], "Exact anchor text")
            self.assertEqual(st["verbatimUserMust"], ["Exact user requirement"])
            self.assertEqual(st["commitments"], commitments)

        assert_active_raw(read_raw())

        # Pause quiets raw top-level legacy fields; resume restores them
        _, paused = self.run_cli("state", self.guard(tid, rev) | {"op": "pause"})
        self.assertTrue(paused["ok"], paused)
        assert_quiet_raw_and_status("paused", read_raw())
        _, resumed = self.run_cli("state", self.guard(tid, paused["rev"]) | {"op": "resume"})
        self.assertTrue(resumed["ok"], resumed)
        assert_active_raw(read_raw())

        # Release quiets raw top-level legacy fields; handoff restores them
        _, released = self.run_cli("state", self.guard(tid, resumed["rev"]) | {"op": "release"})
        self.assertTrue(released["ok"], released)
        assert_quiet_raw_and_status("active", read_raw())
        _, handed = self.run_cli("state", {
            "expectedTaskId": tid, "expectedRev": released["rev"], "op": "handoff", "newOwner": "owner-a",
        })
        self.assertTrue(handed["ok"], handed)
        assert_active_raw(read_raw())

        # Cancel quiets raw top-level legacy fields; reopen restores them
        _, canceled = self.run_cli("state", self.guard(tid, handed["rev"]) | {"op": "cancel"})
        self.assertTrue(canceled["ok"], canceled)
        assert_quiet_raw_and_status("canceled", read_raw())
        _, reopened = self.run_cli("state", self.guard(tid, canceled["rev"]) | {"op": "reopen"})
        self.assertTrue(reopened["ok"], reopened)
        assert_active_raw(read_raw())

        # Finish quiets both live closed JSON and archived snapshot while status retains facts
        (self.repo / "product.txt").write_text("approved\n", encoding="utf-8")
        _, tkt = self.run_cli("prepare", self.guard(tid, reopened["rev"]) | {"check": "accept"})
        self.assertEqual(self.run_check_and_write(tkt), 0)
        _, rec = self.run_cli("record", self.guard(tid, tkt["rev"]) | {"ticketId": tkt["ticketId"]})
        self.assertTrue(rec["ok"], rec)
        _, fin = self.run_cli("finish", self.guard(tid, rec["rev"]))
        self.assertTrue(fin["ok"], fin)
        assert_quiet_raw_and_status("completed", read_raw())
        assert_quiet_raw_and_status("completed", read_raw(self.repo / fin["archived"]))

    def test_finish_single_timestamp_prevents_start_archive_conflict(self):
        task_id, rev, _ = self.start_and_pass()
        ticks = iter(["2026-11-30T09:00:00Z", "2026-11-30T09:00:01Z", "2026-11-30T09:00:02Z"])
        with mock.patch.object(agy_task, "now_iso", side_effect=lambda: next(ticks)):
            fin = agy_task.cmd_finish(self.repo, self.guard(task_id, rev))
        self.assertTrue(fin["ok"], fin)
        active_path = self.repo / ".agents/active-commitments.json"
        archive_path = self.repo / fin["archived"]
        self.assertTrue(archive_path.is_file())
        self.assertEqual(active_path.read_bytes(), archive_path.read_bytes())
        saved = json.loads(active_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["completedAt"], "2026-11-30T09:00:00Z")
        self.assertEqual(saved["updatedAt"], "2026-11-30T09:00:00Z")

        # Subsequent start archives exact same bytes without archive_conflict
        _, next_task = self.run_cli(
            "start",
            make_value(goal="Next task after finish") | self.guard(task_id, fin["rev"]),
        )
        self.assertTrue(next_task["ok"], next_task)
        self.assertEqual(next_task["archived"], fin["archived"])

    def test_finish_active_write_failure_leaves_no_orphaned_archive_and_retry_succeeds(self):
        task_id, rev, _ = self.start_and_pass()
        active_path = self.repo / ".agents/active-commitments.json"
        before_active = active_path.read_bytes()
        expected_archive = self.repo / f".agents/task-state/archive/{task_id}-r{rev + 1}.json"

        real_write_json = agy_task.atomic_write_json

        def fail_active(target: Path, obj: dict):
            if target == active_path:
                raise OSError("simulated active write failure")
            return real_write_json(target, obj)

        ticks = iter(["2026-11-30T09:01:00Z", "2026-11-30T09:01:05Z"])
        with mock.patch.object(agy_task, "now_iso", side_effect=lambda: next(ticks)):
            with mock.patch.object(agy_task, "atomic_write_json", side_effect=fail_active):
                with self.assertRaises(OSError):
                    agy_task.cmd_finish(self.repo, self.guard(task_id, rev))
            self.assertEqual(active_path.read_bytes(), before_active)
            self.assertFalse(expected_archive.exists())

            # Retrying at original rev succeeds cleanly with matching active and archive bytes
            fin = agy_task.cmd_finish(self.repo, self.guard(task_id, rev))
        self.assertTrue(fin["ok"], fin)
        self.assertEqual(fin["rev"], rev + 1)
        self.assertTrue(expected_archive.is_file())
        self.assertEqual(active_path.read_bytes(), expected_archive.read_bytes())

    def test_finish_late_archive_failure_retries_idempotently_with_current_rev(self):
        task_id, rev, _ = self.start_and_pass()
        active_path = self.repo / ".agents/active-commitments.json"
        expected_archive = self.repo / f".agents/task-state/archive/{task_id}-r{rev + 1}.json"

        real_write_bytes = agy_task.atomic_write_bytes

        def fail_archive(target: Path, data: bytes, dir_mode: int | None = None):
            if target == expected_archive:
                raise OSError("simulated archive write failure")
            return real_write_bytes(target, data, dir_mode=dir_mode)

        with mock.patch.object(agy_task, "now_iso", return_value="2026-11-30T09:02:00Z"):
            with mock.patch.object(agy_task, "atomic_write_bytes", side_effect=fail_archive):
                with self.assertRaises(OSError):
                    agy_task.cmd_finish(self.repo, self.guard(task_id, rev))

        # Active state is already completed at rev + 1 while archive is missing
        completed_bytes = active_path.read_bytes()
        completed_doc = json.loads(completed_bytes.decode("utf-8"))
        self.assertEqual(completed_doc["status"], "completed")
        self.assertEqual(completed_doc["rev"], rev + 1)
        self.assertFalse(expected_archive.exists())

        # Old rev fails with rev_mismatch pointing at currentRev
        _, old_retry = self.run_cli("finish", self.guard(task_id, rev))
        self.assertFalse(old_retry["ok"])
        self.assertEqual(old_retry["code"], "rev_mismatch")
        self.assertEqual(old_retry["detail"]["currentRev"], rev + 1)

        # Wrong owner is rejected even on completed task
        _, wrong_owner = self.run_cli("finish", self.guard(task_id, rev + 1, owner="owner-b"))
        self.assertFalse(wrong_owner["ok"])
        self.assertEqual(wrong_owner["code"], "owner_mismatch")

        # Post-completion workspace drift does not block idempotent archive fill
        (self.repo / "product.txt").write_text("post-finish edit\n", encoding="utf-8")
        (self.repo / "extra.txt").write_text("unrelated file\n", encoding="utf-8")
        _, retry_ok = self.run_cli("finish", self.guard(task_id, rev + 1))
        self.assertTrue(retry_ok["ok"], retry_ok)
        self.assertEqual(retry_ok["rev"], rev + 1)
        self.assertEqual(retry_ok["status"], "completed")
        self.assertEqual(retry_ok["archived"], expected_archive.relative_to(self.repo).as_posix())
        self.assertTrue(expected_archive.is_file())
        self.assertEqual(active_path.read_bytes(), completed_bytes)
        self.assertEqual(expected_archive.read_bytes(), completed_bytes)

        # Repeating finish on already-archived done task stays idempotent with no rev bump
        _, repeat_ok = self.run_cli("finish", self.guard(task_id, rev + 1))
        self.assertTrue(repeat_ok["ok"], repeat_ok)
        self.assertEqual(repeat_ok["rev"], rev + 1)
        self.assertEqual(repeat_ok["archived"], retry_ok["archived"])
        self.assertEqual(active_path.read_bytes(), completed_bytes)

        # Subsequent start can archive the exact same completed bytes with no archive_conflict
        _, next_task = self.run_cli(
            "start",
            make_value(goal="Follow-up task") | self.guard(task_id, rev + 1),
        )
        self.assertTrue(next_task["ok"], next_task)
        self.assertEqual(next_task["archived"], retry_ok["archived"])

    def test_concurrent_optimistic_lock_threads_allow_only_one_winner(self):
        _, task = self.run_cli("start", make_value())
        tid, rev = task["taskId"], task["rev"]
        results: list[tuple[int, dict]] = []
        errors: list[tuple[int, BaseException]] = []
        barrier = threading.Barrier(4)
        lock = threading.Lock()

        def worker(idx: int):
            try:
                barrier.wait(timeout=10)
                res = self.run_cli("progress", self.guard(tid, rev) | {"phase": f"worker-{idx}"})
                with lock:
                    results.append(res)
            except BaseException as exc:
                try:
                    barrier.abort()
                except Exception:
                    pass
                with lock:
                    errors.append((idx, exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=15)
        for th in threads:
            self.assertFalse(th.is_alive(), "worker thread timed out")
        self.assertEqual(errors, [], f"worker errors: {errors}")

        winners = [r for code, r in results if code == 0 and r.get("ok")]
        losers = [r for code, r in results if code == 1]
        self.assertEqual(len(winners), 1, results)
        self.assertEqual(winners[0]["rev"], rev + 1)
        self.assertEqual(len(losers), 3, results)
        for loser in losers:
            self.assertIn(loser["code"], ("rev_mismatch", "busy"))
            if loser["code"] == "rev_mismatch":
                self.assertEqual(loser["detail"]["currentRev"], rev + 1)

    def test_finish_blocks_out_of_scope_head_change_and_restore_from_archive(self):
        task_id, rev, _ = self.start_and_pass()
        # Extra file outside scope blocks finish
        extra = self.repo / "outside.txt"
        extra.write_text("stray\n", encoding="utf-8")
        _, fin_oos = self.run_cli("finish", self.guard(task_id, rev))
        self.assertFalse(fin_oos["ok"])
        self.assertEqual(fin_oos["code"], "out_of_scope")
        self.assertEqual(fin_oos["detail"]["outOfScopePaths"], ["outside.txt"])
        extra.unlink()

        # progress refuses requirement fields
        _, bad_prog = self.run_cli("progress", self.guard(task_id, rev) | {"goal": "hijack"})
        self.assertFalse(bad_prog["ok"])
        self.assertEqual(bad_prog["code"], "use_correct")

        # Another owner cannot hijack active task via start
        _, bad_start = self.run_cli("start", make_value(owner="owner-b") | {"expectedTaskId": task_id, "expectedRev": rev})
        self.assertFalse(bad_start["ok"])
        self.assertEqual(bad_start["code"], "owner_mismatch")

        # Complete first task, start second task, then restore first task from archive
        _, fin1 = self.run_cli("finish", self.guard(task_id, rev))
        self.assertTrue(fin1["ok"], fin1)
        _, task2 = self.run_cli("start", make_value(goal="Second task") | self.guard(task_id, fin1["rev"]))
        self.assertTrue(task2["ok"], task2)
        _, listed = self.run_cli("list")
        self.assertEqual(listed["active"]["taskId"], task2["taskId"])
        self.assertEqual([a["taskId"] for a in listed["archives"]], [task_id])

        _, restored = self.run_cli("restore", self.guard(task2["taskId"], task2["rev"]) | {"taskId": task_id})
        self.assertTrue(restored["ok"], restored)
        self.assertEqual(restored["taskId"], task_id)
        self.assertEqual(restored["archivedPrevious"], f".agents/task-state/archive/{task2['taskId']}-r{task2['rev']}.json")

        # Git HEAD change rejects finish on active task
        _, fin_head = self.run_cli("finish", self.guard(task_id, restored["rev"]))
        self.assertTrue(fin_head["ok"], fin_head)
        _, task3 = self.run_cli("start", make_value(goal="HEAD check task") | self.guard(task_id, fin_head["rev"]))
        (self.repo / "product.txt").write_text("approved\n", encoding="utf-8")
        _, t3 = self.run_cli("prepare", self.guard(task3["taskId"], task3["rev"]) | {"check": "accept"})
        self.assertEqual(self.run_check_and_write(t3), 0)
        _, rec3 = self.run_cli("record", self.guard(task3["taskId"], t3["rev"]) | {"ticketId": t3["ticketId"]})
        subprocess.run(["git", "-C", str(self.repo), "add", "product.txt"], check=True, timeout=15)
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "-qm", "advance head"],
            check=True,
            timeout=15,
        )
        _, fin_bad_head = self.run_cli("finish", self.guard(task3["taskId"], rec3["rev"]))
        self.assertFalse(fin_bad_head["ok"])
        self.assertEqual(fin_bad_head["code"], "head_changed")


class TicketAndEvidenceTests(TaskContinuityFixture):
    def test_newer_prepare_invalidates_same_check_only_and_preserves_committed_proofs(self):
        extra = {"other": {"argv": [sys.executable, "check.py"], "inputs": ["product.txt", "check.py"]}}
        _, task = self.run_cli("start", make_value(extra_checks=extra))
        tid, rev = task["taskId"], task["rev"]

        # First committed proof (failed)
        _, t1 = self.run_cli("prepare", self.guard(tid, rev) | {"check": "accept"})
        self.assertEqual(self.run_check_and_write(t1), 1)
        _, r1 = self.run_cli("record", self.guard(tid, t1["rev"]) | {"ticketId": t1["ticketId"]})
        self.assertTrue(r1["ok"] and r1["resultStatus"] == "failed", r1)
        p1_path = self.repo / t1["evidencePath"]
        p1_bytes = p1_path.read_bytes()

        # Prepare other check, then two overlapping runs of accept
        (self.repo / "product.txt").write_text("approved\n", encoding="utf-8")
        _, t_other = self.run_cli("prepare", self.guard(tid, r1["rev"]) | {"check": "other"})
        _, t2 = self.run_cli("prepare", self.guard(tid, t_other["rev"]) | {"check": "accept"})
        _, t3 = self.run_cli("prepare", self.guard(tid, t2["rev"]) | {"check": "accept"})
        self.assertEqual(t3["invalidatedTickets"], 1)
        self.assertEqual(len({t1["evidencePath"], t2["evidencePath"], t3["evidencePath"]}), 3)

        # Late result for superseded t2 rejected
        self.assertEqual(self.run_check_and_write(t2), 0)
        _, old_rec = self.run_cli("record", self.guard(tid, t3["rev"]) | {"ticketId": t2["ticketId"]})
        self.assertFalse(old_rec["ok"])
        self.assertEqual(old_rec["code"], "ticket_invalid")

        # Newer t3 and unrelated t_other both succeed, while committed p1 file stays untouched
        self.assertEqual(self.run_check_and_write(t3, use_output_path=True), 0)
        _, r3 = self.run_cli("record", self.guard(tid, t3["rev"]) | {"ticketId": t3["ticketId"]})
        self.assertTrue(r3["ok"] and r3["resultStatus"] == "passed", r3)
        self.assertEqual(self.run_check_and_write(t_other), 0)
        _, ro = self.run_cli("record", self.guard(tid, r3["rev"]) | {"ticketId": t_other["ticketId"]})
        self.assertTrue(ro["ok"] and ro["resultStatus"] == "passed", ro)
        self.assertEqual(p1_path.read_bytes(), p1_bytes)

    def test_explicit_preexisting_report_path_supported_and_stale_output_rejected(self):
        report_rel = "reports/existing-report.json"
        report_path = self.repo / report_rel
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text('{"old": true}\n', encoding="utf-8")
        old_log = self.repo / "historical.log"
        old_log.write_text("earlier pass\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", report_rel, "historical.log"], check=True, timeout=15)
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "-qm", "add preexisting report"],
            check=True,
            timeout=15,
        )

        val = make_value(
            scope=["product.txt", report_rel],
            checks={
                "accept": {
                    "argv": [sys.executable, "check.py"],
                    "inputs": ["product.txt", "check.py"],
                    "evidencePath": report_rel,
                }
            },
        )
        _, task = self.run_cli("start", val)
        self.assertTrue(task["ok"], task)
        _, tkt = self.run_cli("prepare", self.guard(task["taskId"], task["rev"]) | {"check": "accept"})
        self.assertTrue(tkt["ok"], tkt)
        self.assertEqual(tkt["evidencePath"], report_rel)

        # Reject outputPath that predates prepare
        report_path.write_text(json.dumps({
            "schema": "agy-task-result/v1", "ticketId": tkt["ticketId"],
            "argv": tkt["argv"], "exitCode": 0, "outputPath": "historical.log",
        }), encoding="utf-8")
        _, stale_rec = self.run_cli("record", self.guard(task["taskId"], tkt["rev"]) | {"ticketId": tkt["ticketId"]})
        self.assertFalse(stale_rec["ok"])
        self.assertEqual(stale_rec["code"], "stale_output")

        # Reject inline stdout without fresh outputPath for passing claim
        report_path.write_text(json.dumps({
            "schema": "agy-task-result/v1", "ticketId": tkt["ticketId"],
            "argv": tkt["argv"], "exitCode": 0, "stdout": old_log.read_text(encoding="utf-8"),
        }), encoding="utf-8")
        _, inline_rec = self.run_cli("record", self.guard(task["taskId"], tkt["rev"]) | {"ticketId": tkt["ticketId"]})
        self.assertFalse(inline_rec["ok"])
        self.assertEqual(inline_rec["code"], "missing_output")

        # Reject self-referencing evidencePath on explicit external report path
        report_path.write_text(json.dumps({
            "schema": "agy-task-result/v1", "ticketId": tkt["ticketId"],
            "argv": tkt["argv"], "exitCode": 0, "outputPath": report_rel,
        }), encoding="utf-8")
        _, self_rec = self.run_cli("record", self.guard(task["taskId"], tkt["rev"]) | {"ticketId": tkt["ticketId"]})
        self.assertFalse(self_rec["ok"])
        self.assertEqual(self_rec["code"], "invalid_result")

        # Valid fresh outputPath written for explicit report path succeeds
        (self.repo / "product.txt").write_text("approved\n", encoding="utf-8")
        self.assertEqual(self.run_check_and_write(tkt, use_output_path=True), 0)
        _, rec = self.run_cli("record", self.guard(task["taskId"], tkt["rev"]) | {"ticketId": tkt["ticketId"]})
        self.assertTrue(rec["ok"] and rec["resultStatus"] == "passed", rec)

    def test_passing_requires_fresh_output_file_while_failed_blocked_inline_and_historical_work(self):
        _, task = self.run_cli("start", make_value())
        tid, rev = task["taskId"], task["rev"]

        # 1. Failed inline stdout (no outputPath) is still accepted distinctly
        _, t_fail = self.run_cli("prepare", self.guard(tid, rev) | {"check": "accept"})
        self.assertTrue(t_fail["ok"], t_fail)
        self.assertEqual(t_fail["outputPath"], t_fail["evidencePath"].removesuffix(".json") + ".log")
        self.assertEqual(self.run_check_and_write(t_fail, use_output_path=False), 1)
        _, r_fail = self.run_cli("record", self.guard(tid, t_fail["rev"]) | {"ticketId": t_fail["ticketId"]})
        self.assertTrue(r_fail["ok"] and r_fail["resultStatus"] == "failed", r_fail)

        # 2. Blocked inline stderr (no outputPath) is still accepted distinctly
        _, t_blk = self.run_cli("prepare", self.guard(tid, r_fail["rev"]) | {"check": "accept"})
        blk_ev = self.repo / t_blk["evidencePath"]
        blk_ev.parent.mkdir(parents=True, exist_ok=True)
        blk_ev.write_text(json.dumps({
            "schema": "agy-task-result/v1", "ticketId": t_blk["ticketId"],
            "argv": t_blk["argv"], "exitCode": 2, "status": "blocked", "stderr": "missing dependency\n",
        }), encoding="utf-8")
        _, r_blk = self.run_cli("record", self.guard(tid, t_blk["rev"]) | {"ticketId": t_blk["ticketId"]})
        self.assertTrue(r_blk["ok"] and r_blk["resultStatus"] == "blocked", r_blk)

        # 3. New ticket + old inline stdout + exit 0 rejected; self-referencing evidencePath rejected
        (self.repo / "product.txt").write_text("approved\n", encoding="utf-8")
        _, t_pass = self.run_cli("prepare", self.guard(tid, r_blk["rev"]) | {"check": "accept"})
        pass_ev = self.repo / t_pass["evidencePath"]
        pass_ev.write_text(json.dumps({
            "schema": "agy-task-result/v1", "ticketId": t_pass["ticketId"],
            "argv": t_pass["argv"], "exitCode": 0, "stdout": "earlier pass\n",
        }), encoding="utf-8")
        _, r_inline = self.run_cli("record", self.guard(tid, t_pass["rev"]) | {"ticketId": t_pass["ticketId"]})
        self.assertFalse(r_inline["ok"])
        self.assertEqual(r_inline["code"], "missing_output")

        pass_ev.write_text(json.dumps({
            "schema": "agy-task-result/v1", "ticketId": t_pass["ticketId"],
            "argv": t_pass["argv"], "exitCode": 0, "outputPath": t_pass["evidencePath"],
        }), encoding="utf-8")
        _, r_self = self.run_cli("record", self.guard(tid, t_pass["rev"]) | {"ticketId": t_pass["ticketId"]})
        self.assertFalse(r_self["ok"])
        self.assertEqual(r_self["code"], "output_mismatch")

        # 4. Managed sibling fresh outputPath succeeds and is hash-verified on status
        self.assertEqual(self.run_check_and_write(t_pass, use_output_path=True), 0)
        out_file = self.repo / t_pass["outputPath"]
        self.assertTrue(out_file.is_file())
        _, r_ok = self.run_cli("record", self.guard(tid, t_pass["rev"]) | {"ticketId": t_pass["ticketId"]})
        self.assertTrue(r_ok["ok"] and r_ok["resultStatus"] == "passed", r_ok)
        _, st_ok = self.run_cli("status")
        self.assertEqual(st_ok["checks"]["accept"]["status"], "passed")

        # Mutating the output file invalidates the proof via existing hash check
        out_file.write_text("tampered\n", encoding="utf-8")
        _, st_tampered = self.run_cli("status")
        self.assertEqual(st_tampered["checks"]["accept"]["status"], "stale")
        self.assertEqual(st_tampered["checks"]["accept"]["reason"], "output_missing_or_changed")

        # 5. Historical proof record without outputPath stays verifiable
        sf = self.repo / ".agents/active-commitments.json"
        raw = json.loads(sf.read_text(encoding="utf-8"))
        raw["proofs"]["accept"]["outputPath"] = None
        raw["proofs"]["accept"]["outputSha256"] = None
        sf.write_text(json.dumps(raw), encoding="utf-8")
        _, st_hist = self.run_cli("status")
        self.assertEqual(st_hist["checks"]["accept"]["status"], "passed")

    def test_managed_ticket_rejects_other_fresh_output_and_accepts_own_empty_file(self):
        extra = {"other": {"argv": [sys.executable, "check.py"], "inputs": ["product.txt", "check.py"]}}
        _, task = self.run_cli("start", make_value(extra_checks=extra))
        tid, rev = task["taskId"], task["rev"]
        (self.repo / "product.txt").write_text("approved\n", encoding="utf-8")

        _, t_accept = self.run_cli("prepare", self.guard(tid, rev) | {"check": "accept"})
        _, t_other = self.run_cli("prepare", self.guard(tid, t_accept["rev"]) | {"check": "other"})
        self.assertEqual(self.run_check_and_write(t_other, use_output_path=True), 0)
        _, r_other = self.run_cli("record", self.guard(tid, t_other["rev"]) | {"ticketId": t_other["ticketId"]})
        self.assertTrue(r_other["ok"] and r_other["resultStatus"] == "passed", r_other)

        # Managed default ticket cannot borrow another check's freshly generated outputPath
        accept_ev = self.repo / t_accept["evidencePath"]
        accept_ev.parent.mkdir(parents=True, exist_ok=True)
        accept_ev.write_text(json.dumps({
            "schema": "agy-task-result/v1", "ticketId": t_accept["ticketId"],
            "argv": t_accept["argv"], "exitCode": 0, "outputPath": t_other["outputPath"],
        }), encoding="utf-8")
        _, r_borrowed = self.run_cli("record", self.guard(tid, r_other["rev"]) | {"ticketId": t_accept["ticketId"]})
        self.assertFalse(r_borrowed["ok"])
        self.assertEqual(r_borrowed["code"], "output_mismatch")

        # Its own freshly created zero-length output file passes and is hashed
        own_out = self.repo / t_accept["outputPath"]
        own_out.write_bytes(b"")
        accept_ev.write_text(json.dumps({
            "schema": "agy-task-result/v1", "ticketId": t_accept["ticketId"],
            "argv": t_accept["argv"], "exitCode": 0, "outputPath": t_accept["outputPath"],
        }), encoding="utf-8")
        _, r_empty = self.run_cli("record", self.guard(tid, r_other["rev"]) | {"ticketId": t_accept["ticketId"]})
        self.assertTrue(r_empty["ok"] and r_empty["resultStatus"] == "passed", r_empty)

        sf = self.repo / ".agents/active-commitments.json"
        proof = json.loads(sf.read_text(encoding="utf-8"))["proofs"]["accept"]
        self.assertEqual(proof["outputPath"], t_accept["outputPath"])
        self.assertEqual(proof["outputSha256"], "sha256:" + hashlib.sha256(b"").hexdigest())

        _, st_ok = self.run_cli("status")
        self.assertEqual(st_ok["checks"]["accept"]["status"], "passed")

        # Mutating the hashed empty output file invalidates the proof
        own_out.write_bytes(b"x")
        _, st_stale = self.run_cli("status")
        self.assertEqual(st_stale["checks"]["accept"]["status"], "stale")
        self.assertEqual(st_stale["checks"]["accept"]["reason"], "output_missing_or_changed")

    def test_ignored_agents_hook_drift_caught_on_finish(self):
        task_id, rev, _ = self.start_and_pass()
        (self.repo / ".git/info/exclude").write_text(".agents/\n", encoding="utf-8")
        hook = self.repo / ".agents/hooks.json"
        hook.write_text("{}\n", encoding="utf-8")
        _, fin = self.run_cli("finish", self.guard(task_id, rev))
        self.assertFalse(fin["ok"])
        self.assertEqual(fin["code"], "out_of_scope")
        hook.unlink()
        _, fin_ok = self.run_cli("finish", self.guard(task_id, rev))
        self.assertTrue(fin_ok["ok"], fin_ok)

    def test_narrow_control_fingerprints_and_ignored_input_staleness(self):
        (self.repo / ".git/info/exclude").write_text(".agents/\n.codex/\n", encoding="utf-8")
        expected = self.repo / ".agents/pilot/expected"
        expected.parent.mkdir(parents=True, exist_ok=True)
        expected.write_text("v1\n", encoding="utf-8")
        task_id, rev, _ = self.start_and_pass(
            checks={
                "accept": {
                    "argv": [sys.executable, "check.py"],
                    "inputs": ["product.txt", "check.py", ".agents/pilot/expected"],
                }
            }
        )

        # Ignored .agents/hooks.json introduced by another writer rejects finish
        hook = self.repo / ".agents/hooks.json"
        hook.write_text('{"hook": true}\n', encoding="utf-8")
        _, fin_hook = self.run_cli("finish", self.guard(task_id, rev))
        self.assertFalse(fin_hook["ok"])
        self.assertEqual(fin_hook["code"], "out_of_scope")
        self.assertEqual(fin_hook["detail"]["outOfScopePaths"], [".agents/hooks.json"])
        hook.unlink()

        # Ignored .agents/mcp_config.json introduced by another writer rejects finish
        mcp_cfg = self.repo / ".agents/mcp_config.json"
        mcp_cfg.write_text('{"mcpServers": {}}\n', encoding="utf-8")
        _, fin_mcp = self.run_cli("finish", self.guard(task_id, rev))
        self.assertFalse(fin_mcp["ok"])
        self.assertEqual(fin_mcp["code"], "out_of_scope")
        self.assertEqual(fin_mcp["detail"]["outOfScopePaths"], [".agents/mcp_config.json"])
        mcp_cfg.unlink()

        # Changing ignored .agents/pilot/expected only makes the check stale, not out of scope
        expected.write_text("v2\n", encoding="utf-8")
        _, st = self.run_cli("status")
        self.assertEqual(st["git"]["outOfScopePaths"], [])
        self.assertEqual(st["checks"]["accept"]["status"], "stale")
        self.assertEqual(st["checks"]["accept"]["reason"], "input_drift_after_record")
        _, fin_stale = self.run_cli("finish", self.guard(task_id, rev))
        self.assertFalse(fin_stale["ok"])
        self.assertEqual(fin_stale["code"], "unmet_checks")

        # Re-verifying allows finish without permanent scope violation
        _, tkt2 = self.run_cli("prepare", self.guard(task_id, rev) | {"check": "accept"})
        self.assertEqual(self.run_check_and_write(tkt2), 0)
        _, rec2 = self.run_cli("record", self.guard(task_id, tkt2["rev"]) | {"ticketId": tkt2["ticketId"]})
        self.assertTrue(rec2["ok"] and rec2["resultStatus"] == "passed", rec2)
        _, fin_ok = self.run_cli("finish", self.guard(task_id, rec2["rev"]))
        self.assertTrue(fin_ok["ok"], fin_ok)

        # Symlinked .codex is recorded as symlink itself without following into config.toml
        with tempfile.TemporaryDirectory(prefix="agy_codex_ext_") as ext:
            (Path(ext) / "config.toml").write_text("k = 1\n", encoding="utf-8")
            (self.repo / ".codex").symlink_to(ext)
            files = agy_task.capture_git_state(self.repo)["files"]
            self.assertIn(".codex", files)
            self.assertEqual(files[".codex"]["wt"], f"symlink:{ext}")
            self.assertNotIn(".codex/config.toml", files)

    def test_directory_input_without_trailing_slash_detects_content_drift_and_preserves_absent_semantics(self):
        src = self.repo / "src"
        src.mkdir()
        (src / "product.txt").write_text("approved\n", encoding="utf-8")
        # Real .git and __pycache__ directories under src are skipped
        (src / ".git").mkdir()
        (src / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (src / "__pycache__").mkdir()
        (src / "__pycache__" / "mod.pyc").write_bytes(b"pyc-v1")
        (self.repo / "check.py").write_text(
            "from pathlib import Path\n"
            "p = Path('src/product.txt').read_text(encoding='utf-8')\n"
            "print(p, end='')\n"
            "raise SystemExit(0 if p == 'approved\\n' else 1)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(self.repo), "add", "src/product.txt", "check.py"], check=True, timeout=15)
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "-qm", "add src input"],
            check=True,
            timeout=15,
        )

        # Preserve absent semantics for trailing-slash vs non-trailing-slash inputs
        absent_fps = agy_task.fingerprint_inputs(self.repo, ["missing_file", "missing_dir/"])
        self.assertEqual(absent_fps, {"missing_file": "MISSING", "missing_dir/": "MISSING_DIR"})

        _, task = self.run_cli("start", make_value(
            scope=["src/"],
            checks={"accept": {"argv": [sys.executable, "check.py"], "inputs": ["src", "check.py"]}},
        ))
        self.assertTrue(task["ok"], task)
        _, tkt = self.run_cli("prepare", self.guard(task["taskId"], task["rev"]) | {"check": "accept"})
        self.assertTrue(tkt["ok"], tkt)
        self.assertEqual(self.run_check_and_write(tkt), 0)
        _, rec = self.run_cli("record", self.guard(task["taskId"], tkt["rev"]) | {"ticketId": tkt["ticketId"]})
        self.assertTrue(rec["ok"] and rec["resultStatus"] == "passed", rec)

        # Mutating inside real __pycache__ does not stale the proof
        (src / "__pycache__" / "mod.pyc").write_bytes(b"pyc-v2")
        _, st_clean = self.run_cli("status")
        self.assertEqual(st_clean["checks"]["accept"]["status"], "passed")

        # Modifying src/product.txt stales proof and rejects finish
        (src / "product.txt").write_text("tampered\n", encoding="utf-8")
        _, st_drift = self.run_cli("status")
        self.assertEqual(st_drift["checks"]["accept"]["status"], "stale")
        self.assertEqual(st_drift["checks"]["accept"]["reason"], "input_drift_after_record")
        _, fin = self.run_cli("finish", self.guard(task["taskId"], rec["rev"]))
        self.assertFalse(fin["ok"])
        self.assertEqual(fin["code"], "unmet_checks")

    def test_nested_directory_symlink_inside_declared_tree_is_refused(self):
        src = self.repo / "src"
        nested = src / "nested"
        nested.mkdir(parents=True)
        (nested / "item.txt").write_text("ok\n", encoding="utf-8")
        _, task = self.run_cli("start", make_value(
            scope=["src/"],
            checks={"accept": {"argv": [sys.executable, "check.py"], "inputs": ["src"]}},
        ))
        self.assertTrue(task["ok"], task)

        with tempfile.TemporaryDirectory(prefix="agy_dir_link_") as ext:
            (Path(ext) / "secret.txt").write_text("outside\n", encoding="utf-8")
            link = nested / "linked"
            link.symlink_to(ext, target_is_directory=True)
            _, bad_prep = self.run_cli("prepare", self.guard(task["taskId"], task["rev"]) | {"check": "accept"})
            self.assertFalse(bad_prep["ok"])
            self.assertEqual(bad_prep["code"], "external_or_symlink")
            link.unlink()

            # Symlink named __pycache__ pointing to a directory must also be refused, not skipped
            fake_cache = nested / "__pycache__"
            fake_cache.symlink_to(ext, target_is_directory=True)
            _, bad_cache = self.run_cli("prepare", self.guard(task["taskId"], task["rev"]) | {"check": "accept"})
            self.assertFalse(bad_cache["ok"])
            self.assertEqual(bad_cache["code"], "external_or_symlink")
            fake_cache.unlink()


class AdoptAndCorrectionTests(TaskContinuityFixture):
    def test_adopt_identifies_legacy_conversation_id(self):
        ledger = self.repo / ".agents/active-commitments.json"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        legacy = b'{"goal":"Legacy goal","conversation_id":"old","hardRules":["Keep rule"]}'
        ledger.write_bytes(legacy)

        _, status = self.run_cli("status")
        self.assertEqual(status["legacy"]["ownerConversationId"], "old")
        self.assertEqual(status["legacy"]["hardRules"], ["Keep rule"])
        _, blocked = self.run_cli("adopt", make_value(owner="new"))
        self.assertEqual(blocked["code"], "handoff_blocked")
        self.assertEqual(ledger.read_bytes(), legacy)

        _, adopted = self.run_cli("adopt", make_value(owner="new", confirmedOldEnded=True))
        self.assertTrue(adopted["ok"], adopted)
        self.assertEqual((self.repo / adopted["backupPath"]).read_bytes(), legacy)
        self.assertEqual(json.loads(ledger.read_bytes())["conversation_id"], "new")

    def test_adopt_refuses_conflicting_legacy_owner_fields(self):
        ledger = self.repo / ".agents/active-commitments.json"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        legacy = b'{"goal":"Legacy goal","conversation_id":"one","ownerConversationId":"two"}'
        ledger.write_bytes(legacy)

        _, status = self.run_cli("status")
        self.assertEqual(status["state"], "corrupt")
        _, blocked = self.run_cli("adopt", make_value(owner="one", confirmedOldEnded=True))
        self.assertEqual(blocked["code"], "adopt_blocked")
        self.assertEqual(ledger.read_bytes(), legacy)

    def test_adopt_other_owner_requires_confirmation_and_unique_backup_after_validation(self):
        sf = self.repo / ".agents/active-commitments.json"
        sf.parent.mkdir(parents=True, exist_ok=True)
        legacy_bytes = json.dumps({
            "goal": "Legacy goal",
            "ownerConversationId": "legacy-owner",
            "verbatimUserMust": ["Keep legacy rule"],
        }, indent=2).encode("utf-8")
        sf.write_bytes(legacy_bytes)
        backup_dir = self.repo / ".agents/task-state/legacy-backups"

        # 1. Adopting as another owner without confirmedOldEnded fails & leaves legacy untouched
        _, blocked = self.run_cli("adopt", make_value(owner="new-owner"))
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["code"], "handoff_blocked")
        self.assertEqual(sf.read_bytes(), legacy_bytes)
        self.assertFalse(backup_dir.exists())

        # 2. Validation failure (bad scope) with confirmation fails BEFORE creating backup
        _, bad_val = self.run_cli("adopt", make_value(owner="new-owner", confirmedOldEnded=True, scope=[]))
        self.assertFalse(bad_val["ok"])
        self.assertEqual(bad_val["code"], "invalid_scope")
        self.assertEqual(sf.read_bytes(), legacy_bytes)
        self.assertFalse(backup_dir.exists())

        # 3. Valid confirmed adopt writes unique backup and saves v1 state
        _, adopted1 = self.run_cli("adopt", make_value(owner="new-owner", confirmedOldEnded=True))
        self.assertTrue(adopted1["ok"], adopted1)
        bak1 = self.repo / adopted1["backupPath"]
        self.assertTrue(bak1.is_file())
        self.assertEqual(bak1.read_bytes(), legacy_bytes)

        # 4. A second adoption within the same second creates a distinct unique backup
        sf.write_bytes(legacy_bytes)
        _, adopted2 = self.run_cli("adopt", make_value(owner="new-owner", confirmedOldEnded=True))
        self.assertTrue(adopted2["ok"], adopted2)
        self.assertNotEqual(adopted1["backupPath"], adopted2["backupPath"])
        self.assertTrue(bak1.is_file() and (self.repo / adopted2["backupPath"]).is_file())

    def test_correction_history_validation_and_distinct_active_requirements(self):
        _, task = self.run_cli("start", make_value(
            verbatimUserMust=["Original raw requirement"],
            requirementsAnchor="old conflicting anchor",
        ))
        tid, rev = task["taskId"], task["rev"]

        # Reject correction without explicit reason, userWords, or verbatimUserMust
        _, no_reason = self.run_cli("correct", self.guard(tid, rev) | {"scope": ["product.txt"]})
        self.assertFalse(no_reason["ok"])
        self.assertEqual(no_reason["code"], "missing_field")

        # Reject blank reason even if verbatimUserMust is given
        _, blank_reason = self.run_cli(
            "correct",
            self.guard(tid, rev) | {"reason": "   ", "verbatimUserMust": ["Updated requirement"]},
        )
        self.assertFalse(blank_reason["ok"])
        self.assertEqual(blank_reason["code"], "missing_field")

        # 1. Correction with reason only (no injection into verbatimUserMust)
        _, c1 = self.run_cli(
            "correct",
            self.guard(tid, rev) | {"reason": "User clarified scope", "scope": ["product.txt", "check.py"]},
        )
        self.assertTrue(c1["ok"], c1)
        _, st1 = self.run_cli("status")
        self.assertEqual(st1["reqRev"], 2)
        self.assertEqual(st1["verbatimUserMust"], ["Original raw requirement"])
        self.assertEqual(len(st1["correctionHistory"]), 1)
        self.assertEqual(st1["correctionHistory"][0]["reason"], "User clarified scope")
        self.assertEqual(st1["correctionHistory"][0]["previousVerbatimUserMust"], ["Original raw requirement"])

        # 2. Correction replacing verbatimUserMust refreshes anchor and preserves prior raw words
        _, c2 = self.run_cli(
            "correct",
            self.guard(tid, c1["rev"]) | {"reason": "User replaced requirement", "verbatimUserMust": ["Second requirement"]},
        )
        self.assertTrue(c2["ok"], c2)
        _, st2 = self.run_cli("status")
        self.assertEqual(st2["reqRev"], 3)
        self.assertEqual(st2["verbatimUserMust"], ["Second requirement"])
        self.assertEqual(st2["requirementsAnchor"], "Second requirement")
        self.assertEqual(st2["correctionHistory"][1]["previousVerbatimUserMust"], ["Original raw requirement"])
        self.assertEqual(st2["correctionHistory"][1]["previousRequirementsAnchor"], "old conflicting anchor")
        self.assertEqual(st2["correctionHistory"][1]["activeVerbatimUserMust"], ["Second requirement"])

        # 3. Correction via userWords without reason (no injection into verbatimUserMust)
        _, c3 = self.run_cli(
            "correct",
            self.guard(tid, c2["rev"]) | {"userWords": "Narrow back to product.txt", "scope": ["product.txt"]},
        )
        self.assertTrue(c3["ok"], c3)
        _, st3 = self.run_cli("status")
        self.assertEqual(st3["reqRev"], 4)
        self.assertEqual(st3["verbatimUserMust"], ["Second requirement"])
        self.assertEqual(len(st3["correctionHistory"]), 3)
        self.assertEqual(st3["correctionHistory"][2]["userWords"], "Narrow back to product.txt")
        self.assertEqual(st3["lastCorrection"]["reqRev"], 4)

    def test_correction_invalidates_prior_passing_proof_and_blocks_finish(self):
        task_id, rev, _ = self.start_and_pass()
        _, corr = self.run_cli(
            "correct",
            self.guard(task_id, rev) | {
                "reason": "User added new acceptance constraint",
                "verbatimUserMust": ["Preserve the scope", "Re-verify after correction"],
            },
        )
        self.assertTrue(corr["ok"], corr)
        self.assertEqual(corr["reqRev"], 2)

        _, st = self.run_cli("status")
        self.assertEqual(st["checks"]["accept"]["status"], "stale")
        self.assertEqual(st["checks"]["accept"]["reason"], "requirement_revised")

        _, fin_blocked = self.run_cli("finish", self.guard(task_id, corr["rev"]))
        self.assertFalse(fin_blocked["ok"])
        self.assertEqual(fin_blocked["code"], "unmet_checks")

        _, tkt = self.run_cli("prepare", self.guard(task_id, corr["rev"]) | {"check": "accept"})
        self.assertEqual(self.run_check_and_write(tkt), 0)
        _, rec = self.run_cli("record", self.guard(task_id, tkt["rev"]) | {"ticketId": tkt["ticketId"]})
        self.assertTrue(rec["ok"] and rec["resultStatus"] == "passed", rec)
        _, fin_ok = self.run_cli("finish", self.guard(task_id, rec["rev"]))
        self.assertTrue(fin_ok["ok"], fin_ok)


class CompatibilityAndOpsTests(TaskContinuityFixture):
    def test_python310_streaming_hash_and_git_optional_locks_disabled(self):
        src = TOOL.read_text(encoding="utf-8")
        self.assertNotIn("file_digest", src)
        sample = self.repo / "product.txt"
        expected = "sha256:" + hashlib.sha256(sample.read_bytes()).hexdigest()
        self.assertEqual(agy_task.sha256_file(sample), expected)

        # Verify run_git passes GIT_OPTIONAL_LOCKS=0
        seen_envs: list[dict] = []
        real_run = subprocess.run

        def spy_run(*args, **kwargs):
            seen_envs.append(kwargs.get("env") or {})
            return real_run(*args, **kwargs)

        with mock.patch.object(agy_task.subprocess, "run", side_effect=spy_run):
            agy_task.capture_git_state(self.repo)
        self.assertTrue(seen_envs)
        self.assertTrue(all(env.get("GIT_OPTIONAL_LOCKS") == "0" for env in seen_envs))

        # Even if an unrelated .git/index.lock exists, read-only status succeeds
        index_lock = self.repo / ".git/index.lock"
        index_lock.write_text("locked", encoding="utf-8")
        self.addCleanup(lambda: index_lock.unlink(missing_ok=True))
        code, st = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertTrue(st["ok"])

    def test_task_state_directories_created_mode_0700(self):
        sf = self.repo / ".agents/active-commitments.json"
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps({"goal": "Legacy"}), encoding="utf-8")
        _, adopted = self.run_cli("adopt", make_value())
        self.assertTrue(adopted["ok"], adopted)
        (self.repo / "product.txt").write_text("approved\n", encoding="utf-8")
        _, tkt = self.run_cli("prepare", self.guard(adopted["taskId"], adopted["rev"]) | {"check": "accept"})
        self.assertEqual(self.run_check_and_write(tkt), 0)
        _, rec = self.run_cli("record", self.guard(adopted["taskId"], tkt["rev"]) | {"ticketId": tkt["ticketId"]})
        _, fin = self.run_cli("finish", self.guard(adopted["taskId"], rec["rev"]))
        self.assertTrue(fin["ok"], fin)

        priv = self.repo / ".agents/task-state"
        for d in (priv, priv / "legacy-backups", priv / "evidence", priv / "archive"):
            self.assertTrue(d.is_dir(), d)
            self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700, f"expected 0700 for {d}")

    def test_status_list_help_work_on_tty_without_eof(self):
        for verb in ("status", "list", "help", "--help", "-h"):
            master, slave = pty.openpty()
            try:
                proc = subprocess.run(
                    [sys.executable, "-B", str(TOOL), verb],
                    cwd=self.repo,
                    stdin=slave,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=3.0,
                )
            finally:
                os.close(slave)
                os.close(master)
            self.assertEqual(proc.returncode, 0, (verb, proc.stderr, proc.stdout))
            data = json.loads(proc.stdout)
            self.assertTrue(data["ok"], (verb, data))

    def test_held_lock_returns_busy_and_brief_lock_retries_to_success(self):
        _, task = self.run_cli("start", make_value())
        lock_path = self.repo / ".agents/task-state/.lock"
        fd = os.open(str(lock_path), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            t0 = time.monotonic()
            code, res = self.run_cli("progress", self.guard(task["taskId"], task["rev"]) | {"phase": "blocked"}, timeout=5.0)
            elapsed = time.monotonic() - t0
            self.assertEqual(code, 1)
            self.assertEqual(res["code"], "busy")
            self.assertLess(elapsed, 3.0)

            # Release lock shortly after launching so retry succeeds
            release_errors: list[BaseException] = []

            def release_soon():
                try:
                    time.sleep(0.1)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except BaseException as exc:
                    release_errors.append(exc)

            th = threading.Thread(target=release_soon)
            th.start()
            try:
                code2, res2 = self.run_cli("progress", self.guard(task["taskId"], task["rev"]) | {"phase": "retried"}, timeout=5.0)
            finally:
                th.join(timeout=10)
            self.assertFalse(th.is_alive(), "release_soon thread timed out")
            self.assertEqual(release_errors, [], f"release_soon errors: {release_errors}")
            self.assertEqual(code2, 0, res2)
            self.assertTrue(res2["ok"], res2)
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)


if __name__ == "__main__":
    unittest.main()
