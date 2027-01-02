import unittest
from urllib.parse import urlsplit,parse_qs
from unittest.mock import patch

from apex_shadow_scan import (ASSETS,FIVE,HOUR,FOUR_HOUR,QUARTER,assess_snapshot,closed_slice,
                              verify_native,parse_okx,parse_binance,observe_asset,get_market)


def five_bars(n):
    return [{"timestamp":i*FIVE,"open":100+i*.01,"high":100+i*.01+.02,
             "low":100+i*.01-.01,"close":100+i*.01+.01,"volume":1} for i in range(n)]


def aggregate(rows,tf):
    count=tf//FIVE;out=[]
    for i in range(0,len(rows)-count+1,count):
        xs=rows[i:i+count]
        out.append({"timestamp":xs[0]["timestamp"],"open":xs[0]["open"],"close":xs[-1]["close"],
                    "high":max(x["high"] for x in xs),"low":min(x["low"] for x in xs),
                    "volume":sum(x["volume"] for x in xs)})
    return out


def synthetic_snapshot():
    # At least 60 completely aligned 4h bars; decision two minutes into the next 5m.
    n=64*48;bars=five_bars(n)
    start=n*FIVE;now=start+120_000
    data={"OKX_5M":bars[-100:]}
    for tf,label in ((QUARTER,"15M"),(HOUR,"1H"),(FOUR_HOUR,"4H")):
        a=aggregate(bars,tf)[-100:]
        data["OKX_"+label]=a;data["BINANCE_"+label]=a
    quote=100+n*.01
    part={"timestamp":start,"open":quote,"high":quote+.02,"low":quote-.02,"close":quote,"volume":1}
    return start,now,data,quote,now-500,part,now-100


class ShadowTests(unittest.TestCase):
    def test_only_closed_and_exact_fresh_bar(self):
        rows=five_bars(80)
        self.assertEqual(closed_slice(rows,FIVE,70*FIVE)[-1]["timestamp"],69*FIVE)
        with self.assertRaises(ValueError):closed_slice(rows,FIVE,81*FIVE)

    def test_native_price_inconsistency_fails_closed(self):
        rows=five_bars(81);q=aggregate(rows,QUARTER)
        self.assertEqual(verify_native(rows,q,FIVE,QUARTER),27)
        q[0]["close"]+=1
        with self.assertRaises(ValueError):verify_native(rows,q,FIVE,QUARTER)

    def test_public_snapshot_and_wrong_direction_block(self):
        s=synthetic_snapshot();p=s[3]
        wrong={"direction":"SHORT","signal_close":p,"stop":p+2,"target2":p-4}
        with patch("apex_shadow_scan.okx_signal",return_value=wrong),patch("apex_shadow_scan.structure_signal",return_value=None):
            r=assess_snapshot("BTC",*s)
        self.assertEqual(r["status"],"OBSERVED")
        self.assertTrue(all(x=="LONG" for x in r["at_signal"].values()))
        self.assertEqual(r["models"]["OKX_CORE"]["reason"],"SIGNAL_TREND_NOT_ALIGNED")
        self.assertEqual(r["models"]["OKX_STRUCTURE"]["status"],"NO_SETUP")

    def test_valid_shadow_plan_is_not_a_notification(self):
        s=synthetic_snapshot();p=s[3]
        plan={"direction":"LONG","signal_close":p,"stop":p-3,"target2":p+6}
        with patch("apex_shadow_scan.okx_signal",return_value=plan),patch("apex_shadow_scan.structure_signal",return_value=None):
            r=assess_snapshot("BTC",*s)
        self.assertEqual(r["models"]["OKX_CORE"]["status"],"SHADOW_ONLY")
        self.assertTrue(r["models"]["OKX_CORE"]["full_gate"]["eligible"])
        self.assertNotIn("telegram",r)

    def test_reject_current_quote_path_or_data_staleness(self):
        s=list(synthetic_snapshot());s[4]=s[1]-61_000
        with self.assertRaises(ValueError):assess_snapshot("BTC",*s)
        s=list(synthetic_snapshot());s[5]=None
        with self.assertRaises(ValueError):assess_snapshot("BTC",*s)
        s=list(synthetic_snapshot());s[2]["OKX_5M"]=s[2]["OKX_5M"][:-1]
        with self.assertRaises(ValueError):assess_snapshot("BTC",*s)

    def test_okx_confirmed_and_current_parsed_separately(self):
        xs=five_bars(66)
        raw=[[str(x["timestamp"]),str(x["open"]),str(x["high"]),str(x["low"]),str(x["close"]),"1","1","1","1" if i<65 else "0"] for i,x in enumerate(xs)]
        rows,p=parse_okx({"code":"0","data":raw[::-1]},FIVE,65*FIVE+1000)
        self.assertEqual(len(rows),65);self.assertEqual(p["timestamp"],65*FIVE)
        with self.assertRaises(ValueError):parse_okx({"code":"0","data":raw+[raw[-1]]},FIVE,65*FIVE+1000)

    def test_binance_uses_closed_bars_only(self):
        xs=five_bars(66)
        raw=[[x["timestamp"],x["open"],x["high"],x["low"],x["close"],1,x["timestamp"]+FIVE-1,1] for x in xs]
        rows=parse_binance(raw,FIVE,65*FIVE+1000)
        self.assertEqual(len(rows),65)
        raw[0][6]+=1
        with self.assertRaises(ValueError):parse_binance(raw,FIVE,65*FIVE+1000)

    def test_end_to_end_mock_public_endpoints_and_no_credentials(self):
        started,now,series,quote,quote_ms,partial,_=synthetic_snapshot()
        calls=[]
        def fetch(url):
            u=urlsplit(url);q=parse_qs(u.query);calls.append((u.hostname,u.path))
            self.assertNotIn("apiKey",q)
            if u.path.endswith("/ticker"):
                return {"code":"0","data":[{"instId":"BTC-USDT-SWAP","last":str(quote),"ts":str(quote_ms)}]}
            okx=u.hostname=="www.okx.com"
            label=q["bar" if okx else "interval"][0].upper()
            rows=series[("OKX_" if okx else "BINANCE_")+label]
            if okx:
                raw=[[str(r["timestamp"]),str(r["open"]),str(r["high"]),str(r["low"]),str(r["close"]),str(r["volume"]),"0","0","1"] for r in rows]
                if label=="5M":raw.append([str(partial["timestamp"]),str(partial["open"]),str(partial["high"]),str(partial["low"]),str(partial["close"]),"1","0","0","0"])
                return {"code":"0","data":raw[::-1]}
            tf={"15M":QUARTER,"1H":HOUR,"4H":FOUR_HOUR}[label]
            return [[r["timestamp"],r["open"],r["high"],r["low"],r["close"],1,r["timestamp"]+tf-1,r["volume"]] for r in rows]
        r=observe_asset("BTC",fetch=fetch,clock=lambda:now)
        self.assertEqual(r["status"],"OBSERVED")
        self.assertEqual(len(calls),8)
        self.assertEqual({h for h,_ in calls},{"www.okx.com","data-api.binance.vision"})
        self.assertTrue(all(x=="LONG" for x in r["at_signal"].values()))

    def test_api_failure_does_not_make_signal(self):
        with patch("apex_shadow_scan.get_market",side_effect=RuntimeError("test failure")):
            v=observe_asset("BTC",clock=lambda:0)
        self.assertEqual(v["status"],"DATA_UNAVAILABLE")
        self.assertNotIn("models",v)


if __name__=="__main__":unittest.main()
