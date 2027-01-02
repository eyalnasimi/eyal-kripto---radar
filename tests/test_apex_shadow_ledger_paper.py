import copy
import unittest
from apex_shadow_session import (ASSETS,REQUIRED,NATIVE_CHECKS,iso_ms,audit_observation)
from apex_shadow_ledger import make_ledger,lock_rules
from apex_shadow_paper import (FIVE,QUARTER,TEN_MINUTES,entry_check,simulate_one,
                              evaluate_sequence,evaluate_ledger,metric_records)
from apex_trend_guard import HOUR,FOUR_HOUR

def observed(slot,with_candidate=False):
    t=slot+50_000
    asset={"status":"OBSERVED","signal_close_utc":iso_ms(slot),"started_utc":iso_ms(t-3000),
       "decision_utc":iso_ms(t),"elapsed_ms":3000,"signal_age_ms":50_000,"market_quote":100,
       "quote_utc":iso_ms(t-1000),"quote_age_ms":1000,
       "at_signal":{k:"LONG" for k in REQUIRED},"at_decision":{k:"LONG" for k in REQUIRED},
       "native_consistency":{k:1 for k in NATIVE_CHECKS},
       "partial_path_available":True,"models":{"OKX_CORE":{"status":"NO_SETUP"},"OKX_STRUCTURE":{"status":"NO_SETUP"}}}
    rows=[dict(copy.deepcopy(asset),asset=x) for x in ASSETS]
    if with_candidate:
        gate={"eligible":True,"reason":"FRESH","age_ms":50_000}
        rows[0]["models"]["OKX_CORE"]={"status":"SHADOW_ONLY","plan":{"direction":"LONG","signal_close":100,"stop":98,"target2":104},
                       "safety_only":dict(gate),"full_gate":dict(gate)}
    return {"research_only":True,"deployment_authorized":False,"notifications_sent":0,"orders_placed":0,"assets":rows}

def source(slots,missing=(),run_id=1,with_candidate=False):
    windows=[]
    for t in slots:
        if t in missing:continue
        r=observed(t,with_candidate)
        windows.append({"expected_slot_utc":iso_ms(t),"status":"OBSERVED","observation":r,"audit":audit_observation(r,t)})
    return {"run_id":run_id,"artifact_id":run_id,"archive_sha256":"a"*64,"report_sha256":"b"*64,
        "report":{"research_only":True,"deployment_authorized":False,"notifications_sent":0,"orders_placed":0,
                  "completed":not missing,"planned_slots_utc":[iso_ms(t) for t in slots],"windows":windows}}

def bars_fixture():
    return [{"timestamp":i*FIVE,"open":100+i*.02,"high":100+i*.02+.04,
             "low":100+i*.02-.02,"close":100+i*.02+.02,"volume":1} for i in range(120)]

def candidate(slot, bars, direction="LONG",decided=None):
    i=slot//FIVE
    origin=bars[i-1]["close"];sign=1 if direction=="LONG" else -1
    plan={"direction":direction,"signal_close":origin,"stop":origin-sign*2,"target2":origin+sign*4}
    return {"event_id":f"{slot}:BTC:OKX_CORE","asset":"BTC","model":"OKX_CORE","slot_utc":iso_ms(slot),
            "decision_utc":iso_ms(slot+50_000 if decided is None else decided),"window_status":"COVERED","status":"SHADOW_ONLY",
            "admissions":{"safety_only":True,"full_gate":True},"model_snapshot":{"status":"SHADOW_ONLY","plan":plan,
            "safety_only":{"eligible":True},"full_gate":{"eligible":True}}}

def context_fixture():
    out={}
    for venue in ("OKX","BINANCE"):
        for label,tf in (("15M",QUARTER),("1H",HOUR),("4H",FOUR_HOUR)):
            times=list(range(0,120*FIVE+tf,tf));out[venue+"_"+label]=(times,["LONG"]*len(times),tf)
    return out

def funding_fixture():
    return [{"timestamp":0,"rate":0.0001,"mark_open":100},{"timestamp":8*HOUR,"rate":0.0001,"mark_open":100}]

