import importlib.util
import io
import json
import os
import pathlib
import tempfile
import types
import unittest
import urllib.error
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "subagents" / "scripts"


def load_module(filename: str):
    path = SCRIPTS_DIR / filename
    spec = importlib.util.spec_from_file_location(filename.replace("-", "_").replace(".py", ""), path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


sp = load_module("security_policy.py")
claude_mod = load_module("claude-client.py")
codex_mod = load_module("codex-client.py")
devin_mod = load_module("devin-acp-client.py")
gemini_mod = load_module("gemini-acp-client.py")
junie_mod = load_module("junie-acp-client.py")
capy_mod = load_module("capy-client.py")
opencode_mod = load_module("opencode-client.py")


def write_manifest(root, **overrides):
    data = {
        "type": "subagents-external-isolation",
        "version": 1,
        "backend": "test-container",
        "workspaceRoot": str(root),
        "filesystemReadScope": "worktree",
        "filesystemWriteScope": "none",
        "networkAccess": "disabled",
        "secretsAccess": "none",
        "execution": "none",
    }
    data.update(overrides)
    path = pathlib.Path(root) / "manifest.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path, data


class TestSecurityPolicySchema(unittest.TestCase):
    def test_profile_requirements_and_execution_override(self):
        strict = sp.requirements_for_profile("strict-review")
        self.assertEqual(strict["writeAccess"], "none")
        self.assertEqual(strict["filesystemReadScope"], "worktree")
        self.assertEqual(strict["networkAccess"], "disabled")
        self.assertEqual(strict["secretsAccess"], "none")
        self.assertEqual(strict["execution"], "none")
        relaxed = sp.requirements_for_profile("strict-review", "sandboxed")
        self.assertEqual(relaxed["execution"], "sandboxed")
        with self.assertRaises(sp.SecurityPolicyError):
            sp.requirements_for_profile("read-only", "sometimes")
        with self.assertRaises(sp.SecurityPolicyError):
            sp.requirements_for_profile("read-olny")

    def test_security_json_validation(self):
        profile, req = sp.parse_security_json('{"profile":"read-only","requirements":{"networkAccess":"disabled"}}')
        self.assertEqual(profile, "read-only")
        self.assertEqual(req["networkAccess"], "disabled")
        with self.assertRaises(sp.SecurityPolicyError):
            sp.parse_security_json('{"requirements":{"unknownDimension":"none"}}')
        with self.assertRaises(sp.SecurityPolicyError):
            sp.parse_security_json('{"requirements":{"networkAccess":"sometimes"}}')
        with self.assertRaises(sp.SecurityPolicyError):
            sp.parse_security_json("not json")

    def test_manifest_validation_and_cwd_containment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "wt"
            root.mkdir()
            path, data = write_manifest(root)
            loaded = sp.load_isolation_manifest(env={"SUBAGENTS_ISOLATION_MANIFEST": str(path)}, cwd=str(root))
            self.assertTrue(loaded["valid"], loaded["errors"])
            self.assertEqual(loaded["manifest"]["backend"], "test-container")

            outside = pathlib.Path(tmp) / "outside"
            outside.mkdir()
            loaded = sp.load_isolation_manifest(env={"SUBAGENTS_ISOLATION_MANIFEST": str(path)}, cwd=str(outside))
            self.assertFalse(loaded["valid"])
            self.assertTrue(any("outside manifest workspaceRoot" in e for e in loaded["errors"]))

            bad_path, _ = write_manifest(root, networkAccess="unrestricted")
            # write_manifest writes to the same path; this now exercises incompatible network.
            loaded = sp.load_isolation_manifest(env={"SUBAGENTS_ISOLATION_MANIFEST": str(bad_path)}, cwd=str(root))
            self.assertTrue(loaded["valid"], "manifest syntax is valid even when policy-incompatible")
            res = sp.resolve_security("devin", profile="strict-review", cwd=str(root), env={"SUBAGENTS_ISOLATION_MANIFEST": str(bad_path)})
            self.assertFalse(res["supported"])
            self.assertTrue(any("networkAccess" in e for e in res["errors"]))

    def test_adapter_resolution_is_fail_closed_and_unambiguous(self):
        res, perm = sp.resolve_adapter_security(
            "capy",
            permission_mode=None,
            security_profile="unrestricted",
            cwd=os.getcwd(),
        )
        self.assertTrue(res["supported"])
        self.assertEqual(perm, "auto")
        with self.assertRaises(sp.SecurityPolicyError):
            sp.resolve_adapter_security(
                "capy",
                permission_mode=None,
                security_profile="read-only",
                cwd=os.getcwd(),
            )
        with self.assertRaisesRegex(sp.SecurityPolicyError, "ambiguous security configuration"):
            sp.resolve_adapter_security(
                "codex",
                permission_mode="auto",
                security_profile="read-only",
                cwd=os.getcwd(),
            )
        with self.assertRaisesRegex(sp.SecurityPolicyError, "requires --security-profile"):
            sp.resolve_adapter_security(
                "codex",
                permission_mode=None,
                security_execution="none",
                cwd=os.getcwd(),
            )

    def test_external_manifest_enables_strict_review_for_local_engines_not_capy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "wt"
            root.mkdir()
            path, _ = write_manifest(root)
            env = {"SUBAGENTS_ISOLATION_MANIFEST": str(path)}
            with mock.patch.object(sp, "probe_version", return_value="test-version"), mock.patch.object(sp, "probe_claude_restricted", return_value=True):
                for engine in ("claude", "codex", "devin", "gemini", "junie", "opencode"):
                    with self.subTest(engine=engine):
                        res = sp.resolve_security(engine, profile="strict-review", cwd=str(root), env=env)
                        self.assertTrue(res["supported"], res["errors"])
                        self.assertEqual(res["dimensions"]["filesystemReadScope"]["level"], "declared")
                        self.assertEqual(res["dimensions"]["networkAccess"]["level"], "declared")
                        self.assertEqual(res["dimensions"]["secretsAccess"]["level"], "declared")
                        self.assertEqual(res["dimensions"]["execution"]["level"], "declared")
                capy = sp.resolve_security("capy", profile="strict-review", cwd=str(root), env=env)
                self.assertFalse(capy["supported"])
                self.assertTrue(any("remote" in e for e in capy["errors"]))

    def test_strict_review_fails_without_external_manifest(self):
        with mock.patch.dict(os.environ, {"SUBAGENTS_ISOLATION_MANIFEST": ""}):
            with mock.patch.object(sp, "probe_version", return_value=None), mock.patch.object(sp, "probe_claude_restricted", return_value=True):
                res = sp.resolve_security("devin", profile="strict-review", cwd=os.getcwd())
        self.assertFalse(res["supported"])
        self.assertTrue(any("SUBAGENTS_ISOLATION_MANIFEST" in e for e in res["errors"]))

    def test_termination_report_is_structured_and_remote_honest(self):
        payload = {"interrupted": False}
        sp.attach_security(payload, None, legacy_permission="auto")
        self.assertEqual(payload["termination"]["cancellation"], "not_requested")
        self.assertEqual(payload["termination"]["execution"], "stopped")
        self.assertEqual(payload["termination"]["executionScope"], "local")

        payload = {
            "interrupted": True,
            "provider_meta": {"transport": "capy-cloud-api", "status": "running"},
        }
        sp.attach_security(payload, None, legacy_permission="auto")
        self.assertEqual(payload["termination"]["cancellation"], "cancellation_failed")
        self.assertEqual(payload["termination"]["execution"], "running")
        self.assertEqual(payload["termination"]["executionScope"], "remote")


class TestAdapterNormalizedSecurityWiring(unittest.TestCase):
    def test_parse_capable_adapters_accept_unrestricted_without_legacy_permission(self):
        parsers = {
            "claude": (claude_mod.parse_args, "bypassPermissions"),
            "codex": (codex_mod.parse_args, "agent-full-access"),
            "devin": (devin_mod.parse_args, "bypass"),
            "gemini": (gemini_mod.parse_args, "bypass"),
            "junie": (junie_mod.parse_cli, "dangerous"),
        }
        with mock.patch.object(sp, "probe_version", return_value=None), mock.patch.object(sp, "probe_claude_restricted", return_value=True):
            for engine, (parser, expected_perm) in parsers.items():
                with self.subTest(engine=engine):
                    cmd, opts, _ = parser(["ephemeral", "--security-profile", "unrestricted", "hi"])
                    self.assertEqual(cmd, "ephemeral")
                    perm_key = "perm" if engine == "junie" else "permission_mode"
                    self.assertEqual(opts[perm_key], expected_perm)
                    self.assertIsNotNone(opts.get("security_resolution"))
                    self.assertEqual(opts["security_resolution"]["profile"], "unrestricted")

    def test_every_adapter_rejects_strict_review_before_provider_launch_without_manifest(self):
        parsers = {
            "claude": (claude_mod.parse_args, claude_mod.ClaudeClientError),
            "codex": (codex_mod.parse_args, codex_mod.CodexClientError),
            "devin": (devin_mod.parse_args, devin_mod.AcpError),
            "gemini": (gemini_mod.parse_args, gemini_mod.GeminiClientError),
            "junie": (junie_mod.parse_cli, junie_mod.JunieAcpError),
        }
        with mock.patch.dict(os.environ, {"SUBAGENTS_ISOLATION_MANIFEST": ""}):
            with mock.patch.object(sp, "probe_version", return_value=None), mock.patch.object(sp, "probe_claude_restricted", return_value=True):
                for engine, (parser, error_type) in parsers.items():
                    with self.subTest(engine=engine):
                        with self.assertRaises(error_type) as ctx:
                            parser(["ephemeral", "--security-profile", "strict-review", "hi"])
                        self.assertIn("security", str(ctx.exception).lower())

                for engine, mod in (("capy", capy_mod), ("opencode", opencode_mod)):
                    with self.subTest(engine=engine):
                        args = types.SimpleNamespace(
                            permission=None,
                            security_profile="strict-review",
                            security_execution=None,
                            security_json=None,
                            cwd=os.getcwd(),
                        )
                        with self.assertRaises(SystemExit) as ctx:
                            mod._check_perm(args)
                        self.assertEqual(ctx.exception.code, 2)

    def test_capy_deterministic_dispatch_idempotency(self):
        with mock.patch.dict(os.environ, {"SUBAGENT_DISPATCH_ID": "r-dispatch-1"}):
            a = types.SimpleNamespace(dispatch_id=None)
            b = types.SimpleNamespace(dispatch_id=None)
            capy_mod.apply_dispatch_identity(a, os.getcwd(), "m")
            capy_mod.apply_dispatch_identity(b, os.getcwd(), "m")
        self.assertEqual(a.dispatch_id_resolved, "r-dispatch-1")
        self.assertEqual(a.capy_request_id, b.capy_request_id)
        self.assertEqual(a.capy_client_key, b.capy_client_key)
        self.assertNotEqual(a.capy_request_id, a.capy_client_key)

        c = types.SimpleNamespace(dispatch_id="explicit-dispatch")
        with mock.patch.dict(os.environ, {"SUBAGENT_DISPATCH_ID": "r-dispatch-1"}):
            capy_mod.apply_dispatch_identity(c, os.getcwd(), "m")
        self.assertEqual(c.dispatch_id_resolved, "explicit-dispatch")
        self.assertNotEqual(c.capy_request_id, a.capy_request_id)

        payload = capy_mod.make_export(
            c,
            "thread-1",
            {"threadStatus": "idle", "interrupted": False, "reply": "done"},
            {},
            0.0,
            None,
            None,
        )
        meta = payload["provider_meta"]
        self.assertEqual(meta["dispatchId"], "explicit-dispatch")
        self.assertEqual(meta["requestId"], c.capy_request_id)
        self.assertEqual(meta["clientKey"], c.capy_client_key)


PERMISSION_ENV = (
    "CLAUDE_SUBAGENT_PERMISSION_MODE", "CODEX_PERMISSION_MODE", "DEVIN_PERMISSION_MODE",
    "GEMINI_SUBAGENT_PERMISSION_MODE", "JUNIE_SUBAGENT_PERM", "SUBAGENTS_ISOLATION_MANIFEST",
)


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in PERMISSION_ENV}
    env.update(extra)
    return mock.patch.dict(os.environ, env, clear=True)


