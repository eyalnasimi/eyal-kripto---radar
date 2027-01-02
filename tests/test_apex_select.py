import unittest
from unittest.mock import patch

from apex_select import bullish_as_of, filter_select_events, hourly_trend_index, HOUR_MS
from apex_quality_report import pooled_metrics, screening_gate


def market(n=260):
    return [{"timestamp": i * 900_000, "open": 100 + i * .1,
             "high": 101 + i * .1, "low": 99 + i * .1,
             "close": 100 + i * .1, "volume": 100} for i in range(n)]


class SelectTests(unittest.TestCase):
    def test_incomplete_hour_cannot_affect_regime(self):
        bars = market()
        index = hourly_trend_index(bars)
        ts = 60 * HOUR_MS + 900_000
        self.assertTrue(bullish_as_of(index, ts))
        for b in bars[240:]:
            b.update(open=1, high=2, low=.5, close=1)
        self.assertEqual(bullish_as_of(index, ts), bullish_as_of(hourly_trend_index(bars), ts))

    def test_staleness_and_hourly_warmup(self):
        index = hourly_trend_index(market())
        self.assertFalse(bullish_as_of(index, HOUR_MS))
        self.assertTrue(bullish_as_of(index, 60 * HOUR_MS))
        self.assertFalse(bullish_as_of(index, 90 * HOUR_MS))

    def test_explicit_cost_and_regime_rejections(self):
        bars = market()
        events = [(60 * HOUR_MS, {"risk_pct": .4}), (61 * HOUR_MS, {"risk_pct": 1.0}),
                  (90 * HOUR_MS, {"risk_pct": 1.0})]
        accepted, counts = filter_select_events(bars, bars, events)
        self.assertEqual(len(accepted), 1)
        self.assertAlmostEqual(accepted[0][1]["estimated_friction_r"], .2)
        self.assertEqual(counts, {"input": 3, "regime_rejected": 1, "cost_rejected": 1, "accepted": 1})

    def test_both_asset_and_btc_required(self):
        bars = market()
        with patch("apex_select.hourly_trend_index", side_effect=[([0], [True]), ([0], [False])]):
            accepted, counts = filter_select_events(bars, bars, [(1, {"risk_pct": 1.0})])
        self.assertEqual(accepted, [])
        self.assertEqual(counts["regime_rejected"], 1)


class QualityReportTests(unittest.TestCase):
    def test_outcomes_distinguish_marked_positions_from_target(self):
        trades = [{"net_r": 2, "exit_reason": "TARGET"},
                  {"net_r": -1, "exit_reason": "STOP"},
                  {"net_r": .1, "exit_reason": "END_OF_DATA"}]
        result = pooled_metrics(trades)
        self.assertEqual(result["target_first_pct"], 50)
        self.assertEqual(result["marked_at_window_end"], 1)
        self.assertAlmostEqual(result["profit_factor_r"], 2.1)

    def test_gate_never_authorizes_deployment(self):
        excellent = {"trades": 150, "expectancy_r": .4, "profit_factor_r": 1.8}
        window = {"base": {"pooled": excellent}, "stress": {"pooled": excellent}}
        report = screening_gate({k: window for k in ("full", "prior_90d", "recent_90d")})
        self.assertEqual(report["status"], "PROSPECTIVE_RESEARCH_ONLY")
        self.assertFalse(report["deployment_authorized"])

    def test_gate_rejects_insufficient_samples(self):
        sparse = {"trades": 5, "expectancy_r": .4, "profit_factor_r": 1.8}
        window = {"base": {"pooled": sparse}, "stress": {"pooled": sparse}}
        report = screening_gate({k: window for k in ("full", "prior_90d", "recent_90d")})
        self.assertEqual(report["status"], "REJECT_FOR_DEPLOYMENT")
        self.assertFalse(report["checks"]["sample_size"])


if __name__ == "__main__":
    unittest.main()
