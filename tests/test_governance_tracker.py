import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from scoring_engine import score_stock_30, classify_cluster_promotion
from run_routine import run, load_json, CONFIG_PATH


class TestGovernanceTracker(unittest.TestCase):
    def setUp(self):
        self.rules = load_json(CONFIG_PATH, {})

    def test_scoring_30_range(self):
        res = score_stock_30({
            "per": 5.5,
            "pbr": 0.38,
            "div_yield_pct": 6.5,
            "payout_ratio_pct": 35.0,
            "roe_pct": 19.0,
            "opm_pct": 16.0,
            "debt_ratio_pct": 40.0,
            "has_red_flag": False,
        }, self.rules)
        self.assertEqual(res["total_30"], 30.0)
        self.assertEqual(res["signal"], "STRONG_BUY")

    def test_red_flag_invalidation(self):
        res = score_stock_30({
            "per": 5.5, "pbr": 0.38, "div_yield_pct": 5.0,
            "roe_pct": 15.0, "opm_pct": -2.0, "debt_ratio_pct": 180.0,
            "has_red_flag": True,
        }, self.rules)
        self.assertEqual(res["signal"], "INVALIDATED_CAUTION")
        self.assertIn("OPM_NEGATIVE", res["flags"])
        self.assertIn("HIGH_DEBT", res["flags"])
        self.assertIn("DART_RED_FLAG", res["flags"])

    def test_cluster_promotion(self):
        tier, reasons = classify_cluster_promotion(
            5, [{"report_nm": "주식소각결정"}], self.rules
        )
        self.assertEqual(tier, 1)
        self.assertTrue(any("T1_CATALYST" in r for r in reasons))

    def test_dry_run_end_to_end(self):
        summary = run(mode="close", dry_run=True)
        self.assertGreater(summary["evaluated_count"], 0)
        self.assertTrue(os.path.exists(summary["report_path"]))


if __name__ == "__main__":
    unittest.main()