def perm_args(**kw):
    base = dict(permission=None, security_profile=None, security_execution=None, security_json=None, cwd=os.getcwd())
    base.update(kw)
    return types.SimpleNamespace(**base)


ARGV_PARSERS = {
    "claude": (claude_mod.parse_args, claude_mod.ClaudeClientError, "permission_mode"),
    "codex": (codex_mod.parse_args, codex_mod.CodexClientError, "permission_mode"),
    "devin": (devin_mod.parse_args, devin_mod.AcpError, "permission_mode"),
    "gemini": (gemini_mod.parse_args, gemini_mod.GeminiClientError, "permission_mode"),
    "junie": (junie_mod.parse_cli, junie_mod.JunieAcpError, "perm"),
}


class TestExplicitPermissionEverywhere(unittest.TestCase):
    def test_every_adapter_refuses_a_run_without_a_permission(self):
        with clean_env():
            for engine, (parse, error, _) in ARGV_PARSERS.items():
                for sub in ("ephemeral", "new", "continue", "run"):
                    with self.subTest(engine=engine, sub=sub), self.assertRaisesRegex(error, "--security-profile"):
                        parse([sub, "hi"])
            for mod in (capy_mod, opencode_mod):
                with self.subTest(engine=mod.__name__), self.assertRaises(SystemExit):
                    mod._check_perm(perm_args())

    def test_an_env_var_counts_and_a_profile_overrides_it(self):
        with clean_env(CODEX_PERMISSION_MODE="dangerous"), mock.patch.object(sp, "probe_version", return_value=None):
            _, opts, _ = codex_mod.parse_args(["ephemeral", "hi"])
            self.assertEqual(opts["permission_mode"], "dangerous")
            _, opts, _ = codex_mod.parse_args(["ephemeral", "--security-profile", "read-only", "hi"])
            self.assertEqual(opts["permission_mode"], "read-only")

    def test_empty_security_values_are_errors(self):
        with clean_env():
            for flag in ("--security-profile", "--security-json", "--security-execution"):
                for engine, (parse, error, _) in ARGV_PARSERS.items():
                    with self.subTest(engine=engine, flag=flag), self.assertRaisesRegex(error, "non-empty"):
                        parse(["ephemeral", "-p", "read-only", flag, "", "hi"])
            with self.assertRaises(SystemExit):
                opencode_mod._check_perm(perm_args(security_profile=""))

    def test_gemini_skip_permissions_flag_cannot_override_a_profile(self):
        with clean_env(), mock.patch.object(sp, "probe_version", return_value=None):
            _, opts, _ = gemini_mod.parse_args(["ephemeral", "--dangerously-skip-permissions", "hi"])
            self.assertEqual(opts["permission_mode"], "bypass")
            with self.assertRaisesRegex(gemini_mod.GeminiClientError, "ambiguous"):
                gemini_mod.parse_args(["ephemeral", "--security-profile", "read-only", "--dangerously-skip-permissions", "hi"])


