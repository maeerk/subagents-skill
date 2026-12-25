import importlib.util
import pathlib
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
QUOTA_PATH = REPO_ROOT / "skills" / "subagents" / "scripts" / "quota-summary.py"

spec = importlib.util.spec_from_file_location("quota_summary", QUOTA_PATH)
qs = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(qs)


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
        res = qs.recommend_lanes(ordered, windows, size="medium", require="read-only", as_of="2026-12-25")
        recs = res["recommendations"]
        by_p = {r["provider"]: r for r in recs}
        self.assertNotIn("capy", by_p)
        self.assertTrue(any(e["provider"] == "capy" for e in res["excluded"]))
        self.assertEqual(recs[0]["provider"], "devin")
        self.assertEqual(by_p["devin"]["recommendedPermission"], "auto")
        self.assertEqual(by_p["codex"]["recommendedPermission"], "auto")
        for p in ("junie", "opencode", "claude"):
            self.assertEqual(by_p[p]["recommendedPermission"], "read-only")
            self.assertIn("-p read-only", by_p[p]["reason"])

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


if __name__ == "__main__":
    unittest.main()