class LedgerTests(unittest.TestCase):
    def test_missing_window_is_preserved_not_backfilled(self):
        src=source((0,QUARTER),missing=(QUARTER,))
        r=make_ledger([src],0,3*QUARTER)
        self.assertEqual(r["summary"]["covered_windows"],1)
        self.assertEqual(r["summary"]["status_counts"],{"NO_SETUP":8,"WINDOW_NOT_COVERED":16})
        self.assertEqual([x["status"] for x in r["windows"]],["COVERED","UNRECORDED_PLANNED","UNOBSERVED"])

    def test_duplicate_window_and_changed_audit_rejected(self):
        a=source((0,));b=source((0,),run_id=2)
        with self.assertRaises(ValueError):make_ledger([a,b],0,QUARTER)
        a["report"]["windows"][0]["audit"]["covered"]=False
        with self.assertRaises(ValueError):make_ledger([a],0,QUARTER)

    def test_prospective_cannot_be_relabelled_without_registration(self):
        s=source((0,))
        with self.assertRaises(ValueError):make_ledger([s],0,QUARTER,study="PROSPECTIVE")
        registry={"rules_sha256":lock_rules(),"registered_utc":iso_ms(-1000),"start_utc":iso_ms(0)}
        with self.assertRaises(ValueError):make_ledger([s],0,QUARTER,study="PROSPECTIVE",registry=registry)

    def test_empty_ledger_does_not_claim_zero_loss(self):
        r=make_ledger([source((0,))],0,QUARTER)
        result=evaluate_ledger(r,None,QUARTER)
        self.assertEqual(result["groups"],[])
        self.assertEqual(result["observed_admissions"],{"safety_only":0,"full_gate":0})
        self.assertIsNone(result["aggregated"]["OKX_CORE:full_gate:base"]["all"]["resolved_only"]["expectancy_r"])

    def test_admission_and_missing_market_evidence_are_not_success(self):
        r=make_ledger([source((0,),with_candidate=True)],0,QUARTER)
        result=evaluate_ledger(r,None,QUARTER)
        self.assertEqual(len(result["groups"]),4)
        self.assertTrue(all(g["metrics"]["incomplete_evidence"]==1 for g in result["groups"]))
        self.assertTrue(all(g["events"][0]["status"]=="DATA_UNAVAILABLE" for g in result["groups"]))

class PaperTests(unittest.TestCase):
    def setUp(self):
        self.bars=bars_fixture();self.slot=60*FIVE;self.cut=80*FIVE
        self.event=candidate(self.slot,self.bars)
        self.ctx=context_fixture();self.funding=funding_fixture()

    def check(self,profile="full_gate",fee=5,slip=5):
        return entry_check(self.event,profile,self.bars,self.ctx,self.cut,fee,slip)

    def test_entry_is_strictly_after_decision_and_never_reprices(self):
        r=self.check();self.assertEqual(r["status"],"READY")
        self.assertEqual(r["entry_ms"],self.slot+FIVE)
        self.assertEqual(self.event["model_snapshot"]["plan"]["signal_close"],self.bars[59]["close"])

    def test_expired_or_unobserved_entry(self):
        self.event["decision_utc"]=iso_ms(self.slot+TEN_MINUTES)
        self.assertEqual(self.check()["reason"],"EXPIRED_BY_PROXY_ENTRY")
        self.event["decision_utc"]=iso_ms(self.slot+50_000)
        self.cut=self.slot+FIVE
        self.assertEqual(self.check()["status"],"PENDING_ENTRY")

    def test_stop_touched_before_next_open_prevents_entry(self):
        self.bars[60]["low"]=self.event["model_snapshot"]["plan"]["stop"]-.1
        self.assertEqual(self.check()["reason"],"LEVEL_ALREADY_TOUCHED")

    def test_trend_must_still_align_at_proxy_entry(self):
        times,states,tf=self.ctx["OKX_4H"]
        self.ctx["OKX_4H"]=(times,["SHORT"]*len(states),tf)
        self.assertEqual(self.check()["reason"],"TREND_NOT_ALIGNED")

    def test_stop_wins_same_candle_and_funding_required(self):
        r=self.check();p=self.event["model_snapshot"]["plan"]
        self.bars[61]["high"]=p["target2"]+1;self.bars[61]["low"]=p["stop"]-1
        v=simulate_one(self.event,r,self.bars,self.funding,self.cut,5,5)
        self.assertEqual(v["status"],"RESOLVED");self.assertEqual(v["exit_reason"],"STOP")
        self.assertLess(v["net_r"],0)
        w=simulate_one(self.event,r,self.bars,None,self.cut,5,5)
        self.assertEqual(w["status"],"WAITING_FUNDING");self.assertNotIn("net_r",w)

    def test_open_mark_is_not_resolved_win(self):
        v=simulate_one(self.event,self.check(),self.bars,self.funding,self.cut,5,5)
        self.assertEqual(v["status"],"OPEN_MARKED")
        m=metric_records([v]);self.assertEqual(m["resolved_only"]["trades"],0)
        self.assertEqual(m["including_open_marks"]["marked_at_window_end"],1)

    def test_same_direction_cooldown_remains_in_force(self):
        p=self.event["model_snapshot"]["plan"]
        self.bars[61]["high"]=p["target2"]+1
        nxt=candidate(self.slot+QUARTER,self.bars)
        out=evaluate_sequence([self.event,nxt],"safety_only",self.bars,self.ctx,self.funding,self.cut,5,5)
        self.assertEqual(out[0]["status"],"RESOLVED")
        self.assertEqual(out[1]["status"],"SKIPPED_COOLDOWN")

if __name__=="__main__":unittest.main()
