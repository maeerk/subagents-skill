import importlib.util
import pathlib
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
QUOTA_PATH = REPO_ROOT / "skills" / "subagents" / "scripts" / "quota-summary.py"

spec = importlib.util.spec_from_file_location("quota_summary", QUOTA_PATH)
qs = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(qs)

devin_spec = importlib.util.spec_from_file_location("devin_client", QUOTA_PATH.with_name("devin-acp-client.py"))
devin_mod = importlib.util.module_from_spec(devin_spec)
assert devin_spec.loader is not None
devin_spec.loader.exec_module(devin_mod)


def make_fixture():
    ordered = {
        "claude": {
            "available": True,
            "windows": [
                {"name": "five_hour", "remainingPercent": 80.0},
                {"name": "seven_day", "remainingPercent": 38.0, "resetAt": "2026-12-28T06:00:00Z"},
            ],
        },
        "codex": {
            "available": True,
            "windows": [
                {"name": "primary", "remainingPercent": 65.0, "resetAt": "2027-01-10T00:00:00Z"},
            ],
        },
        "devin": {
            "available": True,
            "windows": [
                {"name": "daily", "remainingPercent": 90.0},
                {"name": "weekly", "remainingPercent": 50.0, "resetAt": "2026-12-29T00:00:00Z"},
            ],
        },
        "gemini": {
            "available": False,
            "reason": "agy timed out",
            "windows": [],
        },
        "junie": {
            "available": True,
            "authenticated": True,
            "defaultModel": "junie-lite",
            "windows": [],
        },
        "capy": {
            "available": True,
            "credits": {"balance": 5.0},
            "windows": [],
        },
        "opencode": {
            "available": True,
            "zenAvailable": True,
            "limitReached": False,
            "byokFreeRoutes": ["freeai"],
            "windows": [],
        },
    }
    windows = [
        {"provider": "claude", "window": "five_hour", "remainingPercent": 80.0, "windowClass": "short", "dailyBudgetPercent": None},
        {"provider": "claude", "window": "seven_day", "remainingPercent": 38.0, "windowClass": "long", "dailyBudgetPercent": 13.0},
        {"provider": "codex", "window": "primary", "remainingPercent": 65.0, "windowClass": "long", "dailyBudgetPercent": 4.0},
        {"provider": "devin", "window": "daily", "remainingPercent": 90.0, "windowClass": "short", "dailyBudgetPercent": None},
        {"provider": "devin", "window": "weekly", "remainingPercent": 50.0, "windowClass": "long", "dailyBudgetPercent": 12.5},
    ]
    return ordered, windows


def fake_security_resolver(engine, profile):
    supported = engine != "capy"
    return {
        "supported": supported,
        "errors": [] if supported else ["full disk access"],
        "nativePermission": "read-only" if supported else None,
        "dimensions": {
            "writeAccess": {
                "level": "provider_enforced" if supported else "unsupported",
                "mechanism": "test resolver",
                "notes": "test enforcement note",
            }
        },
    }


