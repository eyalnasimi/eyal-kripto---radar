import unittest

from apex_trend_guard import (QUARTER,HOUR,FOUR_HOUR,closed_trend_index,
                              trend_as_of,build_trend_context,assess_direction,filter_directional_events)
from apex_okx_directional import only_direction,leave_one_out,weekly_windows


def market(n=1000,step=.05):
    return [{"timestamp":i*QUARTER,"open":100+i*step,"high":100+i*step+.1,
             "low":100+i*step-.1,"close":100+i*step,"volume":100} for i in range(n)]


class GuardTests(unittest.TestCase):
    def test_unclosed_four_hour_bar_cannot_reverse_direction(self):
        rows=market()
        decision=60*FOUR_HOUR+QUARTER
        before=trend_as_of(closed_trend_index(rows,FOUR_HOUR),decision)
        self.assertEqual(before,"LONG")
        for b in rows[60*16:]:
            b.update(open=1,high=2,low=.5,close=1)
        after=trend_as_of(closed_trend_index(rows,FOUR_HOUR),decision)
        self.assertEqual(after,before)

    def test_reject_short_when_four_hour_bullish_even_if_low_tf_bearish(self):
        context={k:([0],["SHORT"],tf) for k,tf in (
            ("OKX_15M",QUARTER),("OKX_1H",HOUR),("OKX_4H",FOUR_HOUR),
            ("BINANCE_15M",QUARTER),("BINANCE_1H",HOUR),("BINANCE_4H",FOUR_HOUR))}
        context["OKX_4H"]=([0],["LONG"],FOUR_HOUR)
        result=assess_direction(context,0,"SHORT")
        self.assertFalse(result["eligible"])
        self.assertEqual(result["status"],"CONFLICT")
        self.assertEqual(result["conflicts"],["OKX_4H"])

    def test_all_timeframes_must_agree_and_stale_data_rejected(self):
        rows=market()
        ctx=build_trend_context(rows,rows)
        t=61*FOUR_HOUR
        self.assertTrue(assess_direction(ctx,t,"LONG")["eligible"])
        self.assertFalse(assess_direction(ctx,t+100*FOUR_HOUR,"LONG")["eligible"])
        self.assertFalse(assess_direction({k:v for k,v in ctx.items() if k!="BINANCE_4H"},t,"LONG")["eligible"])

    def test_neutral_is_not_confirmation(self):
        context={k:([0],["NEUTRAL"],tf) for k,tf in (
            ("OKX_15M",QUARTER),("OKX_1H",HOUR),("OKX_4H",FOUR_HOUR),
            ("BINANCE_15M",QUARTER),("BINANCE_1H",HOUR),("BINANCE_4H",FOUR_HOUR))}
        self.assertEqual(assess_direction(context,0,"LONG")["status"],"NEUTRAL")

    def test_filter_keeps_only_matches_with_diagnostics(self):
        rows=market()
        ctx=build_trend_context(rows,rows);t=61*FOUR_HOUR
        kept,diag=filter_directional_events([(t,{"direction":"LONG"}),(t,{"direction":"SHORT"})],ctx)
        self.assertEqual(len(kept),1)
        self.assertEqual(diag["status_counts"],{"ALIGNED":1,"CONFLICT":1})
        self.assertEqual(diag["opposite_trend_counts_by_timeframe"]["OKX_4H"],1)


class DirectionalTests(unittest.TestCase):
    def test_direction_filter_precedes_execution(self):
        events={"BTC":[(0,{"direction":"LONG"}),(1,{"direction":"SHORT"})]}
        self.assertEqual(only_direction(events,"SHORT"),{"BTC":[(1,{"direction":"SHORT"})]})

    def test_leave_one_out_weights_by_trade_count(self):
        r=leave_one_out({"A":{"trades":10,"expectancy_r":.1},
                         "B":{"trades":5,"expectancy_r":-.2},
                         "C":{"trades":20,"expectancy_r":.5}})
        self.assertAlmostEqual(r["A"]["expectancy_r"],.36)
        self.assertAlmostEqual(r["C"]["expectancy_r"],0)


if __name__=="__main__":unittest.main()
