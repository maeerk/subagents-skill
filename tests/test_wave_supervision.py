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


def _write_fake_runner(path: pathlib.Path, sleep_s: float, exit_code: int = 0, text: str = "ok"):
    script = f"""#!/usr/bin/env bash
set -euo pipefail
export_path=""
for arg in "$@"; do
  case "$arg" in
    --export=*) export_path="${{arg#--export=}}" ;;
  esac
done
sleep {sleep_s}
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
            _write_fake_runner(runner_dir / "codex-runner.sh", sleep_s=2.5, exit_code=0, text="slow report")

            env = os.environ.copy()
            env["SUBAGENTS_STAGE_DIR"] = str(stage_dir)
            env["SUBAGENTS_RUNNER_DIR"] = str(runner_dir)
            env["WAVE_INDEX"] = str(stage_dir / "subagent-wave-index.tsv")

            subprocess.run(
                [str(WAVE_LAUNCH), "--no-telemetry", "--engine", "claude", "--model", "haiku",
                 "--worktree", str(wt_dir), "--tag", "lane-fast", "--brief", str(brief)],
                env=env, check=True, capture_output=True, text=True,
            )
            subprocess.run(
                [str(WAVE_LAUNCH), "--no-telemetry", "--engine", "codex", "--model", "gpt-6-luna",
                 "--worktree", str(wt_dir), "--tag", "lane-slow", "--brief", str(brief)],
                env=env, check=True, capture_output=True, text=True,
            )

            t0 = time.monotonic()
            wait_any = subprocess.run(
                [str(WAVE_LAUNCH), "--wait-any", "lane-fast", "lane-slow", "--poll-interval", "0.05"],
                env=env, check=True, capture_output=True, text=True, timeout=5,
            )
            elapsed_any = time.monotonic() - t0
            self.assertLess(elapsed_any, 2.2, f"wait-any waited too long: {elapsed_any:.2f}s")
            self.assertFalse(list(stage_dir.glob("subagent-lane-slow-*.done")), "wait-any should return before slow lane finishes")
            self.assertIn("tag=lane-fast", wait_any.stdout)
            self.assertIn("rc=0", wait_any.stdout)
            self.assertIn(str(stage_dir / "subagent-lane-fast.report.md"), wait_any.stdout)
            self.assertIn("state=done", wait_any.stdout)

            wait_all = subprocess.run(
                [str(WAVE_LAUNCH), "--wait-all", "lane-fast", "lane-slow", "--poll-interval", "0.05", "--json"],
                env=env, check=True, capture_output=True, text=True, timeout=5,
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
                 "--worktree", str(wt_dir), "--tag", "lane-quota", "--brief", str(brief)],
                env=env, check=True, capture_output=True, text=True,
            )
            out = subprocess.run(
                [str(WAVE_STATUS), "--wait-all", "lane-quota", "--poll-interval", "0.05", "--json"],
                env=env, check=True, capture_output=True, text=True, timeout=5,
            )
            lane = json.loads(out.stdout)["lanes"][0]
            self.assertEqual(lane["state"], "quota_refused")
            self.assertEqual(lane["rc"], 75)
            self.assertTrue(lane["quotaRefused"])
            self.assertEqual(lane["closeout"], "standalone")


if __name__ == "__main__":
    unittest.main()
