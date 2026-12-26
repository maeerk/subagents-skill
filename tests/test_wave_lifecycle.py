import json
import os
import pathlib
import stat
import subprocess
import tempfile
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "subagents" / "scripts"
WAVE_LAUNCH = SCRIPTS_DIR / "wave-launch"
WAVE_STATUS = SCRIPTS_DIR / "wave-status"
WAVE_LIFECYCLE = SCRIPTS_DIR / "wave-lifecycle"


def run(cmd, env, **kwargs):
    return subprocess.run(cmd, env=env, capture_output=True, text=True, **kwargs)


def chmodx(path):
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class TestWaveLifecycleHelper(unittest.TestCase):
    def test_acquire_contention_is_clean_json_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            first = run([str(WAVE_LIFECYCLE), "acquire", "--stage-dir", tmp, "--tag", "lane", "--engine", "claude", "--rid", "r-1"], env)
            self.assertEqual(first.returncode, 0, first.stderr)
            second = run([str(WAVE_LIFECYCLE), "acquire", "--stage-dir", tmp, "--tag", "lane", "--engine", "claude", "--rid", "r-2"], env)
            self.assertNotEqual(second.returncode, 0)
            self.assertNotIn("Traceback", second.stderr + second.stdout)
            payload = json.loads(second.stdout)
            self.assertFalse(payload["acquired"])
            self.assertIn("active-or-unknown", payload["reason"])

    def test_prepared_retry_reuses_write_ahead_rid(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            first = run([str(WAVE_LIFECYCLE), "acquire", "--stage-dir", tmp, "--tag", "lane", "--engine", "claude", "--rid", "r-original"], env)
            self.assertEqual(first.returncode, 0, first.stderr)
            # Simulate a supervisor crash before closeout/runner PIDs were recorded: stale prepared.
            journal = pathlib.Path(tmp) / "subagent-lane.lock" / "journal.json"
            data = json.loads(journal.read_text())
            data["updatedAtUnix"] = time.time() - 60
            journal.write_text(json.dumps(data))
            second = run([str(WAVE_LIFECYCLE), "acquire", "--stage-dir", tmp, "--tag", "lane", "--engine", "claude", "--rid", "r-new"], env)
            self.assertEqual(second.returncode, 0, second.stderr)
            payload = json.loads(second.stdout)
            self.assertEqual(payload["rid"], "r-original")
            self.assertTrue(payload["reusedRid"])

            # A caller that owns externally allocated ids (telemetry mode) can explicitly
            # choose a fresh id instead; the prepared journal never reached a provider.
            active = run([str(WAVE_LIFECYCLE), "acquire", "--stage-dir", tmp, "--tag", "lane", "--engine", "claude", "--rid", "r-fresh", "--no-reuse"], env)
            self.assertNotEqual(active.returncode, 0, "the live prepared retry must still exclude competitors")
            cur = json.loads(journal.read_text())
            cur["updatedAtUnix"] = time.time() - 60
            journal.write_text(json.dumps(cur))
            third = run([str(WAVE_LIFECYCLE), "acquire", "--stage-dir", tmp, "--tag", "lane", "--engine", "claude", "--rid", "r-fresh", "--no-reuse"], env)
            self.assertEqual(third.returncode, 0, third.stdout + third.stderr)
            third_payload = json.loads(third.stdout)
            self.assertEqual(third_payload["rid"], "r-fresh")
            self.assertFalse(third_payload["reusedRid"])


    def test_concurrent_stale_reclamation_has_single_winner(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            first = run([str(WAVE_LIFECYCLE), "acquire", "--stage-dir", tmp, "--tag", "lane", "--engine", "claude", "--rid", "r-original"], env)
            self.assertEqual(first.returncode, 0, first.stderr)
            journal = pathlib.Path(tmp) / "subagent-lane.lock" / "journal.json"
            data = json.loads(journal.read_text())
            data["updatedAtUnix"] = time.time() - 60
            journal.write_text(json.dumps(data))
            cmd = [str(WAVE_LIFECYCLE), "acquire", "--stage-dir", tmp, "--tag", "lane", "--engine", "claude", "--rid", "r-new"]
            procs = [subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(8)]
            results = [p.communicate(timeout=10) + (p.returncode,) for p in procs]
            winners = [out for out, err, rc in results if rc == 0]
            self.assertEqual(len(winners), 1, results)
            payload = json.loads(winners[0])
            self.assertTrue(payload["acquired"])
            self.assertEqual(payload["rid"], "r-original")

    def test_capy_nonterminal_dead_observer_remains_uncertain(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            acq = run([str(WAVE_LIFECYCLE), "acquire", "--stage-dir", tmp, "--tag", "lane", "--engine", "capy", "--rid", "r-1"], env)
            self.assertEqual(acq.returncode, 0, acq.stderr)
            rec = run([str(WAVE_LIFECYCLE), "record", "--stage-dir", tmp, "--tag", "lane", "--engine", "capy", "--rid", "r-1", "--state", "running", "--closeout-pid", "999999", "--runner-pid", "999998"], env)
            self.assertEqual(rec.returncode, 0, rec.stderr)
            insp = run([str(WAVE_LIFECYCLE), "inspect", "--stage-dir", tmp, "--tag", "lane", "--engine", "capy"], env)
            payload = json.loads(insp.stdout)
            self.assertTrue(payload["active"])
            self.assertTrue(payload["unknown"])
            self.assertTrue(payload["remoteUnknown"])


class TestWaveLaunchLifecycle(unittest.TestCase):
    def _fixture(self, tmp):
        tmp_path = pathlib.Path(tmp)
        stage_dir = tmp_path / "stage"
        runner_dir = tmp_path / "runners"
        wt_dir = tmp_path / "wt"
        for d in (stage_dir, runner_dir, wt_dir):
            d.mkdir()
        brief = tmp_path / "brief.md"
        brief.write_text("test brief\n", encoding="utf-8")
        env = os.environ.copy()
        env["SUBAGENTS_STAGE_DIR"] = str(stage_dir)
        env["SUBAGENTS_RUNNER_DIR"] = str(runner_dir)
        env["WAVE_INDEX"] = str(stage_dir / "index.tsv")
        return tmp_path, stage_dir, runner_dir, wt_dir, brief, env

    def _counting_runner(self, path, count_file, release=None):
        wait = "true" if not release else f'for _ in {{1..400}}; do [[ -e "{release}" ]] && break; sleep 0.05; done'
        path.write_text(f'''#!/usr/bin/env bash
set -euo pipefail
export_path=""
for arg in "$@"; do case "$arg" in --export=*) export_path="${{arg#--export=}}";; esac; done
echo x >>{count_file}
{wait}
printf '{{"sessionId":"s","stopReason":"end_turn","isError":false,"text":"ok"}}\\n' >"$export_path"
''', encoding="utf-8")
        chmodx(path)

    def test_duplicate_active_launch_refused_and_closeout_non_reentrant(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path, stage_dir, runner_dir, wt_dir, brief, env = self._fixture(tmp)
            count_file = tmp_path / "count"
            release = tmp_path / "release"
            self._counting_runner(runner_dir / "claude-runner.sh", count_file, release=release)
            base = [str(WAVE_LAUNCH), "--no-telemetry", "--engine", "claude", "--model", "haiku",
                    "--worktree", str(wt_dir), "--tag", "lane", "--brief", str(brief), "--permission", "auto"]
            first = run(base, env)
            self.assertEqual(first.returncode, 0, first.stderr)
            second = run(base, env)
            self.assertEqual(second.returncode, 2)
            self.assertIn("refusing duplicate dispatch", second.stderr)
            closeouts = list(stage_dir.glob("subagent-lane-*.closeout.sh"))
            self.assertEqual(len(closeouts), 1)
            journal = stage_dir / "subagent-lane.lock" / "journal.json"
            deadline = time.time() + 5
            while time.time() < deadline:
                try:
                    if json.loads(journal.read_text()).get("state") == "running":
                        break
                except Exception:
                    pass
                time.sleep(0.05)
            self.assertEqual(json.loads(journal.read_text()).get("state"), "running")
            deadline = time.time() + 5
            while time.time() < deadline and not count_file.exists():
                time.sleep(0.05)
            self.assertTrue(count_file.exists(), "first worker never started")
            concurrent_closeout = run([str(closeouts[0])], env)
            self.assertEqual(concurrent_closeout.returncode, 0)
            time.sleep(0.1)
            self.assertEqual(count_file.read_text().count("x"), 1, "re-running an active closeout must not spawn a second worker")
            release.touch()
            done = run([str(WAVE_STATUS), "--wait-all", "lane", "--poll-interval", "0.05", "--json"], env, timeout=30)
            self.assertEqual(done.returncode, 0, done.stderr)
            lane = json.loads(done.stdout)["lanes"][0]
            self.assertEqual(lane["state"], "done")
            self.assertEqual(lane["cancellation"], "not_requested")
            self.assertEqual(lane["executionState"], "stopped")
            self.assertEqual(count_file.read_text().count("x"), 1)
            closeout = pathlib.Path(lane["donePath"].replace(".done", ".closeout.sh"))
            again = run([str(closeout)], env)
            self.assertEqual(again.returncode, 0)
            time.sleep(0.1)
            self.assertEqual(count_file.read_text().count("x"), 1, "re-running terminal closeout must not respawn the worker")
            self.assertFalse((stage_dir / "subagent-lane.lock").exists(), "completed owner released its lock")

    def test_explicit_security_required_and_ambiguity_rejected_before_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, stage_dir, runner_dir, wt_dir, brief, env = self._fixture(tmp)
            count_file = pathlib.Path(tmp) / "count"
            self._counting_runner(runner_dir / "claude-runner.sh", count_file)
            base = [str(WAVE_LAUNCH), "--no-telemetry", "--engine", "claude", "--model", "haiku",
                    "--worktree", str(wt_dir), "--tag", "lane", "--brief", str(brief)]
            missing = run(base, env)
            self.assertEqual(missing.returncode, 2)
            self.assertIn("missing explicit security configuration", missing.stderr)
            ambiguous = run(base + ["--permission", "auto", "--security-profile", "read-only"], env)
            self.assertEqual(ambiguous.returncode, 2)
            self.assertIn("ambiguous security configuration", ambiguous.stderr)
            self.assertFalse(count_file.exists())
            self.assertFalse(list(stage_dir.glob("*.closeout.sh")))

    def test_unsupported_normalized_profile_fails_before_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, stage_dir, runner_dir, wt_dir, brief, env = self._fixture(tmp)
            count_file = pathlib.Path(tmp) / "count"
            self._counting_runner(runner_dir / "capy-runner.sh", count_file)
            proc = run([str(WAVE_LAUNCH), "--no-telemetry", "--engine", "capy", "--model", "particle/particle-1",
                        "--worktree", str(wt_dir), "--tag", "lane", "--brief", str(brief), "--security-profile", "read-only"], env)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("security preflight failed", proc.stderr)
            self.assertFalse(count_file.exists())
            self.assertFalse(list(stage_dir.glob("*.closeout.sh")))

    def test_timeout_records_cancellation_confirmation_in_sentinel_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, stage_dir, runner_dir, wt_dir, brief, env = self._fixture(tmp)
            runner = runner_dir / "claude-runner.sh"
            runner.write_text('''#!/usr/bin/env python3
import json
import os
import signal
import sys
import time

export_path = ""
for arg in sys.argv[1:]:
    if arg.startswith("--export="):
        export_path = arg.split("=", 1)[1]


def on_term(signum, frame):
    with open(export_path, "w", encoding="utf-8") as f:
        json.dump({"sessionId": "s", "stopReason": "cancelled", "isError": True, "text": "", "interrupted": True}, f)
    os._exit(143)


signal.signal(signal.SIGTERM, on_term)
time.sleep(10)
''', encoding="utf-8")
            chmodx(runner)
            launch = run([str(WAVE_LAUNCH), "--no-telemetry", "--engine", "claude", "--model", "haiku",
                          "--worktree", str(wt_dir), "--tag", "lane-timeout", "--brief", str(brief),
                          "--permission", "auto", "--timeout", "1"], env)
            self.assertEqual(launch.returncode, 0, launch.stderr)
            waited = run([str(WAVE_STATUS), "--wait-all", "lane-timeout", "--poll-interval", "0.05", "--json"], env, timeout=20)
            self.assertEqual(waited.returncode, 0, waited.stderr)
            lane = json.loads(waited.stdout)["lanes"][0]
            self.assertEqual(lane["state"], "done")
            self.assertTrue(lane["timeoutHit"])
            self.assertEqual(lane["cancellation"], "cancellation_confirmed", lane)
            self.assertEqual(lane["executionState"], "stopped")
            self.assertEqual(lane["termination"]["cancellation"], "cancellation_confirmed")
            self.assertEqual(lane["termination"]["execution"], "stopped")
            self.assertEqual(lane["termination"]["executionScope"], "local")
            self.assertTrue(lane["termination"]["localObserverExited"])
            sentinel = pathlib.Path(lane["donePath"]).read_text()
            self.assertIn("cancellation=cancellation_confirmed\n", sentinel)
            self.assertIn("execution_state=stopped\n", sentinel)
            self.assertIn("execution_scope=local\n", sentinel)
            self.assertIn("local_observer_exited=yes\n", sentinel)

    def test_status_distinguishes_orphaned_dead_and_stale_journals(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage_dir = pathlib.Path(tmp)
            env = os.environ.copy()
            env["SUBAGENTS_STAGE_DIR"] = tmp

            def write_lane(tag, journal):
                meta = {"rid": "r-1", "tag": tag, "engine": "claude", "model": "m", "startedAtUnix": time.time(),
                        "export": "", "report": "", "log": "", "done": str(stage_dir / f"subagent-{tag}-r-1.done")}
                (stage_dir / f"subagent-{tag}.meta.json").write_text(json.dumps(meta))
                lock = stage_dir / f"subagent-{tag}.lock"
                lock.mkdir()
                journal.setdefault("updatedAtUnix", time.time())
                (lock / "journal.json").write_text(json.dumps(journal))

            write_lane("lane-orphan", {"rid": "r-1", "state": "running", "closeoutPid": 999999, "runnerPid": os.getpid()})
            write_lane("lane-dead", {"rid": "r-1", "state": "running", "closeoutPid": 999999, "runnerPid": 999998})
            write_lane("lane-stale", {"rid": "r-1", "state": "completed", "closeoutPid": 999999, "runnerPid": 999998})
            out = run([str(WAVE_STATUS), "lane-orphan", "lane-dead", "lane-stale", "--json"], env)
            self.assertEqual(out.returncode, 0, out.stderr)
            states = {l["tag"]: l["state"] for l in json.loads(out.stdout)["lanes"]}
            self.assertEqual(states["lane-orphan"], "orphaned")
            self.assertEqual(states["lane-dead"], "dead")
            self.assertEqual(states["lane-stale"], "stale")


def bash_is_old(path="/bin/bash"):
    try:
        out = subprocess.run([path, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True, timeout=10)
        return int(out.stdout.strip()) < 4
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


class TestLaunchFlags(unittest.TestCase):
    _fixture = TestWaveLaunchLifecycle._fixture
    _counting_runner = TestWaveLaunchLifecycle._counting_runner

    def _launch(self, tag, engine, wt_dir, brief, *extra):
        return [str(WAVE_LAUNCH), "--no-telemetry", "--engine", engine, "--model", "m",
                "--worktree", str(wt_dir), "--tag", tag, "--brief", str(brief), *extra]

    def test_execution_limit_is_never_dropped_and_empty_values_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, stage_dir, runner_dir, wt_dir, brief, env = self._fixture(tmp)
            self._counting_runner(runner_dir / "claude-runner.sh", pathlib.Path(tmp) / "count")
            for extra, message in (
                (["--permission", "dangerous", "--security-execution", "none"], "requires --security-profile"),
                (["--permission", "auto", "--security-profile", ""], "non-empty"),
                (["--permission", "auto", "--security-json", ""], "non-empty"),
                (["--security-profile", "read-only", "--security-execution", ""], "non-empty"),
            ):
                with self.subTest(extra=extra):
                    proc = run(self._launch("lane", "claude", wt_dir, brief, *extra), env)
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertIn(message, proc.stderr)
            self.assertFalse(list(stage_dir.glob("*.closeout.sh")))

    def test_preflight_says_why_a_profile_is_unsupported(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, runner_dir, wt_dir, brief, env = self._fixture(tmp)
            self._counting_runner(runner_dir / "capy-runner.sh", pathlib.Path(tmp) / "count")
            proc = run(self._launch("lane", "capy", wt_dir, brief, "--security-profile", "read-only"), env)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("full user filesystem access", proc.stderr)

    @unittest.skipUnless(bash_is_old(), "needs a pre-4.0 /bin/bash (macOS)")
    def test_launch_works_with_the_system_bash(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, runner_dir, wt_dir, brief, env = self._fixture(tmp)
            env["PATH"] = "/bin:" + env["PATH"]
            self._counting_runner(runner_dir / "claude-runner.sh", pathlib.Path(tmp) / "count")
            proc = run(self._launch("lane", "claude", wt_dir, brief, "--permission", "auto"), env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            done = run([str(WAVE_STATUS), "--wait-all", "lane", "--poll-interval", "0.05"], env, timeout=30)
            self.assertIn("rc=0", done.stdout)


class TestCapyRemoteHonesty(unittest.TestCase):
    _fixture = TestWaveLaunchLifecycle._fixture
    _counting_runner = TestWaveLaunchLifecycle._counting_runner

    def _run_capy(self, tmp, body, tag="lane"):
        tmp_path, stage_dir, runner_dir, wt_dir, brief, env = self._fixture(tmp)
        runner = runner_dir / "capy-runner.sh"
        runner.write_text('''#!/usr/bin/env bash
set -eu
for arg in "$@"; do case "$arg" in --export=*) export_path="${arg#--export=}";; esac; done
''' + body + "\n", encoding="utf-8")
        chmodx(runner)
        base = [str(WAVE_LAUNCH), "--no-telemetry", "--engine", "capy", "--model", "m",
                "--worktree", str(wt_dir), "--tag", tag, "--brief", str(brief), "--permission", "auto"]
        launch = run(base, env)
        self.assertEqual(launch.returncode, 0, launch.stderr)
        waited = run([str(WAVE_STATUS), "--wait-all", tag, "--poll-interval", "0.05", "--json"], env, timeout=30)
        lane = json.loads(waited.stdout)["lanes"][0]
        lock = stage_dir / f"subagent-{tag}.lock"
        # the closeout writes the sentinel just before it releases or keeps the lock
        deadline = time.time() + 10
        while time.time() < deadline and lock.exists() and lane["executionState"] == "stopped":
            time.sleep(0.05)
        return lane, lock, base, env

    def test_unclear_failure_keeps_the_lock_and_refuses_a_relaunch(self):
        with tempfile.TemporaryDirectory() as tmp:
            lane, lock, base, env = self._run_capy(tmp, 'touch "$export_path.dispatched"; exit 1')
            self.assertEqual(lane["executionState"], "unknown", lane)
            time.sleep(0.5)
            self.assertTrue(lock.exists())
            for engine in ("capy", "claude"):
                again = [engine if a == "capy" else a for a in base]
                pathlib.Path(env["SUBAGENTS_RUNNER_DIR"], "claude-runner.sh").write_text("#!/bin/sh\n")
                chmodx(pathlib.Path(env["SUBAGENTS_RUNNER_DIR"], "claude-runner.sh"))
                second = run(again, env)
                with self.subTest(engine=engine):
                    self.assertEqual(second.returncode, 2, second.stdout)
                    self.assertIn("release --stage-dir", second.stderr)

    def test_failure_before_dispatch_releases_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            lane, lock, _, _ = self._run_capy(tmp, "exit 2")
            self.assertEqual(lane["executionState"], "stopped", lane)
            self.assertFalse(lock.exists())

    def test_finished_thread_releases_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = '''touch "$export_path.dispatched"
printf '{"isError":false,"text":"ok","provider_meta":{"status":"idle"}}\\n' >"$export_path"'''
            lane, lock, _, _ = self._run_capy(tmp, body)
            self.assertEqual(lane["executionState"], "stopped", lane)
            self.assertFalse(lock.exists())

    def test_waiting_on_a_dead_observer_exits_3_not_unknown_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = pathlib.Path(tmp)
            env = os.environ.copy()
            env["SUBAGENTS_STAGE_DIR"] = tmp
            meta = {"rid": "r-1", "tag": "lane", "engine": "capy", "model": "m", "startedAtUnix": time.time(),
                    "export": "", "report": "", "log": "", "done": str(stage / "subagent-lane-r-1.done")}
            (stage / "subagent-lane.meta.json").write_text(json.dumps(meta))
            lock = stage / "subagent-lane.lock"
            lock.mkdir()
            (lock / "journal.json").write_text(json.dumps(
                {"rid": "r-1", "engine": "capy", "state": "running", "closeoutPid": 999999,
                 "runnerPid": 999998, "updatedAtUnix": time.time() - 60}))
            for mode in ("--wait-all", "--wait-any"):
                with self.subTest(mode=mode):
                    proc = run([str(WAVE_STATUS), mode, "lane", "--poll-interval", "0.05"], env, timeout=15)
                    self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
                    self.assertIn("remote state unknown", proc.stderr)


if __name__ == "__main__":
    unittest.main()