class TestProfileIntegrity(unittest.TestCase):
    def test_security_json_can_only_tighten(self):
        for raw in (
            '{"profile":"read-only","writeAccess":"unrestricted"}',
            '{"profile":"read-only","writeAccess":"workspace"}',
            '{"profile":"strict-review","requirements":{"networkAccess":"any"}}',
            '{"profile":"strict-review","execution":"sandboxed"}',
        ):
            with self.subTest(raw=raw), self.assertRaisesRegex(sp.SecurityPolicyError, "only tighten"):
                sp.parse_security_json(raw)
        _, req = sp.parse_security_json('{"profile":"strict-review"}', "sandboxed")
        self.assertEqual(req["execution"], "sandboxed")

    def test_manifest_root_must_be_absolute_and_exclude_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp).resolve() / "home"
            home.mkdir()
            for bad in ("/", tmp, "."):
                path, _ = write_manifest(tmp, workspaceRoot=bad)
                env = {"SUBAGENTS_ISOLATION_MANIFEST": str(path), "HOME": str(home)}
                with self.subTest(root=bad):
                    self.assertFalse(sp.load_isolation_manifest(env=env)["valid"])


class TestSandboxedShell(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = pathlib.Path(tmp.name).resolve()
        self.wt, self.home = base / "wt", base / "home"
        self.wt.mkdir()
        self.home.mkdir()
        self.addCleanup(self.home.chmod, 0o700)
        for name, value in (("probe_version", None), ("probe_claude_restricted", True)):
            patcher = mock.patch.object(sp, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def env(self, **manifest):
        manifest.setdefault("execution", "sandboxed")
        path, _ = write_manifest(self.wt, **manifest)
        return {"SUBAGENTS_ISOLATION_MANIFEST": str(path), "HOME": str(self.home)}

    def resolve(self, engine, env, profile="read-only", execution="sandboxed"):
        return sp.resolve_security(engine, profile=profile, execution=execution, cwd=str(self.wt), env=env)

    def test_no_manifest_means_no_sandboxed_shell(self):
        res = self.resolve("devin", {"HOME": str(self.home)})
        self.assertFalse(res["supported"])
        res = self.resolve("devin", {"HOME": str(self.home)}, execution="unrestricted")
        self.assertFalse(res["supported"])

    def test_a_writable_home_disproves_the_sandbox(self):
        res = self.resolve("devin", self.env())
        self.assertFalse(res["supported"])
        self.assertTrue(any("no sandbox" in e for e in res["errors"]), res["errors"])
        self.assertEqual(list(self.home.iterdir()), [], "the probe file must be removed")

    def test_manifest_must_declare_a_sandboxed_shell(self):
        env = self.env(execution="none")
        self.home.chmod(0o500)
        self.assertFalse(self.resolve("devin", env)["supported"])

    def test_a_real_sandbox_gives_each_engine_a_shell_capable_mode(self):
        env = self.env()
        self.home.chmod(0o500)
        modes = {"claude": "read-only", "codex": "read-only", "devin": "bypass",
                 "gemini": "bypass", "junie": "dangerous", "opencode": "auto"}
        for engine, mode in modes.items():
            with self.subTest(engine=engine):
                res = self.resolve(engine, env)
                self.assertTrue(res["supported"], res["errors"])
                self.assertEqual(res["nativePermission"], mode)
                self.assertEqual(res["dimensions"]["execution"]["level"], "declared")
        claude = self.resolve("claude", env)
        self.assertIn("Bash", claude["launch"]["tools"])
        self.assertNotIn("Edit", claude["launch"]["tools"])
        self.assertEqual(claude["launch"]["allowedTools"], "Bash")
        self.assertFalse(self.resolve("capy", env)["supported"])

    def test_write_access_any_does_not_block_a_sandboxed_shell(self):
        env = self.env(filesystemWriteScope="workspace")
        self.home.chmod(0o500)
        res = sp.resolve_security(
            "devin", security_json='{"profile":"unrestricted","writeAccess":"any"}',
            execution="sandboxed", cwd=str(self.wt), env=env,
        )
        self.assertTrue(res["supported"], res["errors"])

    def test_claude_gets_no_shell_without_a_sandbox(self):
        res = self.resolve("claude", {"HOME": str(self.home)}, profile="workspace-write", execution=None)
        self.assertEqual(res["launch"], {"restricted": True})

    def test_claude_command_carries_the_shell_flags(self):
        runner = claude_mod.ClaudePrintRunner(
            "claude", str(self.wt), "haiku", "low", "dontAsk",
            restricted=True, tools="Bash,Read", allowed_tools="Bash",
        )
        cmd = runner.build_command("s", resume=False, ephemeral=True)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Bash,Read")
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "Bash")
        self.assertIn("--restricted", cmd)


class TestCapyDispatch(unittest.TestCase):
    def ids(self, cwd, message):
        args = types.SimpleNamespace(dispatch_id="r-1")
        capy_mod.apply_dispatch_identity(args, cwd, message)
        return args.capy_request_id, args.capy_client_key

    def test_ids_differ_by_message_and_directory(self):
        self.assertEqual(self.ids("/a", "one"), self.ids("/a", "one"))
        self.assertNotEqual(self.ids("/a", "one"), self.ids("/a", "two"))
        self.assertNotEqual(self.ids("/a", "one"), self.ids("/b", "one"))

    def test_marker_survives_an_unclear_failure_and_not_a_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = types.SimpleNamespace(export=str(pathlib.Path(tmp) / "e.json"))
            marker = pathlib.Path(args.export + ".dispatched")
            cases = (
                (urllib.error.HTTPError("u", 401, "no", {}, io.BytesIO(b"{}")), False),
                (urllib.error.HTTPError("u", 500, "boom", {}, io.BytesIO(b"{}")), True),
                (urllib.error.URLError("lost"), True),
            )
            for failure, kept in cases:
                marker.unlink(missing_ok=True)
                with self.subTest(failure=str(failure)), mock.patch.object(capy_mod.time, "sleep"), \
                        mock.patch.object(capy_mod.urllib.request, "urlopen", side_effect=failure), \
                        mock.patch("sys.stderr", new_callable=io.StringIO):
                    with self.assertRaises(SystemExit):
                        capy_mod.post_dispatch(args, {"apiKey": "k"}, "/threads", {})
                    self.assertEqual(marker.exists(), kept)


if __name__ == "__main__":
    unittest.main()
