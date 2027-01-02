import unittest

from apex_freshness_guard import FIVE,assess_freshness
from apex_scheduler_replay import observations,regular_schedule,synthetic_schedule,read_schedule

PLAN={"direction":"SHORT","signal_close":100,"stop":102,"target2":96}
LONG={"direction":"LONG","signal_close":100,"stop":98,"target2":104}

def assess(plan=PLAN,now=0,quote=100,quote_ms=None,bars=(),trend_ok=True,trend_5m=None,**kw):
    return assess_freshness(plan,0,now,quote,now if quote_ms is None else quote_ms,
                            bars,trend_ok,trend_5m or plan["direction"],**kw)


class FreshnessTests(unittest.TestCase):
    def test_fresh_both_directions(self):
        for plan in (PLAN,LONG):
            self.assertTrue(assess(plan)["eligible"])

    def test_expired_and_future(self):
        self.assertEqual(assess(now=3*FIVE)["reason"],"EXPIRED")
        self.assertEqual(assess(now=-1)["reason"],"FUTURE_SIGNAL")

    def test_stale_or_future_quote(self):
        self.assertEqual(assess(now=FIVE,quote_ms=0)["reason"],"STALE_QUOTE")
        self.assertEqual(assess(now=0,quote_ms=1)["reason"],"STALE_QUOTE")

    def test_block_new_direction_conflict(self):
        self.assertEqual(assess(trend_5m="LONG")["reason"],"TREND_NOT_ALIGNED")
        self.assertEqual(assess(trend_ok=False)["reason"],"TREND_NOT_ALIGNED")

    def test_missing_or_future_completed_bar(self):
        self.assertEqual(assess(now=FIVE)["reason"],"MISSING_OR_FUTURE_PATH")
        self.assertEqual(assess(bars=[{"timestamp":0,"high":101,"low":99}])["reason"],"MISSING_OR_FUTURE_PATH")

    def test_stop_or_target_touched_before_delayed_entry(self):
        for h,l in ((102,99),(101,96)):
            self.assertEqual(assess(now=FIVE,bars=[{"timestamp":0,"high":h,"low":l}])["reason"],"LEVEL_ALREADY_TOUCHED")

    def test_price_drift_both_directions(self):
        for p in (99.4,100.6):
            self.assertEqual(assess(quote=p)["reason"],"PRICE_DRIFT")
        self.assertEqual(assess(quote=102)["reason"],"PRICE_OUTSIDE_PLAN")

    def test_net_reward_risk_not_inflated(self):
        safe=assess(quote=99.8)
        self.assertTrue(safe["eligible"])
        self.assertLess(safe["net_rr"],2)
        self.assertEqual(assess(quote=99.55)["reason"],"INSUFFICIENT_NET_RR")

    def test_partial_path_required_and_stop_touch_blocks(self):
        self.assertEqual(assess(now=60_000)["reason"],"MISSING_CURRENT_PATH")
        self.assertEqual(assess(now=60_000,partial_range=(102,99))["reason"],"LEVEL_ALREADY_TOUCHED")
        self.assertTrue(assess(now=60_000,partial_range=(100.1,99.9))["eligible"])

    def test_quote_must_match_current_range(self):
        self.assertEqual(assess(now=60_000,quote=100,partial_range=(99.9,99))["reason"],"QUOTE_PATH_MISMATCH")

    def test_exploratory_ablation_keeps_hard_safety(self):
        self.assertTrue(assess(quote=99.4,enforce_price_quality=False)["eligible"])
        self.assertEqual(assess(now=3*FIVE,enforce_price_quality=False)["reason"],"EXPIRED")
        self.assertEqual(assess(trend_5m="LONG",enforce_price_quality=False)["reason"],"TREND_NOT_ALIGNED")

    def test_nonfinite_or_bad_geometry(self):
        self.assertEqual(assess(quote=float("nan"))["reason"],"INVALID_PLAN")
        self.assertEqual(assess(plan={**PLAN,"stop":99})["reason"],"INVALID_PLAN")

    def test_delay_cannot_change_plan(self):
        plan=dict(PLAN)
        result=assess(now=FIVE,bars=[{"timestamp":0,"high":100.2,"low":99.8}])
        self.assertTrue(result["eligible"])
        self.assertEqual(plan,PLAN)


class ScheduleTests(unittest.TestCase):
    def test_failed_run_is_missing_and_wrap_is_monotonic(self):
        pat=[(10,2,True),(20,2,False)]
        self.assertEqual(list(synthetic_schedule(pat,0,65)),[(0,2),(30,32),(60,62)])

    def test_regular_latency(self):
        self.assertEqual(list(regular_schedule(0,16*60_000,every_minutes=15)),[(0,120_000)])

    def test_only_latest_signal_at_start_no_catchup(self):
        bars=[{"timestamp":i*FIVE,"open":100,"high":100.1,"low":99.9,"close":100,"volume":1} for i in range(15)]
        idx={r["timestamp"]:i for i,r in enumerate(bars)}
        events=[(0,PLAN),(3*FIVE,PLAN)]
        accepted,d,ages=observations([(6*FIVE,6*FIVE),(9*FIVE,9*FIVE)],events,idx,bars,{},guard=False,fee=5,slip=5)
        self.assertEqual(accepted,[])
        self.assertEqual(d["not_observed"],2)

    def test_round_up_and_deduplicate_original_signal(self):
        bars=[{"timestamp":i*FIVE,"open":100,"high":100.1,"low":99.9,"close":100,"volume":1} for i in range(9)]
        idx={r["timestamp"]:i for i,r in enumerate(bars)}
        accepted,d,ages=observations([(0,120_000),(FIVE,FIVE+120_000)],[(0,PLAN)],idx,bars,{},guard=False,fee=5,slip=5)
        self.assertEqual(accepted,[(FIVE,PLAN)])
        self.assertEqual(d["duplicate_observation"],1)
        self.assertEqual(ages,[5])


if __name__=="__main__":unittest.main()
