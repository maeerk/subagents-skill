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


def _write_fake_runner(path: pathlib.Path, sleep_s: float = 0, exit_code: int = 0, text: str = "ok", release=None):
    """release: finish only once this file exists (bounded, so a failed test leaves no orphan)."""
    pause = f"sleep {sleep_s}"
    if release:
        pause = f'for _ in {{1..600}}; do [[ -e "{release}" ]] && break; sleep 0.05; done'
    script = f"""#!/usr/bin/env bash
set -euo pipefail
export_path=""
for arg in "$@"; do
  case "$arg" in
    --export=*) export_path="${{arg#--export=}}" ;;
  esac
done
{pause}
if [[ -n "$export_path" && "{exit_code}" == "0" ]]; then
  printf '{{"sessionId":"s-1","stopReason":"end_turn","isError":false,"text":"%s"}}\\n' {json.dumps(text)} >"$export_path"
fi
exit {exit_code}
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class TestWaveSupervision(unittest.TestCase):
    def test_wait_any_returns_first_finisher_and_wait_all_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            stage_dir = tmp_path / "stage"
            runner_dir = tmp_path / "runners"
            wt_dir = tmp_path / "wt"
            stage_dir.mkdir()
            runner_dir.mkdir()
            wt_dir.mkdir()
            brief = tmp_path / "brief.md"
            brief.write_text("test brief\n", encoding="utf-8")

            _write_fake_runner(runner_dir / "claude-runner.sh", sleep_s=0.15, exit_code=0, text="fast report")
            _write_fake_runner(runner_dir / "codex-runner.sh", release=tmp_path / "release", text="slow report")

            env = os.environ.copy()
            env["SUBAGENTS_STAGE_DIR"] = str(stage_dir)
            env["SUBAGENTS_RUNNER_DIR"] = str(runner_dir)
            env["WAVE_INDEX"] = str(stage_dir / "subagent-wave-index.tsv")

            subprocess.run(
                [str(WAVE_LAUNCH), "--no-telemetry", "--engine", "claude", "--model", "haiku",
                 "--worktree", str(wt_dir), "--tag", "lane-fast", "--brief", str(brief), "--permission", "auto"],
                env=env, check=True, capture_output=True, text=True,
            )
            subprocess.run(
                [str(WAVE_LAUNCH), "--no-telemetry", "--engine", "codex", "--model", "gpt-6-luna",
                 "--worktree", str(wt_dir), "--tag", "lane-slow", "--brief", str(brief), "--permission", "auto"],
                env=env, check=True, capture_output=True, text=True,
            )

            wait_any = subprocess.run(
                [str(WAVE_LAUNCH), "--wait-any", "lane-fast", "lane-slow", "--poll-interval", "0.05"],
                env=env, check=True, capture_output=True, text=True, timeout=30,
            )
            self.assertFalse(list(stage_dir.glob("subagent-lane-slow-*.done")), "wait-any should return before slow lane finishes")
            self.assertIn("tag=lane-fast", wait_any.stdout)
            self.assertIn("rc=0", wait_any.stdout)
            self.assertIn(str(stage_dir / "subagent-lane-fast.report.md"), wait_any.stdout)
            self.assertIn("state=done", wait_any.stdout)

            (tmp_path / "release").touch()
            wait_all = subprocess.run(
                [str(WAVE_LAUNCH), "--wait-all", "lane-fast", "lane-slow", "--poll-interval", "0.05", "--json"],
                env=env, check=True, capture_output=True, text=True, timeout=30,
            )
            payload = json.loads(wait_all.stdout)
            states = {lane["tag"]: lane for lane in payload["lanes"]}
            self.assertEqual(states["lane-fast"]["state"], "done")
            self.assertEqual(states["lane-slow"]["state"], "done")
            self.assertEqual(states["lane-fast"]["closeout"], "standalone")
            self.assertEqual(states["lane-slow"]["closeout"], "standalone")

            # Verify .done sentinel format stayed untouched.
            done_text = pathlib.Path(states["lane-fast"]["donePath"]).read_text(encoding="utf-8")
            self.assertIn("closeout=standalone\n", done_text)
            self.assertIn("quota_refused=no\n", done_text)
            self.assertIn("report_source=final-answer\n", done_text)

    def test_stall_detection_flags_only_without_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage_dir = pathlib.Path(tmp)
            env = os.environ.copy()
            env["SUBAGENTS_STAGE_DIR"] = str(stage_dir)
            env["WAVE_INDEX"] = str(stage_dir / "subagent-wave-index.tsv")

            export_file = stage_dir / "subagent-lane-stuck-r-1.export.json"
            log_file = stage_dir / "subagent-lane-stuck-r-1.runner.log"
            done_file = stage_dir / "subagent-lane-stuck-r-1.done"
            report_file = stage_dir / "subagent-lane-stuck.report.md"
            log_file.write_text("", encoding="utf-8")

            old_ts = time.time() - 660  # 11 minutes ago
            os.utime(log_file, (old_ts, old_ts))
            meta = {
                "rid": "r-1",
                "tag": "lane-stuck",
                "engine": "codex",
                "model": "gpt-6-luna",
                "effort": "medium",
                "permission": "auto",
                "worktree": str(stage_dir),
                "startedAtUnix": old_ts,
                "export": str(export_file),
                "report": str(report_file),
                "log": str(log_file),
                "done": str(done_file),
            }
            (stage_dir / "subagent-lane-stuck.meta.json").write_text(json.dumps(meta), encoding="utf-8")

            out = subprocess.run(
                [str(WAVE_STATUS), "lane-stuck", "--stall-minutes", "10"],
                env=env, check=True, capture_output=True, text=True,
            )
            self.assertIn("state=stalled", out.stdout)
            self.assertIn("stalled=yes", out.stdout)
            self.assertFalse(pathlib.Path(str(export_file) + ".cancel").exists())

            out_json = subprocess.run(
                [str(WAVE_STATUS), "lane-stuck", "--stall-minutes", "10", "--json"],
                env=env, check=True, capture_output=True, text=True,
            )
            data = json.loads(out_json.stdout)
            self.assertEqual(data["lanes"][0]["state"], "stalled")
            self.assertTrue(data["lanes"][0]["stalled"])

            # Writing fresh output clears stalled=yes.
            log_file.write_text("progress...\n", encoding="utf-8")
            fresh = subprocess.run(
                [str(WAVE_STATUS), "lane-stuck", "--stall-minutes", "10"],
                env=env, check=True, capture_output=True, text=True,
            )
            self.assertIn("state=running", fresh.stdout)
            self.assertIn("stalled=no", fresh.stdout)

    def test_quota_refused_rc_75_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            stage_dir = tmp_path / "stage"
            runner_dir = tmp_path / "runners"
            wt_dir = tmp_path / "wt"
            stage_dir.mkdir()
            runner_dir.mkdir()
            wt_dir.mkdir()
            brief = tmp_path / "brief.md"
            brief.write_text("test\n", encoding="utf-8")

            _write_fake_runner(runner_dir / "opencode-runner.sh", sleep_s=0.05, exit_code=75)
            env = os.environ.copy()
            env["SUBAGENTS_STAGE_DIR"] = str(stage_dir)
            env["SUBAGENTS_RUNNER_DIR"] = str(runner_dir)
            env["WAVE_INDEX"] = str(stage_dir / "subagent-wave-index.tsv")

            subprocess.run(
                [str(WAVE_LAUNCH), "--no-telemetry", "--engine", "opencode", "--model", "opencode/test",
                 "--worktree", str(wt_dir), "--tag", "lane-quota", "--brief", str(brief), "--permission", "auto"],
                env=env, check=True, capture_output=True, text=True,
            )
            out = subprocess.run(
                [str(WAVE_STATUS), "--wait-all", "lane-quota", "--poll-interval", "0.05", "--json"],
                env=env, check=True, capture_output=True, text=True, timeout=30,
            )
            lane = json.loads(out.stdout)["lanes"][0]
            self.assertEqual(lane["state"], "quota_refused")
            self.assertEqual(lane["rc"], 75)
            self.assertTrue(lane["quotaRefused"])
            self.assertEqual(lane["closeout"], "standalone")

    def _stage(self, tmp):
        stage_dir = pathlib.Path(tmp)
        env = os.environ.copy()
        env["SUBAGENTS_STAGE_DIR"] = str(stage_dir)
        env["WAVE_INDEX"] = str(stage_dir / "subagent-wave-index.tsv")
        return stage_dir, env

    def _write_meta(self, stage_dir, tag, started):
        prefix = stage_dir / f"subagent-{tag}-r-1"
        meta = {"rid": "r-1", "tag": tag, "engine": "codex", "model": "gpt-6-luna", "startedAtUnix": started,
                "export": f"{prefix}.export.json", "report": str(stage_dir / f"subagent-{tag}.report.md"),
                "log": f"{prefix}.runner.log", "done": f"{prefix}.done"}
        (stage_dir / f"subagent-{tag}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
        return meta

    def test_unknown_tag_is_reported_and_never_waited_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage_dir, env = self._stage(tmp)
            self._write_meta(stage_dir, "lane-a", time.time())
            # A finished lane whose tag merely starts with the requested one is not a match.
            (stage_dir / "subagent-lane-b-r-9.done").write_text("rid=r-9\ntag=lane-b\nrc=0\n", encoding="utf-8")
            for mode in ("--wait-any", "--wait-all"):
                proc = subprocess.run([str(WAVE_STATUS), mode, "lane-a", "lane"], env=env,
                                      capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(proc.returncode, 2, mode)
                self.assertIn("unknown lane tag(s): lane\n", proc.stderr)
            status = subprocess.run([str(WAVE_STATUS), "lane"], env=env, check=True, capture_output=True, text=True)
            self.assertIn("state=unknown", status.stdout)

    def test_half_written_sentinel_is_not_done_yet(self):
        # The closeout's redirect creates the file just before its content lands.
        with tempfile.TemporaryDirectory() as tmp:
            stage_dir, env = self._stage(tmp)
            done = pathlib.Path(self._write_meta(stage_dir, "lane-a", time.time())["done"])
            done.write_text("", encoding="utf-8")
            early = subprocess.run([str(WAVE_STATUS), "lane-a"], env=env, check=True, capture_output=True, text=True)
            self.assertIn("state=running", early.stdout)
            done.write_text("rid=r-1\ntag=lane-a\nrc=75\nquota_refused=yes\n", encoding="utf-8")
            late = subprocess.run([str(WAVE_STATUS), "lane-a"], env=env, check=True, capture_output=True, text=True)
            self.assertIn("state=quota_refused", late.stdout)

    def test_wait_reports_stall_once_and_keeps_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage_dir, env = self._stage(tmp)
            meta = self._write_meta(stage_dir, "lane-quiet", time.time() - 660)
            proc = subprocess.Popen([str(WAVE_STATUS), "--wait-any", "lane-quiet", "--poll-interval", "0.05"],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                time.sleep(1.0)
                self.assertIsNone(proc.poll(), "a stall must not end the wait")
                pathlib.Path(meta["done"]).write_text("rid=r-1\ntag=lane-quiet\nrc=0\ncloseout=standalone\n", encoding="utf-8")
                out, err = proc.communicate(timeout=30)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(err.count("stalled=yes"), 1, err)
            self.assertIn("tag=lane-quiet", err)
            self.assertEqual(len(out.splitlines()), 1)
            self.assertFalse(pathlib.Path(meta["export"] + ".cancel").exists())

    def test_windows_stderr_sidecar_counts_as_growth(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage_dir, env = self._stage(tmp)
            meta = self._write_meta(stage_dir, "lane-win", time.time() - 660)
            for suffix in ("", ".err"):
                pathlib.Path(meta["log"] + suffix).write_text("", encoding="utf-8")
            out = subprocess.run([str(WAVE_STATUS), "lane-win"], env=env, check=True, capture_output=True, text=True)
            self.assertIn("stalled=yes", out.stdout)
            pathlib.Path(meta["log"] + ".err").write_text("[tool:running] edit\n", encoding="utf-8")
            out = subprocess.run([str(WAVE_STATUS), "lane-win"], env=env, check=True, capture_output=True, text=True)
            self.assertIn("stalled=no", out.stdout)

    def test_launch_streams_tool_activity_unless_user_chose_a_verbosity(self):
        names = {"claude": "CLAUDE_SUBAGENT_VERBOSITY", "codex": "CODEX_VERBOSITY", "devin": "DEVIN_VERBOSITY",
                 "gemini": "GEMINI_SUBAGENT_VERBOSITY", "junie": "JUNIE_VERBOSITY",
                 "capy": "CAPY_SUBAGENT_VERBOSITY", "opencode": "OPENCODE_SUBAGENT_VERBOSITY"}
        with tempfile.TemporaryDirectory() as tmp:
            stage_dir, env = self._stage(tmp)
            env["SUBAGENTS_RUNNER_DIR"] = tmp
            brief = stage_dir / "brief.md"
            brief.write_text("test\n", encoding="utf-8")
            for name in names.values():
                env.pop(name, None)
            launches, tags = [], []
            for engine, name in names.items():
                runner = stage_dir / f"{engine}-runner.sh"
                runner.write_text(f'#!/usr/bin/env bash\necho "level=${{{name}-unset}}"\n', encoding="utf-8")
                runner.chmod(0o755)
                for chosen, expected in ((None, "1"), ("0", "0")):
                    lane_env = dict(env, **({name: chosen} if chosen else {}))
                    tag = f"{engine}-{expected}"
                    tags.append(tag)
                    launches.append(subprocess.Popen(
                        [str(WAVE_LAUNCH), "--no-telemetry", "--engine", engine, "--model", "m",
                         "--worktree", tmp, "--tag", tag, "--brief", str(brief), "--permission", "auto"],
                        env=lane_env, stdout=subprocess.DEVNULL))
                # Bounded parallelism: at most one engine's pair at a time.
                for proc in launches[-2:]:
                    self.assertEqual(proc.wait(timeout=30), 0)
            out = subprocess.run([str(WAVE_STATUS), "--wait-all", *tags, "--poll-interval", "0.05", "--json"],
                                 env=env, check=True, capture_output=True, text=True, timeout=30)
            for lane in json.loads(out.stdout)["lanes"]:
                log = pathlib.Path(lane["logPath"]).read_text(encoding="utf-8")
                self.assertEqual(log.strip(), "level=" + lane["tag"].rsplit("-", 1)[1], lane["tag"])


if __name__ == "__main__":
    unittest.main()
