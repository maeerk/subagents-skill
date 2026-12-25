import ast
import importlib.util
import pathlib
import subprocess
import types
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "subagents" / "scripts"


def load_module(filename: str):
    path = SCRIPTS_DIR / filename
    spec = importlib.util.spec_from_file_location(filename.replace("-", "_").replace(".py", ""), path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


claude_mod = load_module("claude-client.py")
codex_mod = load_module("codex-client.py")
devin_mod = load_module("devin-acp-client.py")
gemini_mod = load_module("gemini-acp-client.py")
junie_mod = load_module("junie-acp-client.py")
capy_mod = load_module("capy-client.py")
opencode_mod = load_module("opencode-client.py")


class TestPermissionDefaults(unittest.TestCase):
    def test_all_engines_default_to_auto(self):
        self.assertEqual(claude_mod.DEFAULT_PERMISSION_MODE, "auto")
        self.assertEqual(codex_mod.DEFAULT_PERMISSION_MODE, "auto")
        self.assertEqual(devin_mod.DEFAULT_PERMISSION_MODE, "auto")
        self.assertEqual(gemini_mod.DEFAULT_PERMISSION_MODE, "auto")
        self.assertEqual(junie_mod.DEFAULT_PERM, "auto")
        self.assertEqual(capy_mod.DEFAULT_PERMISSION_MODE, "auto")
        self.assertEqual(opencode_mod.DEFAULT_PERMISSION_MODE, "auto")

    def test_bare_parse_defaults_match_auto(self):
        _, opts, _ = codex_mod.parse_args(["ephemeral", "hi"])
        self.assertEqual(opts["permission_mode"], "auto")
        self.assertEqual(codex_mod.PERMISSION_MODE_MAP[opts["permission_mode"]][0], "read-only")

        _, opts, _ = devin_mod.parse_args(["ephemeral", "hi"])
        self.assertEqual(opts["permission_mode"], "auto")
        self.assertEqual(devin_mod.resolve_permission_mode(opts["permission_mode"]), "ask")

        _, opts, _ = junie_mod.parse_cli(["ephemeral", "hi"])
        self.assertEqual(opts["perm"], "auto")
        self.assertEqual(opts["effort"], junie_mod.DEFAULT_EFFORT)


class TestPermissionMappings(unittest.TestCase):
    def test_claude_valid_and_invalid(self):
        self.assertEqual(claude_mod.resolve_permission_mode("auto"), "auto")
        self.assertEqual(claude_mod.resolve_permission_mode("read-only"), "dontAsk")
        self.assertEqual(claude_mod.resolve_permission_mode("readonly"), "dontAsk")
        self.assertEqual(claude_mod.resolve_permission_mode("accept-edits"), "acceptEdits")
        self.assertEqual(claude_mod.resolve_permission_mode("bypass"), "bypassPermissions")
        with self.assertRaises(claude_mod.ClaudeClientError):
            claude_mod.resolve_permission_mode("read-olny")

    def test_codex_valid_and_invalid(self):
        for valid in ("auto", "read-only", "readonly", "plan", "ask", "workspace-write", "accept-edits", "agent-full-access", "bypass"):
            cmd, opts, _ = codex_mod.parse_args(["ephemeral", "-p", valid, "hi"])
            self.assertEqual(cmd, "ephemeral")
            self.assertEqual(opts["permission_mode"], valid)
        with self.assertRaises(codex_mod.CodexClientError):
            codex_mod.parse_args(["ephemeral", "-p", "read-olny", "hi"])

    def test_devin_valid_invalid_and_callbacks(self):
        self.assertEqual(devin_mod.resolve_permission_mode("auto"), "ask")
        self.assertEqual(devin_mod.resolve_permission_mode("read-only"), "ask")
        self.assertEqual(devin_mod.resolve_permission_mode("readonly"), "ask")
        self.assertEqual(devin_mod.resolve_permission_mode("plan"), "plan")
        self.assertEqual(devin_mod.resolve_permission_mode("accept-edits"), "accept-edits")
        self.assertEqual(devin_mod.resolve_permission_mode("workspace-write"), "accept-edits")
        self.assertEqual(devin_mod.resolve_permission_mode("agent-full-access"), "bypass")
        self.assertEqual(devin_mod.resolve_permission_mode("dangerous"), "bypass")
        with self.assertRaises(devin_mod.AcpError):
            devin_mod.resolve_permission_mode("read-olny")
        with self.assertRaises(devin_mod.AcpError):
            devin_mod.parse_args(["ephemeral", "-p", "read-olny", "hi"])

        opts_both = [
            {"kind": "allow_once", "optionId": "allow-1"},
            {"kind": "reject_once", "optionId": "reject-1"},
        ]
        ask_client = devin_mod.AcpClient("devin", permission_mode="auto")
        self.assertEqual(ask_client._select_permission_option(opts_both), "reject-1")
        ro_client = devin_mod.AcpClient("devin", permission_mode="read-only")
        self.assertEqual(ro_client._select_permission_option(opts_both), "reject-1")

        # Missing reject option must never fall back to options[0] (allow).
        allow_only = [{"kind": "allow_once", "optionId": "allow-1"}]
        self.assertIsNone(ro_client._select_permission_option(allow_only))

        # accept-edits must allow edit tool calls and reject execute/shell tool calls.
        edit_client = devin_mod.AcpClient("devin", permission_mode="accept-edits")
        self.assertEqual(
            edit_client._select_permission_option(opts_both, params={"toolCall": {"kind": "edit"}}),
            "allow-1",
        )
        self.assertEqual(
            edit_client._select_permission_option(opts_both, params={"toolCall": {"kind": "execute"}}),
            "reject-1",
        )

    def test_gemini_valid_and_invalid(self):
        self.assertEqual(gemini_mod.normalize_permission_mode("auto"), ("auto", False, "auto"))
        self.assertEqual(gemini_mod.normalize_permission_mode("read-only"), ("default", False, "default"))
        self.assertEqual(gemini_mod.normalize_permission_mode("accept-edits"), ("accept-edits", False, "accept-edits"))
        self.assertEqual(gemini_mod.normalize_permission_mode("bypass"), ("auto", True, "bypass"))
        with self.assertRaises(gemini_mod.GeminiClientError):
            gemini_mod.parse_args(["ephemeral", "-p", "read-olny", "hi"])

    def test_junie_valid_and_invalid(self):
        self.assertEqual(junie_mod.resolve_permission_mode("auto"), (True, "auto"))
        self.assertEqual(junie_mod.resolve_permission_mode("read-only"), (False, "read-only"))
        self.assertEqual(junie_mod.resolve_permission_mode("readonly"), (False, "read-only"))
        self.assertEqual(junie_mod.resolve_permission_mode("accept-edits"), (False, "accept-edits"))
        self.assertEqual(junie_mod.resolve_permission_mode("workspace-write"), (False, "accept-edits"))
        self.assertEqual(junie_mod.resolve_permission_mode("dangerous"), (True, "bypass"))
        with self.assertRaises(junie_mod.JunieAcpError):
            junie_mod.resolve_permission_mode("read-olny")
        with self.assertRaises(junie_mod.JunieAcpError):
            junie_mod.parse_cli(["ephemeral", "-p", "read-olny", "hi"])
        with self.assertRaises(junie_mod.JunieAcpError):
            junie_mod.JunieAcpClient("junie", cwd=".", perm_mode="read-olny")

    def test_opencode_valid_and_invalid(self):
        for ro in ("read-only", "readonly", "plan", "ask"):
            self.assertFalse(opencode_mod.resolve_permission_mode(ro))
        for wr in ("auto", "smart", "accept-edits", "workspace-write", "code", "dangerous", "bypass", "agent-full-access"):
            self.assertTrue(opencode_mod.resolve_permission_mode(wr))
        with self.assertRaises(ValueError):
            opencode_mod.resolve_permission_mode("read-olny")

    def test_capy_refuses_readonly_and_unknown(self):
        for refused in ("read-only", "readonly", "plan", "ask", "dontask", "dont-ask"):
            with self.assertRaises(ValueError) as ctx:
                capy_mod.resolve_permission_mode(refused)
            self.assertIn("full disk access", str(ctx.exception))
            self.assertIn("auto/dangerous", str(ctx.exception))
        for allowed in ("auto", "dangerous", "bypass", "accept-edits", "smart", "workspace-write"):
            self.assertEqual(capy_mod.resolve_permission_mode(allowed), allowed)
        with self.assertRaises(ValueError):
            capy_mod.resolve_permission_mode("read-olny")


class TestRunnerEndToEndFailClosed(unittest.TestCase):
    def test_all_runners_reject_typo_mode(self):
        for engine in ("claude", "codex", "devin", "gemini", "junie", "capy", "opencode"):
            runner = SCRIPTS_DIR / f"{engine}-runner.sh"
            proc = subprocess.run(
                [str(runner), "ephemeral", "-p", "read-olny", "hello"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0, f"{engine} accepted -p read-olny")
            combined = (proc.stderr + proc.stdout).lower()
            self.assertTrue(
                "permission mode" in combined or "read-olny" in combined,
                f"{engine} unexpected error: {combined!r}",
            )

    def test_capy_runner_refuses_read_only(self):
        runner = SCRIPTS_DIR / "capy-runner.sh"
        for mode in ("read-only", "plan", "ask"):
            proc = subprocess.run(
                [str(runner), "ephemeral", "-p", mode, "hello"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0, f"capy accepted -p {mode}")
            self.assertIn("full disk access", proc.stderr)
            self.assertIn("auto/dangerous", proc.stderr)


class TestSurgicalP0Regressions(unittest.TestCase):
    def test_capy_make_export_preserves_non_interrupted_errors(self):
        args = types.SimpleNamespace(model="particle/particle-1")
        failed = capy_mod.make_export(
            args,
            "jam_123",
            {"outcome": "failed", "incomplete": False, "needsInput": False, "interrupted": False, "reply": ""},
            {},
            0.0,
            None,
            None,
        )
        self.assertEqual(failed["stopReason"], "failed")
        self.assertTrue(failed["isError"])
        self.assertFalse(failed["interrupted"])

        incomplete = capy_mod.make_export(
            args,
            "jam_124",
            {"outcome": "settled", "incomplete": True, "needsInput": False, "interrupted": False, "reply": "partial"},
            {},
            0.0,
            None,
            None,
        )
        self.assertTrue(incomplete["isError"])

        cancelled = capy_mod.make_export(
            args,
            "jam_125",
            {"outcome": "settled", "incomplete": False, "needsInput": False, "interrupted": True, "reply": ""},
            {},
            0.0,
            None,
            None,
        )
        self.assertEqual(cancelled["stopReason"], "cancelled")
        self.assertTrue(cancelled["isError"])
        self.assertTrue(cancelled["interrupted"])

        ok = capy_mod.make_export(
            args,
            "jam_126",
            {"outcome": "settled", "incomplete": False, "needsInput": False, "interrupted": False, "reply": "done"},
            {},
            0.0,
            None,
            None,
        )
        self.assertEqual(ok["stopReason"], "settled")
        self.assertFalse(ok["isError"])
        self.assertFalse(ok["interrupted"])

    def test_junie_execute_turn_has_no_undefined_opts_ref(self):
        source = (SCRIPTS_DIR / "junie-acp-client.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        fn = next(
            node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "execute_turn"
        )
        loaded_names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        self.assertNotIn("opts", loaded_names)


if __name__ == "__main__":
    unittest.main()