class TestQuotaRecommend(unittest.TestCase):
    def test_free_before_subscription_before_unknown(self):
        ordered, windows = make_fixture()
        res = qs.recommend_lanes(ordered, windows, size="medium", as_of="2026-12-25")
        recs = res["recommendations"]
        providers = [r["provider"] for r in recs]
        self.assertEqual(providers[:4], ["devin", "junie", "capy", "opencode"])
        self.assertEqual(providers[4:6], ["codex", "claude"])
        self.assertEqual(providers[-1], "gemini")
        self.assertEqual(recs[-1]["tier"], "unknown")
        self.assertFalse(recs[-1]["quotaKnown"])
        self.assertIn("quota unknown", recs[-1]["reason"])
        self.assertIn("1 concurrent lane", recs[0]["reason"])
        self.assertIn("2026-12-31", recs[1]["reason"])

    def test_require_read_only_excludes_capy_and_sets_perms(self):
        ordered, windows = make_fixture()
        res = qs.recommend_lanes(ordered, windows, size="medium", require="read-only", as_of="2026-12-25", security_resolver=fake_security_resolver)
        recs = res["recommendations"]
        by_p = {r["provider"]: r for r in recs}
        self.assertNotIn("capy", by_p)
        self.assertTrue(any(e["provider"] == "capy" for e in res["excluded"]))
        self.assertEqual(recs[0]["provider"], "devin")
        for p in ("devin", "codex", "junie", "opencode", "claude"):
            self.assertEqual(by_p[p]["recommendedPermission"], "read-only")
            self.assertEqual(by_p[p]["recommendedSecurityProfile"], "read-only")
            self.assertEqual(by_p[p]["securityEnforcement"], "provider_enforced")
            self.assertEqual(by_p[p]["securityEnforcementOwner"], "execution-layer")
            self.assertIn("--security-profile read-only", by_p[p]["reason"])
        self.assertEqual(res["query"]["securityEnforcementOwner"], "execution-layer")

    def test_proprietary_excludes_capy_and_opencode(self):
        ordered, windows = make_fixture()
        res = qs.recommend_lanes(ordered, windows, size="medium", proprietary=True, as_of="2026-12-25")
        providers = [r["provider"] for r in res["recommendations"]]
        self.assertNotIn("capy", providers)
        self.assertNotIn("opencode", providers)
        excluded = {e["provider"] for e in res["excluded"]}
        self.assertTrue({"capy", "opencode"}.issubset(excluded))

    def test_junie_lite_promo_deadline_demotes_after_2026_12_31(self):
        ordered, windows = make_fixture()
        pre = qs.recommend_lanes(ordered, windows, size="small", as_of="2026-12-31")
        pre_junie = next(r for r in pre["recommendations"] if r["provider"] == "junie")
        self.assertEqual(pre_junie["tier"], "free")
        self.assertTrue(pre_junie["quotaKnown"])

        post = qs.recommend_lanes(ordered, windows, size="small", as_of="2027-01-02")
        post_junie = next(r for r in post["recommendations"] if r["provider"] == "junie")
        self.assertEqual(post_junie["tier"], "unknown")
        self.assertFalse(post_junie["quotaKnown"])
        self.assertIn("quota unknown", post_junie["reason"])
        self.assertIn("2026-12-31", post_junie["reason"])

    def test_exhausted_window_and_opencode_limit_excluded(self):
        ordered, windows = make_fixture()
        ordered["opencode"] = {"available": False, "zenAvailable": False, "limitReached": True, "byokFreeRoutes": [], "windows": []}
        windows.append({"provider": "claude", "window": "five_hour", "remainingPercent": 0.0, "windowClass": "short", "dailyBudgetPercent": None})
        res = qs.recommend_lanes(ordered, windows, size="medium", as_of="2026-12-25")
        excluded = {e["provider"]: e["reason"] for e in res["excluded"]}
        self.assertIn("claude", excluded)
        self.assertIn("opencode", excluded)
        self.assertIn("exhausted", excluded["claude"])

    def test_large_size_prefers_devin_max_and_capy_over_junie(self):
        ordered, windows = make_fixture()
        res = qs.recommend_lanes(ordered, windows, size="large", as_of="2026-12-25")
        recs = res["recommendations"]
        self.assertEqual([r["provider"] for r in recs[:4]], ["devin", "capy", "junie", "opencode"])
        self.assertEqual(recs[0]["model"], "swe-2-1-max")

    def test_opencode_falls_back_to_byok_when_zen_capped(self):
        ordered, windows = make_fixture()
        ordered["opencode"] = {
            "available": True,
            "zenAvailable": False,
            "limitReached": True,
            "byokFreeRoutes": ["freeai"],
            "windows": [],
        }
        res = qs.recommend_lanes(ordered, windows, size="small", as_of="2026-12-25")
        oc = next(r for r in res["recommendations"] if r["provider"] == "opencode")
        self.assertEqual(oc["tier"], "free")
        self.assertEqual(oc["model"], "freeai/auto/coding:free")

    def test_unknown_subscription_windows_ranked_last(self):
        ordered, windows = make_fixture()
        ordered["codex"] = {"available": True, "windows": []}
        windows = [w for w in windows if w["provider"] != "codex"]
        res = qs.recommend_lanes(ordered, windows, size="medium", as_of="2026-12-25")
        codex = next(r for r in res["recommendations"] if r["provider"] == "codex")
        self.assertEqual(codex["tier"], "unknown")
        self.assertFalse(codex["quotaKnown"])
        self.assertIn("quota unknown", codex["reason"])

    def _find(self, res, provider):
        return next(r for r in res["recommendations"] if r["provider"] == provider)

    def test_expired_reading_is_unknown_not_headroom(self):
        ordered, windows = make_fixture()
        windows = [w for w in windows if w["provider"] != "claude"]
        # A cached five-hour window alone must not stand in for the expired weekly one.
        windows += [
            {"provider": "claude", "window": "five_hour", "remainingPercent": 100.0, "windowClass": "short", "dailyBudgetPercent": None},
            {"provider": "claude", "window": "seven_day", "remainingPercent": 94.0, "resetAt": "2026-12-21T06:00:00Z", "windowClass": "long", "dailyBudgetPercent": None},
        ]
        res = qs.recommend_lanes(ordered, windows, size="medium", as_of="2026-12-25")
        claude = self._find(res, "claude")
        self.assertEqual(claude["tier"], "unknown")
        self.assertIsNone(claude["headroomPercent"])
        self.assertIn("quota unknown (cached reading expired; use --refresh)", claude["reason"])

    def test_expired_reading_found_via_payload_unix_reset(self):
        ordered, windows = make_fixture()
        ordered["codex"]["windows"] = [{"name": "primary", "remainingPercent": 65.0, "resetAtUnix": 1766000000}]
        res = qs.recommend_lanes(ordered, windows, size="medium", as_of="2026-12-25")
        self.assertEqual(self._find(res, "codex")["tier"], "unknown")

    def test_expired_exhausted_window_does_not_exclude(self):
        ordered, windows = make_fixture()
        windows.append({"provider": "claude", "window": "five_hour_old", "remainingPercent": 0.0, "resetAt": "2026-12-24T00:00:00Z", "windowClass": "short", "dailyBudgetPercent": None})
        res = qs.recommend_lanes(ordered, windows, size="medium", as_of="2026-12-25")
        self.assertEqual(self._find(res, "claude")["headroomPercent"], 38.0)

    def test_old_reading_states_its_age(self):
        ordered, windows = make_fixture()
        ordered["claude"]["fetchedAt"] = "2026-12-24T04:00:00Z"
        ordered["codex"]["fetchedAt"] = "2026-12-24T23:50:00Z"
        res = qs.recommend_lanes(ordered, windows, size="medium", as_of="2026-12-25")
        self.assertIn("reading 20h old; use --refresh", self._find(res, "claude")["reason"])
        self.assertNotIn("old", self._find(res, "codex")["reason"])

    def test_gemini_headroom_ignores_claude_gpt_pool(self):
        ordered, windows = make_fixture()
        ordered["gemini"] = {"available": True, "windows": []}
        windows += [
            {"provider": "gemini", "window": "gemini:weekly", "remainingPercent": 90.0, "windowClass": "long", "dailyBudgetPercent": 15.0},
            {"provider": "gemini", "window": "claude-gpt:weekly", "remainingPercent": 0.0, "windowClass": "long", "dailyBudgetPercent": 0.0},
        ]
        gemini = self._find(qs.recommend_lanes(ordered, windows, size="medium", as_of="2026-12-25"), "gemini")
        self.assertEqual(gemini["headroomPercent"], 90.0)
        self.assertIn("15.0%/d", gemini["reason"])

    def test_opencode_kilo_alone_is_not_a_working_fallback(self):
        ordered, windows = make_fixture()
        ordered["opencode"] = {"available": True, "zenAvailable": False, "limitReached": True, "byokFreeRoutes": ["kilo"], "windows": []}
        oc = self._find(qs.recommend_lanes(ordered, windows, size="medium", as_of="2026-12-25"), "opencode")
        self.assertEqual(oc["tier"], "unknown")
        self.assertFalse(oc["quotaKnown"])
        self.assertNotIn("/auto", oc["model"])

    def test_devin_without_windows_is_unknown(self):
        ordered, windows = make_fixture()
        ordered["devin"] = {"available": True, "windows": []}
        windows = [w for w in windows if w["provider"] != "devin"]
        res = qs.recommend_lanes(ordered, windows, size="medium", as_of="2026-12-25")
        self.assertEqual(self._find(res, "devin")["tier"], "unknown")
        self.assertNotEqual(res["recommendations"][0]["provider"], "devin")

    def test_devin_used_up_window_stays_listed_last_with_note(self):
        ordered, windows = make_fixture()
        for w in windows:
            if w["provider"] == "devin" and w["window"] == "weekly":
                w["remainingPercent"] = 0.0
        res = qs.recommend_lanes(ordered, windows, size="medium", as_of="2026-12-25")
        last = res["recommendations"][-1]
        self.assertEqual(last["provider"], "devin")
        self.assertEqual(last["headroomPercent"], 0.0)
        self.assertTrue(last["quotaKnown"])
        self.assertIn("weekly quota used up; free swe models may still work", last["reason"])
        self.assertNotIn("devin", {e["provider"] for e in res["excluded"]})


class TestDevinQuotaReader(unittest.TestCase):
    def _windows(self, plan_status):
        payload = devin_mod._normalize_devin_quota({"userStatus": {"planStatus": plan_status}}, "2026-12-25T00:00:00Z")
        return {w["name"]: w["remainingPercent"] for w in payload["windows"]}

    def test_reset_without_percentage_means_used_up(self):
        # The service omits zero values: only the reset time arrives once a window is empty.
        self.assertEqual(
            self._windows({"dailyQuotaRemainingPercent": 100, "dailyQuotaResetAtUnix": "1798272000",
                           "weeklyQuotaResetAtUnix": "1798358400"}),
            {"daily": 100.0, "weekly": 0.0},
        )

    def test_window_absent_entirely_stays_absent(self):
        self.assertEqual(
            self._windows({"dailyQuotaRemainingPercent": 64, "dailyQuotaResetAtUnix": "1798272000"}),
            {"daily": 64.0},
        )
        self.assertEqual(self._windows({}), {})


if __name__ == "__main__":
    unittest.main()
