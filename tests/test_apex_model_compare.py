import unittest

from apex_model_compare import (FIVE, QUARTER, check_aggregation, filter_observation_slots,
                                prepare_delayed_events, normalize_to_planned_r,
                                phase_summary, screen, evaluate)


def bar(i, o=100.0, h=101.0, l=99.0, c=100.0, v=10.0):
    return {"timestamp": i * FIVE, "open": o, "high": h, "low": l,
            "close": c, "volume": v}


def signal(direction="LONG"):
    return {"direction": direction, "signal_close": 100, "stop": 95 if direction=="LONG" else 105,
            "target1": 110 if direction=="LONG" else 90,
            "target2": 115 if direction=="LONG" else 85, "stage": "CONFIRMED"}


class ComparisonTests(unittest.TestCase):
    def test_aggregation_verifies_ohlcv(self):
        five = [bar(i) for i in range(180)]
        fifteen = [{**bar(i * 3), "volume": 30} for i in range(60)]
        self.assertEqual(check_aggregation(five, fifteen), 60)
        fifteen[-1]["volume"] = 31
        with self.assertRaisesRegex(ValueError, "volume"):
            check_aggregation(five, fifteen)

    def test_each_sparse_phase_partitions_slots(self):
        events = [(i*QUARTER, signal()) for i in range(12)]
        phases = [filter_observation_slots(events, 45, p) for p in range(3)]
        self.assertEqual(sorted(t for group in phases for t, _ in group), [i*QUARTER for i in range(12)])
        self.assertEqual([len(group) for group in phases], [4, 4, 4])

    def test_stale_touch_during_wait_is_canceled_both_directions(self):
        for direction, high, low in (("LONG", 116, 99), ("LONG", 101, 94),
                                    ("SHORT", 106, 99), ("SHORT", 101, 84)):
            bars = [bar(0), bar(1,h=high,l=low), bar(2)]
            out, diag = prepare_delayed_events(bars, [(FIVE, signal(direction))], 5)
            self.assertEqual(out, [])
            self.assertEqual(diag["stale_before_entry"], 1)

    def test_wait_does_not_read_entry_bar_future_range(self):
        events = [(FIVE, signal())]
        bars = [bar(0), bar(1), bar(2, h=116, l=94)]
        out, diag = prepare_delayed_events(bars, events, 5)
        self.assertEqual(out, [(2*FIVE, events[0][1])])
        self.assertEqual(diag["stale_before_entry"], 0)

    def test_invalid_delay_and_outside_window(self):
        with self.assertRaises(ValueError):
            prepare_delayed_events([bar(0)], [(0, signal())], 3)
        out, d = prepare_delayed_events([bar(0)], [(0, signal())], 5)
        self.assertEqual(out, [])
        self.assertEqual(d["outside_window"], 1)

    def test_normalization_uses_fixed_signal_risk(self):
        bars = [bar(0), bar(1)]
        trades = [{"entry_index": 1, "entry": 105, "net_return_pct": 10/105*100, "net_r": 1}]
        out = normalize_to_planned_r(trades, bars, [(FIVE, signal())])
        self.assertAlmostEqual(out[0]["net_r"], 2.0)
        self.assertEqual(out[0]["actual_entry_r"], 1)

    def test_end_to_end_same_bar_stop_first_and_diagnostics(self):
        data = {"TEST": [bar(0),bar(1,h=116,l=94),bar(2)]}
        events = {"TEST": [(0, signal())]}
        r = evaluate(data, events, 0, 3*FIVE, fee=0, slip=0)
        self.assertEqual(r["pooled"]["stop_hits"], 1)
        self.assertEqual(r["diagnostics"]["observed"], 1)
        self.assertEqual(r["pooled"]["expectancy_r"], -1.0)

    def test_sparse_phases_are_not_pooled(self):
        phases = [{"pooled":{"trades": 1,"expectancy_r": 1},"diagnostics":{"observed": 2}},
                  {"pooled":{"trades": 2,"expectancy_r": -1},"diagnostics":{"observed": 3}}]
        r = phase_summary(phases)
        self.assertEqual(r["max_trades"], 2)
        self.assertEqual(r["min_expectancy_r"], -1)
        self.assertFalse(r["all_phases_positive"])

    def test_gate_rejects_stress_and_never_deploys(self):
        good = {"pooled": {"trades": 101,"expectancy_r": .2,"profit_factor_r": 1.4}}
        sparse = {"all_phases_positive": True}
        result = {k: good for k in ("ideal","cost_stress","delay_5m","delay_15m",
                   "combined_stress","early_half","recent_half")}
        result.update(sparse_45m=sparse,sparse_60m=sparse)
        self.assertEqual(screen(result)["status"], "ELIGIBLE_FOR_PROSPECTIVE_RESEARCH_ONLY")
        self.assertFalse(screen(result)["deployment_authorized"])
        result["delay_15m"] = {"pooled":{"expectancy_r": -0.1}}
        self.assertEqual(screen(result)["status"], "REJECT_FOR_DEPLOYMENT")


if __name__ == "__main__":
    unittest.main()
