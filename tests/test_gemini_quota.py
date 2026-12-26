import contextlib
import importlib.util
import io
import json
import pathlib
import tempfile
import threading
import unittest
from unittest import mock

SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / "skills" / "subagents" / "scripts"
# the notice agy sends as ordinary answer text (seen live 2026-12-26)
NOTICE = "\n\u26a0 Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 19h24m7s.\n"


def load_client():
    spec = importlib.util.spec_from_file_location("gemini_acp_client", SCRIPTS / "gemini-acp-client.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestGeminiQuotaRefusal(unittest.TestCase):
    def run_turn(self, text):
        m = load_client()

        class FakeClient:
            def __init__(self, **_):
                self.text_chunks, self.thought_chunks, self.tool_calls = [], [], {}
                self.latest_usage, self.interrupt_signal = None, None
                self.cancel_requested = threading.Event()

            def start(self, cwd): pass
            def apply_model_selection(self, *a, **k): return {}
            def session_set_mode(self, *a): pass
            def shutdown(self): pass

            def session_prompt(self, sid, prompt):
                self.text_chunks = [text]
                return {"stopReason": "end_turn"}

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            export = root / "export.json"
            cmd, opts, positional = m.parse_args(["ephemeral", "-p", "auto", "--export=%s" % export, "hi"])
            with mock.patch.object(m, "AcpClient", FakeClient), \
                    mock.patch.object(m, "session_new_with_auth_fallback", lambda *a: {"sessionId": "s1"}), \
                    mock.patch.object(m, "cleanup_ephemeral_session", lambda *a: None), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = m.handle_turn(cmd, opts, positional, "agy", root, root, str(root))
            return rc, json.loads(export.read_text())

    def test_a_refused_turn_exits_75(self):
        rc, payload = self.run_turn(NOTICE)
        self.assertEqual(rc, 75)
        self.assertTrue(payload["isError"])

    def test_a_turn_cut_off_by_quota_exits_75(self):
        rc, _ = self.run_turn("Reading the parser first." + NOTICE)
        self.assertEqual(rc, 75)

    def test_an_answer_that_only_mentions_the_notice_succeeds(self):
        rc, payload = self.run_turn("The client prints:\n```" + NOTICE + "```\nwhen out of quota.")
        self.assertEqual(rc, 0)
        self.assertNotIn("isError", payload)


if __name__ == "__main__":
    unittest.main()
