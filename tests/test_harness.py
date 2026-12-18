#!/usr/bin/env python3
"""End-to-end tests for codex-harness using a deterministic fake Codex CLI.

Scenarios cover success, model/auth errors, rate limits, timeouts, no changes,
test failures, review rejection/invalid output, resume, PR creation, and batches.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "codex-harness"
STUB = Path(__file__).resolve().parent / "stub_codex.py"
GH_STUB = '''#!/usr/bin/env python3
import json
import os
import sys

path = os.environ.get("STUB_GH_LOG")
if path:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": sys.argv[1:]}) + "\\n")

if sys.argv[1:3] == ["auth", "status"]:
    print("ok")
    sys.exit(0)
if sys.argv[1:3] == ["pr", "create"]:
    print("https://github.com/example/repo/pull/42")
    sys.exit(0)
if sys.argv[1:3] == ["pr", "list"]:
    print("")
    sys.exit(0)
if sys.argv[1:3] == ["issue", "view"]:
    print(json.dumps({"title": "Issue title", "body": "Issue body"}))
    sys.exit(0)
print("stub gh: unsupported", file=sys.stderr)
sys.exit(1)
'''

SIGTERM_GH_STUB = GH_STUB.replace(
    'if sys.argv[1:3] == ["pr", "create"]:\n    print("https://github.com/example/repo/pull/42")\n    sys.exit(0)',
    'if sys.argv[1:3] == ["pr", "create"]:\n    print("https://github.com/example/repo/pull/42")\n    import time\n    time.sleep(30)\n    sys.exit(0)',
)

_UNSET = object()


class HarnessTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="codex-harness-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.runs_root = self.tmp / "runs"
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.codex = self.bin_dir / "codex"
        shutil.copy(STUB, self.codex)
        self.codex.chmod(0o755)
        self.log = self.tmp / "stub.jsonl"
        self.counters = self.tmp / "counters"
        self.task = self.tmp / "task.txt"
        self.task.write_text("Create impl.txt containing exactly ok.\n", encoding="utf-8")
        self._make_repo()
        self.profile = self.tmp / "profile.json"
        self._write_profile()

    def _make_repo(self):
        subprocess.run(["git", "init", "-b", "main", str(self.repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"], check=True)
        test_sh = self.repo / "test.sh"
        test_sh.write_text("#!/usr/bin/env bash\nset -e\ngrep -qx 'ok' impl.txt\n", encoding="utf-8")
        test_sh.chmod(0o755)
        (self.repo / "README.md").write_text("fixture\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "base"], check=True, capture_output=True)

    def _write_profile(self, **overrides):
        cfg = {
            "repo": str(self.repo),
            "runs_root": str(self.runs_root),
            "codex_bin": str(self.codex),
            "model": {
                "preferred": None,
                "provider": "chatgpt",
                "reasoning_effort": "high",
            },
            "run": {
                "max_attempts": 2,
                "attempt_timeout_seconds": 20,
                "max_total_seconds": 120,
                "max_total_tokens": None,
                "max_input_tokens": None,
                "max_cached_input_tokens": None,
                "max_output_tokens": None,
                "max_reasoning_tokens": None,
                "max_rate_limit_retries": 3,
                "review_retries": 1,
            },
            "git": {"base_branch": "main", "branch_prefix": "codex-harness/"},
            "tests": {"cmd": ["bash", "test.sh"], "timeout_seconds": 20, "optional": False},
            "review": {
                "enabled": True,
                "model": None,
                "provider": "chatgpt",
                "reasoning_effort": "high",
                "timeout_seconds": 60,
                "require_approve": True,
                "blocking_severities": ["blocking"],
            },
            "pr": {"enabled": False, "draft": True},
        }
        cfg.update(overrides)
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key].update(value)
        self.profile.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        return cfg

    def _base_env(self, **extra):
        env = os.environ.copy()
        env.update(
            {
                "STUB_LOG": str(self.log),
                "STUB_COUNTER_DIR": str(self.counters),
                "PATH": str(self.bin_dir) + os.pathsep + env.get("PATH", ""),
            }
        )
        env.update({k: str(v) for k, v in extra.items()})
        return env

    def _run(self, extra_args=(), env=None, timeout=120, include_task=True, runs_root=_UNSET):
        cmd = [
            sys.executable,
            str(HARNESS),
            "run",
            "--profile",
            str(self.profile),
        ]
        if include_task:
            cmd += ["--task-file", str(self.task), "--task-id", "t1"]
        if runs_root is _UNSET:
            cmd += ["--runs-root", str(self.runs_root)]
        elif runs_root is not None:
            cmd += ["--runs-root", str(runs_root)]
        cmd += [*extra_args]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=self._base_env(**(env or {})),
        )

    def _payload(self, proc):
        for text in (proc.stdout, proc.stderr):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                continue
        return {}

    def _invocations(self):
        if not self.log.exists():
            return []
        rows = []
        for line in self.log.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return rows

    def _kinds(self, kind):
        return [row for row in self._invocations() if row.get("kind") == kind]

    def _state(self, run_dir):
        return json.loads((Path(run_dir) / "run.json").read_text(encoding="utf-8"))

    def _latest_run_dir(self, payload):
        return Path(payload["run_dir"])

    def _events(self, run_dir, name=None):
        path = Path(run_dir) / "events.jsonl"
        if not path.exists():
            return []
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if name is None or event.get("event") == name:
                rows.append(event)
        return rows

    def _commit_files(self, run_dir):
        state = self._state(run_dir)
        worktree = state.get("worktree")
        if not worktree:
            return []
        proc = subprocess.run(
            ["git", "-C", str(worktree), "show", "--name-only", "--format=", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return [line for line in proc.stdout.splitlines() if line.strip()]

    def _commit_tree(self, run_dir):
        state = self._state(run_dir)
        worktree = state.get("worktree")
        if not worktree:
            return None
        proc = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD^{tree}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return proc.stdout.strip() if proc.returncode == 0 else None


class TestHappyPath(HarnessTestCase):
    def test_success_end_to_end(self):
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "success", "STUB_REVIEW_SCENARIOS": "approve"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "success")
        run_dir = self._latest_run_dir(payload)
        state = self._state(run_dir)
        self.assertEqual(state["model"], "stub-fast")
        self.assertEqual(len(state["attempts"]), 1)
        self.assertEqual(state["attempts"][0]["mode"], "new")
        self.assertTrue(state["thread_ids"])
        self.assertNotEqual(state["impl_thread_ids"][0], state["review_thread_ids"][0])
        self.assertEqual((Path(state["worktree"]) / "impl.txt").read_text().strip(), "ok")
        self.assertNotEqual(state["base_sha"], subprocess.check_output(["git", "-C", state["worktree"], "rev-parse", "HEAD"], text=True).strip())
        self.assertGreater((run_dir / "diff.patch").stat().st_size, 0)

        impl = self._kinds("impl")
        review = self._kinds("review")
        self.assertEqual(len(impl), 1)
        self.assertEqual(len(review), 1)
        self.assertIn("workspace-write", impl[0]["argv"])
        self.assertIn("read-only", review[0]["argv"])
        for row in self._invocations():
            for arg in row["argv"]:
                self.assertNotEqual(arg, "--force")
                self.assertNotEqual(arg, "merge")

    def test_model_resolution_skips_hidden_and_non_api(self):
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "success", "STUB_REVIEW_SCENARIOS": "approve"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        state = self._state(self._latest_run_dir(self._payload(proc)))
        self.assertEqual(state["model"], "stub-fast")

    def test_dry_run_does_not_execute_codex(self):
        out = self.tmp / "dry-run"
        proc = self._run(
            extra_args=["--dry-run", "--out", str(out)],
            env={"STUB_IMPL_SCENARIOS": "success", "STUB_REVIEW_SCENARIOS": "approve"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["model"], "stub-fast")
        self.assertEqual(self._invocations(), [])


class TestFailureModes(HarnessTestCase):
    def test_model_unsupported_aborts_without_retry(self):
        self._write_profile(run={"max_attempts": 3, "attempt_timeout_seconds": 20, "max_total_seconds": 120, "review_retries": 1})
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "model_unsupported", "STUB_REVIEW_SCENARIOS": "approve"})
        self.assertEqual(proc.returncode, 4)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["reason"], "model_unsupported")
        self.assertEqual(payload["attempts"], 1)
        self.assertEqual(len(self._kinds("impl")), 1)

    def test_rate_limited_retries_then_budget_exhausted(self):
        self._write_profile(run={"max_attempts": 2, "attempt_timeout_seconds": 20, "max_total_seconds": 120, "review_retries": 1})
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "rate_limited,rate_limited", "STUB_REVIEW_SCENARIOS": "approve"})
        self.assertEqual(proc.returncode, 5)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "budget_exhausted")
        self.assertEqual(payload["attempts"], 2)
        self.assertEqual(len(self._kinds("impl")), 2)

    def test_rate_limited_retries_succeeds(self):
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "rate_limited,success", "STUB_REVIEW_SCENARIOS": "approve"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["attempts"], 2)

    def test_timeout_is_killed_and_recorded(self):
        self._write_profile(
            run={"max_attempts": 1, "attempt_timeout_seconds": 2, "max_total_seconds": 60, "review_retries": 1}
        )
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "timeout", "STUB_REVIEW_SCENARIOS": "approve"}, timeout=40)
        self.assertEqual(proc.returncode, 2)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "timeout")
        self.assertEqual(payload["attempts"], 1)
        self.assertLess(payload["elapsed_seconds"], 30)

    def test_no_changes_is_a_gate_failure(self):
        self._write_profile(tests={"cmd": ["true"], "timeout_seconds": 20, "optional": False})
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "no_changes", "STUB_REVIEW_SCENARIOS": "approve"})
        self.assertEqual(proc.returncode, 2)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "no_changes")
        run_dir = self._latest_run_dir(payload)
        self.assertEqual((run_dir / "diff.patch").stat().st_size, 0)

    def test_base_branch_advanced_blocks_publish(self):
        self._write_profile(
            tests={
                "cmd": [
                    "bash",
                    "-lc",
                    f"grep -qx ok impl.txt && git -C {self.repo} commit --allow-empty -m 'base advance'",
                ],
                "timeout_seconds": 20,
                "optional": False,
            }
        )
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "success", "STUB_REVIEW_SCENARIOS": "approve"})
        self.assertEqual(proc.returncode, 2, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "base_branch_advanced")
        self.assertIn("moved from", payload["reason"])
        run_dir = self._latest_run_dir(payload)
        state = self._state(run_dir)
        self.assertFalse(state.get("commit_sha"))
        self.assertEqual(state.get("phase"), "reviewed")
        self.assertEqual(subprocess.run(["git", "-C", str(state["worktree"]), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip(), state["base_sha"])


class TestRetriesAndGates(HarnessTestCase):
    def test_test_failure_triggers_fix_attempt(self):
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "test_fail,success", "STUB_REVIEW_SCENARIOS": "approve"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["attempts"], 2)
        run_dir = self._latest_run_dir(payload)
        self.assertIn("exit=1", (run_dir / "tests-attempt-1.log").read_text(encoding="utf-8"))
        self.assertIn("exit=0", (run_dir / "tests-attempt-2.log").read_text(encoding="utf-8"))

    def test_review_rejection_triggers_fix_attempt(self):
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "success,success", "STUB_REVIEW_SCENARIOS": "reject,approve"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["attempts"], 2)
        run_dir = self._latest_run_dir(payload)
        self.assertTrue((run_dir / "codex-review-1-1.jsonl").exists())
        self.assertTrue((run_dir / "codex-review-2-1.jsonl").exists())
        state = self._state(run_dir)
        self.assertIn("approve", state["review_summary"])

    def test_invalid_review_output_retries_review(self):
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "success", "STUB_REVIEW_SCENARIOS": "invalid,approve"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["attempts"], 1)
        run_dir = self._latest_run_dir(payload)
        self.assertTrue((run_dir / "codex-review-1-1.jsonl").exists())
        self.assertTrue((run_dir / "codex-review-1-2.jsonl").exists())
        self.assertEqual(len(self._kinds("impl")), 1)

    def test_regression_runs_after_review_approval(self):
        marker = self.tmp / "regression-ran"
        self._write_profile(
            tests={
                "cmd": ["bash", "test.sh"],
                "timeout_seconds": 20,
                "optional": False,
                "regression_cmd": ["bash", "-lc", f"touch {marker}"],
                "regression_timeout_seconds": 20,
            }
        )
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "success", "STUB_REVIEW_SCENARIOS": "approve"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "success")
        run_dir = self._latest_run_dir(payload)
        events = self._events(run_dir)
        review_indexes = [
            index
            for index, event in enumerate(events)
            if event.get("event") == "review.finished" and event.get("verdict") == "approve"
        ]
        regression_indexes = [
            index
            for index, event in enumerate(events)
            if event.get("event") == "command.started" and event.get("phase") == "regression"
        ]
        self.assertTrue(review_indexes)
        self.assertTrue(regression_indexes)
        self.assertGreater(min(regression_indexes), max(review_indexes))
        self.assertTrue(marker.is_file())

    def test_regression_failure_after_review_triggers_rereview(self):
        self._write_profile(
            run={"max_attempts": 2, "attempt_timeout_seconds": 20, "max_total_seconds": 120, "review_retries": 1},
            tests={
                "cmd": ["bash", "test.sh"],
                "timeout_seconds": 20,
                "optional": False,
                "regression_cmd": ["false"],
                "regression_timeout_seconds": 20,
            },
        )
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "success,success",
                "STUB_REVIEW_SCENARIOS": "approve,approve",
            }
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "regression_failed")
        run_dir = self._latest_run_dir(payload)
        state = self._state(run_dir)
        self.assertFalse(state.get("commit_sha"))
        reviews = [event for event in self._events(run_dir, "review.finished") if event.get("verdict") == "approve"]
        regressions = [
            event
            for event in self._events(run_dir)
            if event.get("event") == "command.finished" and event.get("phase") == "regression"
        ]
        self.assertGreaterEqual(len(reviews), 2)
        self.assertTrue(regressions)


class TestArtifactIntegrity(HarnessTestCase):
    def test_artifact_change_after_review_is_rereviewed_and_committed(self):
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "tamper_once",
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["attempts"], 1)
        run_dir = self._latest_run_dir(payload)
        state = self._state(run_dir)
        reviews = self._events(run_dir, "review.finished")
        self.assertEqual(len(reviews), 2)
        self.assertEqual([event.get("gate_round") for event in reviews], [1, 2])
        self.assertTrue((run_dir / "codex-review-1-1.jsonl").exists())
        self.assertTrue((run_dir / "codex-review-1-g2-1.jsonl").exists())
        self.assertIn("tampered.txt", self._commit_files(run_dir))
        self.assertEqual(state["staged_signature"]["tree"], self._commit_tree(run_dir))

    def test_artifact_change_after_review_reruns_tests_and_blocks_commit(self):
        self._write_profile(
            tests={
                "cmd": ["bash", "-lc", "test ! -e tampered.txt"],
                "timeout_seconds": 20,
                "optional": False,
            }
        )
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve_tamper",
            }
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "tests_failed")
        run_dir = self._latest_run_dir(payload)
        state = self._state(run_dir)
        self.assertFalse(state.get("commit_sha"))
        self.assertFalse(
            any(event.get("verdict") == "approve" and event.get("gate_round") >= 2 for event in self._events(run_dir, "review.finished"))
        )
        self.assertTrue((run_dir / "tampered.txt").exists() or (Path(state["worktree"]) / "tampered.txt").exists())

    def test_worktree_escape_is_not_committed(self):
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "escape",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "success")
        run_dir = self._latest_run_dir(payload)
        state = self._state(run_dir)
        self.assertEqual(self._commit_files(run_dir), ["impl.txt"])
        self.assertNotIn("escaped.txt", (run_dir / "diff.patch").read_text(encoding="utf-8"))
        self.assertTrue((Path(state["worktree"]).parent / "escaped.txt").is_file())
        # The stub wrote outside the worktree, but the harness commit/diff only
        # contains the worktree change. This is commit isolation, not a sandbox
        # guarantee: workspace-write codex can still write outside the worktree.

    def test_artifact_change_after_review_then_reject_blocks_commit(self):
        self._write_profile(
            run={
                "max_attempts": 2,
                "attempt_timeout_seconds": 20,
                "max_total_seconds": 60,
                "review_retries": 1,
            }
        )
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "tamper_then_reject",
            }
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "rejected")
        self.assertIn("implementation attempts exhausted", payload["reason"])
        run_dir = self._latest_run_dir(payload)
        state = self._state(run_dir)
        reviews = self._events(run_dir, "review.finished")
        self.assertTrue(
            any(
                event.get("verdict") == "reject" and event.get("gate_round", 1) >= 2
                for event in reviews
            )
        )
        self.assertNotIn("tampered.txt", self._commit_files(run_dir))
        self.assertFalse(state.get("commit_sha"))


class TestBudgets(HarnessTestCase):
    def test_token_budget_exhausted_stops_before_review(self):
        self._write_profile(
            run={
                "max_attempts": 1,
                "attempt_timeout_seconds": 20,
                "max_total_seconds": 120,
                "review_retries": 1,
                "max_total_tokens": 1000,
            }
        )
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 5, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "budget_exhausted")
        self.assertEqual(payload["attempts"], 1)
        run_dir = self._latest_run_dir(payload)
        self.assertNotIn("impl.txt", self._commit_files(run_dir))

    def test_time_budget_exhausted_is_distinct_from_attempt_timeout(self):
        self._write_profile(
            run={
                "max_attempts": 1,
                "attempt_timeout_seconds": 20,
                "max_total_seconds": 6,
                "review_retries": 1,
            }
        )
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "slow_review",
            },
            timeout=30,
        )
        self.assertEqual(proc.returncode, 5, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "budget_exhausted")
        self.assertEqual(payload["attempts"], 1)
        self.assertLess(payload["elapsed_seconds"], 15)


class TestPermissions(HarnessTestCase):
    def test_run_and_artifact_files_are_private(self):
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        run_dir = self._latest_run_dir(payload)
        self.assertEqual(run_dir.stat().st_mode & 0o777, 0o700)
        prompts = run_dir / "prompts"
        self.assertEqual(prompts.stat().st_mode & 0o777, 0o700)
        for name in ("diff.patch", "run.json", "events.jsonl"):
            mode = (run_dir / name).stat().st_mode & 0o777
            self.assertEqual(mode, 0o600, name)
        impl_prompts = list(prompts.glob("impl-*.txt"))
        self.assertTrue(impl_prompts)
        self.assertEqual(impl_prompts[0].stat().st_mode & 0o777, 0o600)


class TestModelControl(HarnessTestCase):
    def test_reasoning_effort_high_is_passed_and_recorded(self):
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = self._invocations()
        impl_rows = [row for row in rows if row.get("kind") == "impl"]
        review_rows = [row for row in rows if row.get("kind") == "review"]
        self.assertTrue(impl_rows)
        self.assertTrue(review_rows)
        for row in impl_rows + review_rows:
            self.assertIn('model_reasoning_effort="high"', row.get("config", []))
        run_dir = self._latest_run_dir(self._payload(proc))
        preflight = self._events(run_dir, "preflight.ok")[0]
        self.assertEqual(preflight["reasoning_effort"], "high")
        self.assertEqual(preflight["review_reasoning_effort"], "high")

    def test_review_reasoning_effort_can_differ(self):
        self._write_profile(review={"reasoning_effort": "medium"})
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = self._invocations()
        impl_rows = [row for row in rows if row.get("kind") == "impl"]
        review_rows = [row for row in rows if row.get("kind") == "review"]
        self.assertIn('model_reasoning_effort="high"', impl_rows[0]["config"])
        self.assertIn('model_reasoning_effort="medium"', review_rows[0]["config"])

    def test_reasoning_not_supported_aborts(self):
        catalog = self.tmp / "catalog-no-high.json"
        catalog.write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "stub-fast",
                            "description": "Fast coding model",
                            "visibility": "list",
                            "supported_in_api": True,
                            "context_window": 100000,
                            "supported_reasoning_levels": [
                                {"effort": "low"},
                                {"effort": "medium"},
                            ],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        proc = self._run(
            env={
                "STUB_CATALOG": str(catalog),
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 4)
        payload = self._payload(proc)
        self.assertEqual(payload["reason"], "reasoning_not_supported")
        self.assertEqual(self._invocations(), [])

    def test_provider_openai_requires_explicit_opt_in(self):
        self._write_profile(model={"provider": "openai", "reasoning_effort": "high"})
        proc = self._run(
            env={
                "STUB_LOGIN": "Logged in using ChatGPT",
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 4)
        payload = self._payload(proc)
        self.assertEqual(payload["reason"], "provider_mismatch")
        self.assertEqual(self._invocations(), [])

    def test_input_token_budget_per_kind(self):
        self._write_profile(
            run={
                "max_attempts": 3,
                "attempt_timeout_seconds": 20,
                "max_total_seconds": 120,
                "max_input_tokens": 1000,
                "review_retries": 1,
            }
        )
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "test_fail,success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 5, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "budget_exhausted")
        self.assertIn("max_input_tokens exceeded", payload["reason"])
        self.assertEqual(payload["attempts"], 1)

    def test_rate_limit_retry_cap(self):
        self._write_profile(
            run={
                "max_attempts": 5,
                "attempt_timeout_seconds": 20,
                "max_total_seconds": 120,
                "max_rate_limit_retries": 2,
                "review_retries": 1,
            }
        )
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "rate_limited,rate_limited,success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 5, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "budget_exhausted")
        self.assertEqual(payload["reason"], "rate_limit_retries exhausted")
        self.assertEqual(payload["attempts"], 2)

    def _catalog_with_models(self, models):
        path = self.tmp / "catalog.json"
        path.write_text(json.dumps({"models": models}), encoding="utf-8")
        return str(path)

    def test_model_selection_prefers_context_then_priority(self):
        catalog = self._catalog_with_models(
            [
                {
                    "slug": "small-priority-1",
                    "description": "Coding model",
                    "visibility": "list",
                    "supported_in_api": True,
                    "context_window": 272000,
                    "priority": 1,
                    "supported_reasoning_levels": [{"effort": "high"}],
                },
                {
                    "slug": "big-priority-9",
                    "description": "Coding model",
                    "visibility": "list",
                    "supported_in_api": True,
                    "context_window": 500000,
                    "priority": 9,
                    "supported_reasoning_levels": [{"effort": "high"}],
                },
            ]
        )
        proc = self._run(
            env={
                "STUB_CATALOG": catalog,
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        impl_rows = [row for row in self._invocations() if row.get("kind") == "impl"]
        self.assertEqual(impl_rows[0]["model"], "big-priority-9")

    def test_model_selection_tie_uses_lower_priority_number(self):
        catalog = self._catalog_with_models(
            [
                {
                    "slug": "tie-priority-9",
                    "description": "Coding model",
                    "visibility": "list",
                    "supported_in_api": True,
                    "context_window": 500000,
                    "priority": 9,
                    "supported_reasoning_levels": [{"effort": "high"}],
                },
                {
                    "slug": "tie-priority-1",
                    "description": "Coding model",
                    "visibility": "list",
                    "supported_in_api": True,
                    "context_window": 500000,
                    "priority": 1,
                    "supported_reasoning_levels": [{"effort": "high"}],
                },
            ]
        )
        proc = self._run(
            env={
                "STUB_CATALOG": catalog,
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        impl_rows = [row for row in self._invocations() if row.get("kind") == "impl"]
        self.assertEqual(impl_rows[0]["model"], "tie-priority-1")


class TestResumeAndAuth(HarnessTestCase):
    def test_resume_reuses_session_and_model(self):
        self._write_profile(
            run={
                "max_attempts": 3,
                "attempt_timeout_seconds": 20,
                "max_total_seconds": 120,
                "review_retries": 0,
            }
        )
        first = self._run(env={"STUB_IMPL_SCENARIOS": "success", "STUB_REVIEW_SCENARIOS": "invalid"})
        self.assertEqual(first.returncode, 2, first.stderr)
        first_payload = self._payload(first)
        self.assertEqual(first_payload["status"], "review_invalid")
        run_dir = self._latest_run_dir(first_payload)
        first_state = self._state(run_dir)
        self.assertEqual(len(first_state["attempts"]), 1)
        self.assertEqual(first_state["attempts"][0]["thread_id"], first_state["impl_thread_ids"][-1])

        proc = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "resume",
                "--run-dir",
                str(run_dir),
                "--message",
                "also create impl2.txt",
            ],
            capture_output=True,
            text=True,
            timeout=120,
            env=self._base_env(STUB_IMPL_SCENARIOS="success_append", STUB_REVIEW_SCENARIOS="approve"),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["attempts"], 2)
        state = self._state(run_dir)
        self.assertEqual(state["attempts"][1]["mode"], "resume")
        self.assertEqual(state["attempts"][1]["thread_id"], state["attempts"][0]["thread_id"])
        self.assertTrue((Path(state["worktree"]) / "impl2.txt").is_file())

        resumed = [row for row in self._invocations() if row.get("resume")]
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0]["session_id"], state["attempts"][0]["thread_id"])
        self.assertEqual(resumed[0]["model"], "stub-fast")

    def test_resume_with_changed_worktree_branch_is_rejected(self):
        self._write_profile(
            run={
                "max_attempts": 3,
                "attempt_timeout_seconds": 20,
                "max_total_seconds": 120,
                "review_retries": 0,
            }
        )
        first = self._run(env={"STUB_IMPL_SCENARIOS": "success", "STUB_REVIEW_SCENARIOS": "invalid"})
        self.assertEqual(first.returncode, 2, first.stderr)
        run_dir = self._latest_run_dir(self._payload(first))
        state = self._state(run_dir)
        worktree = Path(state["worktree"])
        subprocess.run(["git", "-C", str(worktree), "branch", "-m", "mismatched-branch"], check=True, capture_output=True)
        proc = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "resume",
                "--run-dir",
                str(run_dir),
                "--message",
                "also create impl2.txt",
            ],
            capture_output=True,
            text=True,
            timeout=120,
            env=self._base_env(STUB_IMPL_SCENARIOS="success_append", STUB_REVIEW_SCENARIOS="approve"),
        )
        self.assertEqual(proc.returncode, 4, proc.stderr)
        state = self._state(run_dir)
        self.assertEqual(state.get("reason"), "resume_context_mismatch")
        self.assertIn("branch", json.dumps(state.get("details", {}), ensure_ascii=False))

    def test_api_key_auth_is_blocked_by_default(self):
        proc = self._run(
            env={
                "STUB_LOGIN": "Logged in using OpenAI API key",
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 4)
        payload = self._payload(proc)
        self.assertEqual(payload["reason"], "auth_chatgpt_required")
        self.assertEqual(self._invocations(), [])

    def test_api_key_env_with_chatgpt_is_blocked(self):
        proc = self._run(
            env={
                "STUB_LOGIN": "Logged in using ChatGPT",
                "OPENAI_API_KEY": "***",
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 4)
        payload = self._payload(proc)
        self.assertEqual(payload["reason"], "api_key_env_present")
        self.assertEqual(self._invocations(), [])

    def test_runs_root_inside_repo_is_rejected(self):
        self._write_profile(runs_root=str(self.repo / ".harness-runs"))
        proc = self._run(
            runs_root=None,
            env={
                "STUB_LOGIN": "Logged in using ChatGPT",
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
            },
        )
        self.assertEqual(proc.returncode, 4)
        payload = self._payload(proc)
        self.assertEqual(payload["reason"], "runs_root_inside_repo")
        self.assertEqual(self._invocations(), [])

    def test_same_task_id_sequential_runs_use_unique_branches(self):
        env = {
            "STUB_LOGIN": "Logged in using ChatGPT",
            "STUB_IMPL_SCENARIOS": "success",
            "STUB_REVIEW_SCENARIOS": "approve",
        }
        first = self._run(env=env)
        second = self._run(env=env)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        first_state = self._state(self._latest_run_dir(self._payload(first)))
        second_state = self._state(self._latest_run_dir(self._payload(second)))
        self.assertEqual(first_state["status"], "success")
        self.assertEqual(second_state["status"], "success")
        self.assertNotEqual(first_state["branch"], second_state["branch"])
        self.assertTrue(first_state["branch"].startswith("codex-harness/t1-"))
        self.assertTrue(second_state["branch"].startswith("codex-harness/t1-"))
        self.assertEqual(
            first_state["staged_signature"]["tree"], self._commit_tree(self._latest_run_dir(self._payload(first)))
        )
        self.assertEqual(
            second_state["staged_signature"]["tree"], self._commit_tree(self._latest_run_dir(self._payload(second)))
        )

    def test_resume_requires_chatgpt_when_api_key_present(self):
        self._write_profile(
            run={
                "max_attempts": 3,
                "attempt_timeout_seconds": 20,
                "max_total_seconds": 120,
                "review_retries": 0,
            }
        )
        first = self._run(
            env={
                "STUB_LOGIN": "Logged in using ChatGPT",
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "invalid",
            }
        )
        self.assertEqual(first.returncode, 2, first.stderr)
        self.assertEqual(self._payload(first)["status"], "review_invalid")
        run_dir = self._latest_run_dir(self._payload(first))
        before = len(self._invocations())
        proc = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "resume",
                "--run-dir",
                str(run_dir),
                "--message",
                "also create impl2.txt",
            ],
            capture_output=True,
            text=True,
            timeout=120,
            env=self._base_env(
                STUB_LOGIN="Logged in using ChatGPT",
                OPENAI_API_KEY="***",
                STUB_IMPL_SCENARIOS="success_append",
                STUB_REVIEW_SCENARIOS="approve",
            ),
        )
        self.assertEqual(proc.returncode, 4)
        payload = self._payload(proc)
        self.assertEqual(payload["reason"], "api_key_env_present")
        self.assertEqual(len(self._invocations()), before)


class TestPrAndBatch(HarnessTestCase):
    def test_pr_creation_does_not_merge_or_force(self):
        bare = self.tmp / "remote.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", str(bare)], check=True)
        gh = self.bin_dir / "gh"
        gh.write_text(GH_STUB, encoding="utf-8")
        gh.chmod(0o755)

        self._write_profile(pr={"enabled": True, "draft": True})
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
                "STUB_GH_LOG": str(self.tmp / "gh.jsonl"),
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["pr"]["status"], "created")
        self.assertTrue(payload["pr"]["url"].startswith("https://"))

        gh_log = [json.loads(line) for line in (self.tmp / "gh.jsonl").read_text().splitlines()]
        # The stub logs to STUB_GH_LOG, which the test below sets via env; fall back to stdout check.
        create_calls = [row for row in gh_log if row["argv"][:2] == ["pr", "create"]]
        self.assertTrue(create_calls)
        self.assertIn("--draft", create_calls[0]["argv"])
        for row in gh_log:
            self.assertNotIn("--force", row["argv"])
            self.assertNotIn("merge", row["argv"])

        state = self._state(self._latest_run_dir(payload))
        branches = subprocess.check_output(["git", "--git-dir", str(bare), "branch", "--list"], text=True)
        self.assertIn(state["branch"], branches)

    def test_pr_push_failure_does_not_create_pr(self):
        gh = self.bin_dir / "gh"
        gh.write_text(GH_STUB, encoding="utf-8")
        gh.chmod(0o755)
        self._write_profile(pr={"enabled": True, "draft": True})
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
                "STUB_GH_LOG": str(self.tmp / "gh-fail.jsonl"),
            }
        )
        self.assertEqual(proc.returncode, 6)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "pr_failed")
        self.assertIn("push", payload["reason"])
        gh_log = self.tmp / "gh-fail.jsonl"
        if gh_log.exists():
            rows = [json.loads(line) for line in gh_log.read_text().splitlines()]
            self.assertFalse([row for row in rows if row["argv"][:2] == ["pr", "create"]])

    def test_issue_task_is_used(self):
        gh = self.bin_dir / "gh"
        gh.write_text(GH_STUB, encoding="utf-8")
        gh.chmod(0o755)
        self._write_profile(pr={"enabled": False})
        proc = self._run(
            extra_args=["--issue", "7", "--task-id", "issue-7", "--no-pr"],
            env={"STUB_IMPL_SCENARIOS": "success", "STUB_REVIEW_SCENARIOS": "approve"},
            include_task=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "success")
        state = self._state(self._latest_run_dir(payload))
        self.assertEqual(state["task_source"], "issue:7")
        self.assertIn("Issue title", state["task"])
        self.assertIn("Issue body", state["task"])

    def test_batch_parallel_two_jobs(self):
        jobs = self.tmp / "jobs-parallel.json"
        jobs.write_text(
            json.dumps(
                [
                    {"id": "p1", "task": "Create impl.txt containing ok."},
                    {"id": "p2", "task": "Create impl.txt containing ok."},
                ]
            ),
            encoding="utf-8",
        )
        out = self.tmp / "batch-parallel"
        proc = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "batch",
                "--profile",
                str(self.profile),
                "--jobs",
                str(jobs),
                "--parallel",
                "2",
                "--out",
                str(out),
            ],
            capture_output=True,
            text=True,
            timeout=180,
            env=self._base_env(
                STUB_IMPL_SCENARIOS="success",
                STUB_REVIEW_SCENARIOS="approve",
            ),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        summary = json.loads((out / "batch.json").read_text(encoding="utf-8"))
        self.assertFalse(summary["cancelled"])
        self.assertTrue(all(row["exit_code"] == 0 for row in summary["results"]))
        runs = [path for path in out.iterdir() if (path / "run.json").is_file()]
        self.assertEqual(len(runs), 2)
        for run_dir in runs:
            self.assertEqual(self._state(run_dir)["status"], "success")

    def test_batch_runs_sequential_jobs(self):
        jobs = self.tmp / "jobs.json"
        jobs.write_text(
            json.dumps(
                [
                    {"id": "alpha", "task": "Create impl.txt containing ok."},
                    {"id": "beta", "task": "Create impl.txt containing ok."},
                ]
            ),
            encoding="utf-8",
        )
        out = self.tmp / "batch"
        proc = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "batch",
                "--profile",
                str(self.profile),
                "--jobs",
                str(jobs),
                "--parallel",
                "1",
                "--out",
                str(out),
            ],
            capture_output=True,
            text=True,
            timeout=180,
            env=self._base_env(
                STUB_IMPL_SCENARIOS="success,success",
                STUB_REVIEW_SCENARIOS="approve,approve",
            ),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        summary = json.loads((out / "batch.json").read_text(encoding="utf-8"))
        self.assertFalse(summary["cancelled"])
        self.assertEqual(len(summary["results"]), 2)
        self.assertTrue(all(row["exit_code"] == 0 for row in summary["results"]))
        runs = [path for path in out.iterdir() if (path / "run.json").is_file()]
        self.assertEqual(len(runs), 2)
        for run_dir in runs:
            self.assertEqual(self._state(run_dir)["status"], "success")

    def test_sigterm_during_pr_create_is_resumable(self):
        bare = self.tmp / "remote.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", str(bare)], check=True)
        gh = self.bin_dir / "gh"
        gh.write_text(SIGTERM_GH_STUB, encoding="utf-8")
        gh.chmod(0o755)
        self._write_profile(pr={"enabled": True, "draft": True})
        gh_log = self.tmp / "gh-sigterm.jsonl"
        env = self._base_env(
            STUB_IMPL_SCENARIOS="success",
            STUB_REVIEW_SCENARIOS="approve",
            STUB_GH_LOG=str(gh_log),
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                str(HARNESS),
                "run",
                "--profile",
                str(self.profile),
                "--task-file",
                str(self.task),
                "--task-id",
                "t1",
                "--runs-root",
                str(self.runs_root),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
        )
        deadline = time.time() + 30
        reached = False
        while time.time() < deadline:
            if gh_log.exists():
                rows = [json.loads(line) for line in gh_log.read_text().splitlines() if line.strip()]
                if any(row["argv"][:2] == ["pr", "create"] for row in rows):
                    reached = True
                    break
            time.sleep(0.05)
        self.assertTrue(reached, "gh pr create was not reached")
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 3, out)
        run_dir = next(path for path in self.runs_root.glob("*") if (path / "run.json").exists())
        state = self._state(run_dir)
        self.assertEqual(state["phase"], "commit")
        self.assertTrue(state.get("commit_sha"))
        self.assertTrue(state.get("staged_signature"))
        time.sleep(1.0)
        leftovers = subprocess.run(["pgrep", "-af", str(gh)], capture_output=True, text=True).stdout.strip()
        self.assertEqual(leftovers, "", f"leftover gh process: {leftovers}")

        gh.write_text(GH_STUB, encoding="utf-8")
        gh.chmod(0o755)
        gh_log.write_text("", encoding="utf-8")
        resume = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "resume",
                "--run-dir",
                str(run_dir),
                "--message",
                "finish PR",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        self.assertEqual(resume.returncode, 0, resume.stderr)
        payload = json.loads(resume.stdout)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["attempts"], 1)
        self.assertEqual(payload["pr"]["status"], "created")
        after = self._state(run_dir)
        self.assertEqual(after["phase"], "pr")
        self.assertEqual(after["commit_sha"], state["commit_sha"])
        self.assertEqual(after["pr"]["url"], payload["pr"]["url"])


class TestPhase4CostAndRouting(HarnessTestCase):
    def _two_model_catalog(self):
        path = self.tmp / "two-models.json"
        path.write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "stub-pro",
                            "description": "Flagship coding model",
                            "visibility": "list",
                            "supported_in_api": True,
                            "context_window": 400000,
                            "priority": 1,
                            "supported_reasoning_levels": [
                                {"effort": "low"},
                                {"effort": "medium"},
                                {"effort": "high"},
                                {"effort": "xhigh"},
                            ],
                        },
                        {
                            "slug": "stub-mini",
                            "description": "Fast lightweight coding model",
                            "visibility": "list",
                            "supported_in_api": True,
                            "context_window": 128000,
                            "priority": 5,
                            "supported_reasoning_levels": [
                                {"effort": "low"},
                                {"effort": "medium"},
                                {"effort": "high"},
                            ],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        return str(path)

    def _pricing_file(self):
        path = self.tmp / "pricing.json"
        path.write_text(
            json.dumps(
                {
                    "unit": "credits",
                    "default_rates_per_1m": {
                        "input": 10.0,
                        "cached_input": 1.0,
                        "cache_write_input": 12.5,
                        "output": 40.0,
                        "reasoning_output": 0.0,
                    },
                    "effort_multipliers": {
                        "low": 0.8,
                        "medium": 1.0,
                        "high": 1.2,
                        "xhigh": 1.5,
                    },
                    "models": {
                        "stub-pro": {"multiplier": 1.0},
                        "stub-mini": {"multiplier": 0.25},
                    },
                }
            ),
            encoding="utf-8",
        )
        return str(path)

    def test_usage_summary_and_phase_credit_logging(self):
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "success", "STUB_REVIEW_SCENARIOS": "approve"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = self._payload(proc)
        self.assertIn("cost", payload)
        run_dir = self._latest_run_dir(payload)
        state = self._state(run_dir)
        self.assertEqual(len(state["reviews"]), 1)
        self.assertEqual(state["reviews"][0]["verdict"], "approve")
        self.assertGreater(state["usage_by_phase"]["impl"]["input_tokens"], 0)
        self.assertGreater(state["usage_by_phase"]["review"]["input_tokens"], 0)
        summ = state["usage_summary"]
        self.assertEqual(summ["total_tokens"], 2240)
        self.assertEqual(summ["impl_tokens"], 1120)
        self.assertEqual(summ["review_tokens"], 1120)
        self.assertAlmostEqual(summ["cache_hit_rate"], 0.4, places=3)
        self.assertGreater(summ["total_credits"], 0.0)
        self.assertGreater(summ["cache_saved_credits"], 0.0)
        self.assertEqual(summ["wasted_retry_tokens"], 0)

        for fmt in ("json", "table", "csv"):
            rep = subprocess.run(
                [sys.executable, str(HARNESS), "report", "--run-dir", str(run_dir), "--format", fmt],
                capture_output=True,
                text=True,
                timeout=30,
                env=self._base_env(),
            )
            self.assertEqual(rep.returncode, 0, rep.stderr)
            if fmt == "json":
                rep_data = json.loads(rep.stdout)
                self.assertEqual(rep_data["usage_summary"]["total_tokens"], 2240)
            elif fmt == "table":
                self.assertIn("impl", rep.stdout)
                self.assertIn("review", rep.stdout)
            else:
                self.assertIn("phase,step,model,effort", rep.stdout)

        lst = subprocess.run(
            [sys.executable, str(HARNESS), "list", "--runs-root", str(self.runs_root), "--format", "table"],
            capture_output=True,
            text=True,
            timeout=30,
            env=self._base_env(),
        )
        self.assertEqual(lst.returncode, 0, lst.stderr)
        self.assertIn("2240", lst.stdout)

    def test_max_credits_budget_stops_run(self):
        self._write_profile(
            run={
                "max_attempts": 2,
                "attempt_timeout_seconds": 20,
                "max_total_seconds": 120,
                "max_credits": 0.0001,
                "review_retries": 1,
            }
        )
        proc = self._run(env={"STUB_IMPL_SCENARIOS": "success", "STUB_REVIEW_SCENARIOS": "approve"})
        self.assertEqual(proc.returncode, 5, proc.stderr)
        payload = self._payload(proc)
        self.assertEqual(payload["status"], "budget_exhausted")
        self.assertIn("max_credits exceeded", payload["reason"])
        self.assertNotIn("impl.txt", self._commit_files(self._latest_run_dir(payload)))

    def test_tiered_model_and_effort_escalation_on_retry(self):
        catalog = self._two_model_catalog()
        self._write_profile(
            model={"preferred": "stub-pro", "provider": "chatgpt", "reasoning_effort": "high"},
            review={"enabled": True, "model": "stub-pro", "provider": "chatgpt", "reasoning_effort": "high", "timeout_seconds": 60, "require_approve": True, "blocking_severities": ["blocking"]},
            routing={
                "impl_tiers": [
                    {"model": "stub-mini", "reasoning_effort": "low"},
                    {"model": "stub-pro", "reasoning_effort": "high"},
                ],
                "review_tiers": [
                    {"model": "stub-mini", "reasoning_effort": "low"},
                    {"model": "stub-pro", "reasoning_effort": "medium"},
                ],
                "reuse_session_on_retry": True,
                "reuse_session_same_model_only": True,
            },
        )
        proc = self._run(
            env={
                "STUB_CATALOG": catalog,
                "STUB_IMPL_SCENARIOS": "test_fail,success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        impl_rows = self._kinds("impl")
        rev_rows = self._kinds("review")
        self.assertEqual(len(impl_rows), 2)
        self.assertEqual(impl_rows[0]["model"], "stub-mini")
        self.assertIn('model_reasoning_effort="low"', impl_rows[0]["config"])
        self.assertFalse(impl_rows[0]["resume"])
        self.assertEqual(impl_rows[1]["model"], "stub-pro")
        self.assertIn('model_reasoning_effort="high"', impl_rows[1]["config"])
        # Cross-model escalation must start a fresh session when reuse_session_same_model_only=True.
        self.assertFalse(impl_rows[1]["resume"])
        self.assertEqual(len(rev_rows), 1)
        self.assertEqual(rev_rows[0]["model"], "stub-pro")
        self.assertIn('model_reasoning_effort="medium"', rev_rows[0]["config"])

        state = self._state(self._latest_run_dir(self._payload(proc)))
        self.assertEqual(state["attempts"][0]["tier"], 1)
        self.assertEqual(state["attempts"][1]["tier"], 2)
        self.assertEqual(state["usage_summary"]["wasted_retry_tokens"], 1120)
        self.assertIn("stub-mini@low", state["usage_summary"]["by_model"])
        self.assertIn("stub-pro@high", state["usage_summary"]["by_model"])
        self.assertIn("stub-pro@medium", state["usage_summary"]["by_model"])

    def test_invalid_routing_tier_fails_preflight(self):
        catalog = self._two_model_catalog()
        self._write_profile(
            model={"preferred": "stub-pro", "provider": "chatgpt", "reasoning_effort": "high"},
            routing={
                "impl_tiers": [
                    {"model": "stub-mini", "reasoning_effort": "xhigh"},
                ],
                "review_tiers": [],
                "reuse_session_on_retry": False,
                "reuse_session_same_model_only": True,
            },
        )
        proc = self._run(
            env={
                "STUB_CATALOG": catalog,
                "STUB_IMPL_SCENARIOS": "success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(self._payload(proc)["reason"], "reasoning_not_supported")
        self.assertEqual(self._invocations(), [])

    def test_reuse_session_on_retry_same_model(self):
        self._write_profile(
            routing={
                "impl_tiers": [
                    {"model": None, "reasoning_effort": "low"},
                    {"model": None, "reasoning_effort": "high"},
                ],
                "review_tiers": [],
                "reuse_session_on_retry": True,
                "reuse_session_same_model_only": True,
            }
        )
        proc = self._run(
            env={
                "STUB_IMPL_SCENARIOS": "test_fail,success",
                "STUB_REVIEW_SCENARIOS": "approve",
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        impl_rows = self._kinds("impl")
        self.assertEqual(len(impl_rows), 2)
        self.assertFalse(impl_rows[0]["resume"])
        self.assertTrue(impl_rows[1]["resume"])
        state = self._state(self._latest_run_dir(self._payload(proc)))
        self.assertEqual(state["attempts"][0]["thread_id"], state["attempts"][1]["thread_id"])
        self.assertEqual(state["attempts"][1]["mode"], "resume")

    def test_compare_before_and_after_savings_evaluation(self):
        catalog = self._two_model_catalog()
        pricing = self._pricing_file()
        base_root = self.tmp / "base-runs"
        cand_root = self.tmp / "cand-runs"

        # Baseline: stub-pro@high for impl & review
        self._write_profile(
            model={"preferred": "stub-pro", "provider": "chatgpt", "reasoning_effort": "high"},
            review={"enabled": True, "model": "stub-pro", "provider": "chatgpt", "reasoning_effort": "high", "timeout_seconds": 60, "require_approve": True, "blocking_severities": ["blocking"]},
        )
        b_proc = self._run(
            runs_root=base_root,
            env={"STUB_CATALOG": catalog, "STUB_IMPL_SCENARIOS": "success", "STUB_REVIEW_SCENARIOS": "approve"},
        )
        self.assertEqual(b_proc.returncode, 0, b_proc.stderr)

        # Candidate: stub-mini@low for impl & review via CLI overrides
        c_proc = self._run(
            runs_root=cand_root,
            extra_args=["--model", "stub-mini", "--effort", "low", "--review-model", "stub-mini", "--review-effort", "low"],
            env={"STUB_CATALOG": catalog, "STUB_IMPL_SCENARIOS": "success", "STUB_REVIEW_SCENARIOS": "approve"},
        )
        self.assertEqual(c_proc.returncode, 0, c_proc.stderr)

        cmp_json = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "compare",
                "--baseline",
                str(base_root),
                "--candidate",
                str(cand_root),
                "--pricing",
                pricing,
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=self._base_env(),
        )
        self.assertEqual(cmp_json.returncode, 0, cmp_json.stderr)
        data = json.loads(cmp_json.stdout)
        self.assertTrue(data["delta"]["quality_preserved"])
        self.assertEqual(data["paired_count"], 1)
        # stub-mini (0.25x * 0.8 = 0.20) vs stub-pro (1.0x * 1.2 = 1.20) -> 83.33% credit savings
        self.assertAlmostEqual(data["delta"]["avg_credits_saved_pct"], 83.33, places=1)
        self.assertAlmostEqual(data["delta"]["credits_per_success_saved_pct"], 83.33, places=1)
        self.assertAlmostEqual(data["paired_tasks"][0]["credit_savings_pct"], 83.33, places=1)

        cmp_table = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "compare",
                "--baseline",
                str(base_root),
                "--candidate",
                str(cand_root),
                "--pricing",
                pricing,
                "--format",
                "table",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=self._base_env(),
        )
        self.assertEqual(cmp_table.returncode, 0, cmp_table.stderr)
        self.assertIn("+83.33%", cmp_table.stdout)
        self.assertIn("t1", cmp_table.stdout)


class TestCodexDesktopSessions(HarnessTestCase):
    def _write_jsonl(self, rel_path, records):
        p = self.tmp / "codex_sessions" / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return p

    def _pricing_file(self):
        path = self.tmp / "session-pricing.json"
        path.write_text(
            json.dumps(
                {
                    "unit": "credits",
                    "default_rates_per_1m": {
                        "input": 10.0,
                        "cached_input": 1.0,
                        "cache_write_input": 12.5,
                        "output": 40.0,
                        "reasoning_output": 0.0,
                    },
                    "effort_multipliers": {
                        "low": 0.8,
                        "medium": 1.0,
                        "high": 1.2,
                        "xhigh": 1.5,
                    },
                    "models": {
                        "gpt-pro": {"multiplier": 1.0},
                        "gpt-mini": {"multiplier": 0.25},
                    },
                }
            ),
            encoding="utf-8",
        )
        return str(path)

    def _build_fixture_sessions(self):
        # 1) Main Codex Desktop session with mid-session model/effort switch + duplicate response_id
        self._write_jsonl(
            "2026/12/17/rollout-2026-12-17T10-00-00-s1.jsonl",
            [
                {
                    "timestamp": "2026-12-17T10:00:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": "sess-desktop-before",
                        "timestamp": "2026-12-17T10:00:00Z",
                        "cwd": "/Users/test/proj-alpha",
                        "originator": "Codex Desktop",
                        "source": "vscode",
                        "cli_version": "0.179.0",
                        "model_provider": "openai",
                    },
                },
                {
                    "timestamp": "2026-12-17T10:00:01Z",
                    "type": "turn_context",
                    "payload": {"turn_id": "turn-1", "model": "gpt-pro", "effort": "high"},
                },
                {
                    "timestamp": "2026-12-17T10:00:05Z",
                    "type": "token_usage_record",
                    "payload": {
                        "turn_id": "turn-1",
                        "response_id": "resp-1",
                        "model": "gpt-pro",
                        "usage": {
                            "input_tokens": 10000,
                            "cached_input_tokens": 2000,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 2000,
                            "reasoning_output_tokens": 500,
                        },
                    },
                },
                # Duplicate response_id should be ignored
                {
                    "timestamp": "2026-12-17T10:00:06Z",
                    "type": "token_usage_record",
                    "payload": {
                        "turn_id": "turn-1",
                        "response_id": "resp-1",
                        "model": "gpt-pro",
                        "usage": {
                            "input_tokens": 10000,
                            "cached_input_tokens": 2000,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 2000,
                            "reasoning_output_tokens": 500,
                        },
                    },
                },
                {
                    "timestamp": "2026-12-17T10:01:00Z",
                    "type": "turn_context",
                    "payload": {"turn_id": "turn-2", "model": "gpt-pro", "effort": "high"},
                },
                {
                    "timestamp": "2026-12-17T10:01:10Z",
                    "type": "token_usage_record",
                    "payload": {
                        "turn_id": "turn-2",
                        "response_id": "resp-2",
                        "model": "gpt-pro",
                        "usage": {
                            "input_tokens": 10000,
                            "cached_input_tokens": 4000,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 2000,
                            "reasoning_output_tokens": 500,
                        },
                    },
                },
            ],
        )

        # 2) Subagent session on 2026-12-17
        self._write_jsonl(
            "2026/12/17/rollout-2026-12-17T10-02-00-sub.jsonl",
            [
                {
                    "timestamp": "2026-12-17T10:02:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": "sess-subagent-1",
                        "timestamp": "2026-12-17T10:02:00Z",
                        "cwd": "/Users/test/proj-alpha",
                        "originator": "Codex Desktop",
                        "source": {"subagent": {"thread_spawn": {"parent_thread_id": "sess-desktop-before", "depth": 1}}},
                    },
                },
                {
                    "timestamp": "2026-12-17T10:02:01Z",
                    "type": "turn_context",
                    "payload": {"turn_id": "sub-t1", "model": "gpt-mini", "effort": "low"},
                },
                {
                    "timestamp": "2026-12-17T10:02:05Z",
                    "type": "token_usage_record",
                    "payload": {
                        "turn_id": "sub-t1",
                        "response_id": "sub-r1",
                        "model": "gpt-mini",
                        "usage": {
                            "input_tokens": 4000,
                            "cached_input_tokens": 2000,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 500,
                            "reasoning_output_tokens": 100,
                        },
                    },
                },
            ],
        )

        # 3) Empty guardian session (should be skipped unless --include-empty)
        self._write_jsonl(
            "2026/12/17/rollout-2026-12-17T10-03-00-guardian.jsonl",
            [
                {
                    "timestamp": "2026-12-17T10:03:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": "sess-guardian-empty",
                        "timestamp": "2026-12-17T10:03:00Z",
                        "cwd": "/Users/test/proj-alpha",
                        "originator": "Codex Desktop",
                        "source": {"subagent": {"other": "guardian"}},
                    },
                },
            ],
        )

        # 4) After-optimization session on 2026-12-18 using legacy event_msg token_count fallback
        self._write_jsonl(
            "2026/12/18/rollout-2026-12-18T11-00-00-s2.jsonl",
            [
                {
                    "timestamp": "2026-12-18T11:00:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": "sess-desktop-after",
                        "timestamp": "2026-12-18T11:00:00Z",
                        "cwd": "/Users/test/proj-alpha",
                        "originator": "Codex Desktop",
                        "source": "vscode",
                    },
                },
                {
                    "timestamp": "2026-12-18T11:00:01Z",
                    "type": "turn_context",
                    "payload": {"turn_id": "t-after-1", "model": "gpt-mini", "effort": "low"},
                },
                {
                    "timestamp": "2026-12-18T11:00:05Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 10000,
                                "cached_input_tokens": 8000,
                                "output_tokens": 2000,
                                "reasoning_output_tokens": 200,
                            },
                            "last_token_usage": {
                                "input_tokens": 10000,
                                "cached_input_tokens": 8000,
                                "output_tokens": 2000,
                                "reasoning_output_tokens": 200,
                            },
                        },
                    },
                },
                # Duplicate cumulative snapshot should not double count
                {
                    "timestamp": "2026-12-18T11:00:06Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 10000,
                                "cached_input_tokens": 8000,
                                "output_tokens": 2000,
                                "reasoning_output_tokens": 200,
                            },
                        },
                    },
                },
            ],
        )
        return self.tmp / "codex_sessions"

    def test_sessions_parsing_filtering_and_grouping(self):
        root = self._build_fixture_sessions()
        pricing = self._pricing_file()

        # Default skips empty guardian session -> 3 sessions (2 main + 1 subagent)
        res = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "sessions",
                "--sessions-root",
                str(root),
                "--pricing",
                pricing,
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=self._base_env(),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["summary"]["sessions"], 3)
        self.assertEqual(data["summary"]["subagent_sessions"], 1)
        # s1: 24000, sub: 4500, s2: 12000 -> total 40500
        self.assertEqual(data["summary"]["total_tokens"], 40500)
        self.assertIn("gpt-pro@high", data["summary"]["by_model"])
        self.assertIn("gpt-mini@low", data["summary"]["by_model"])

        # --no-subagents excludes subagent -> 2 sessions
        res_no_sub = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "sessions",
                "--sessions-root",
                str(root),
                "--no-subagents",
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=self._base_env(),
        )
        self.assertEqual(res_no_sub.returncode, 0, res_no_sub.stderr)
        no_sub = json.loads(res_no_sub.stdout)
        self.assertEqual(no_sub["summary"]["sessions"], 2)
        self.assertEqual(no_sub["summary"]["subagent_sessions"], 0)
        sources = {s["session_id"]: s["usage_source"] for s in no_sub["sessions"]}
        self.assertEqual(sources["sess-desktop-before"], "token_usage_record")
        self.assertEqual(sources["sess-desktop-after"], "token_count")

        # --include-empty includes guardian -> 4 sessions
        res_inc = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "sessions",
                "--sessions-root",
                str(root),
                "--include-empty",
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=self._base_env(),
        )
        self.assertEqual(res_inc.returncode, 0, res_inc.stderr)
        self.assertEqual(json.loads(res_inc.stdout)["summary"]["sessions"], 4)

        # --group-by model table & csv
        for group_by in ("model", "day", "originator"):
            tbl = subprocess.run(
                [
                    sys.executable,
                    str(HARNESS),
                    "sessions",
                    "--sessions-root",
                    str(root),
                    "--group-by",
                    group_by,
                    "--format",
                    "table",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                env=self._base_env(),
            )
            self.assertEqual(tbl.returncode, 0, tbl.stderr)
            self.assertIn("40500", tbl.stdout)

    def test_compare_sessions_date_window_and_model_ab(self):
        root = self._build_fixture_sessions()
        pricing = self._pricing_file()

        cmp_res = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "compare-sessions",
                "--sessions-root",
                str(root),
                "--no-subagents",
                "--baseline-until",
                "2026-12-17",
                "--candidate-since",
                "2026-12-18",
                "--baseline-label",
                "before-pro",
                "--candidate-label",
                "after-mini",
                "--pricing",
                pricing,
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=self._base_env(),
        )
        self.assertEqual(cmp_res.returncode, 0, cmp_res.stderr)
        data = json.loads(cmp_res.stdout)
        self.assertEqual(data["baseline"]["sessions"], 1)
        self.assertEqual(data["candidate"]["sessions"], 1)
        # Baseline: 2 turns, 24000 tok (12000/turn); Candidate: 1 turn, 12000 tok (12000/turn)
        self.assertAlmostEqual(data["delta"]["avg_tokens_per_session_saved_pct"], 50.0, places=1)
        self.assertGreater(data["delta"]["avg_credits_per_turn_saved_pct"], 80.0)
        self.assertGreater(data["delta"]["cache_hit_rate_pp"], 40.0)

        # Table output check
        cmp_tbl = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "compare-sessions",
                "--sessions-root",
                str(root),
                "--no-subagents",
                "--baseline-model",
                "gpt-pro",
                "--candidate-model",
                "gpt-mini",
                "--pricing",
                pricing,
                "--format",
                "table",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=self._base_env(),
        )
        self.assertEqual(cmp_tbl.returncode, 0, cmp_tbl.stderr)
        self.assertIn("avg_credits/turn", cmp_tbl.stdout)


if __name__ == "__main__":
    unittest.main()