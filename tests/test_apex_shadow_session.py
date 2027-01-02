import copy
import json
import tempfile
import unittest
from pathlib import Path

from apex_shadow_session import (ASSETS,REQUIRED,NATIVE_CHECKS,GRACE_MS,QUARTER,
                                 audit_observation,first_slot,wait_until,run_session,iso_ms)


def sample(slot=0,age=60_000):
    t=slot+age
    a={"status":"OBSERVED","signal_close_utc":iso_ms(slot),"started_utc":iso_ms(t-3000),
       "decision_utc":iso_ms(t),"elapsed_ms":3000,"signal_age_ms":age,"market_quote":100,
       "quote_utc":iso_ms(t-1000),"quote_age_ms":1000,
       "at_signal":{k:"LONG" for k in REQUIRED},"at_decision":{k:"LONG" for k in REQUIRED},
       "native_consistency":{k:1 for k in NATIVE_CHECKS},
       "partial_path_available":True,"models":{"OKX_CORE":{"status":"NO_SETUP"},"OKX_STRUCTURE":{"status":"NO_SETUP"}}}
    return {"research_only":True,"deployment_authorized":False,"notifications_sent":0,"orders_placed":0,
            "assets":[dict(copy.deepcopy(a),asset=x) for x in ASSETS]}


def candidate(age=60_000):
    gate={"eligible":True,"reason":"FRESH","age_ms":age}
    return {"status":"SHADOW_ONLY","plan":{"direction":"LONG","signal_close":100,"stop":98,"target2":104},
            "safety_only":dict(gate),"full_gate":dict(gate)}


class ShadowSessionTests(unittest.TestCase):
    def test_next_slot_and_grace_alignment(self):
        self.assertEqual(first_slot(0),0)
        self.assertEqual(first_slot(GRACE_MS),0)
        self.assertEqual(first_slot(GRACE_MS+1),QUARTER)
        self.assertEqual(first_slot(2*QUARTER+1),2*QUARTER)

    def test_four_assets_timely(self):
        a=audit_observation(sample(),0)
        self.assertTrue(a["covered"])
        self.assertEqual(a["ready_assets"],4)
        self.assertEqual(a["critical_guard_violations"],[])

    def test_late_window_explicitly_missed(self):
        a=audit_observation(sample(age=13*60_000),0)
        self.assertFalse(a["covered"])
        self.assertEqual(a["ready_assets"],0)
        self.assertIn("LATE_OR_FUTURE_SIGNAL",a["assets"][0]["reasons"])

    def test_stale_or_missing_asset_not_credited(self):
        r=sample();r["assets"][0]["quote_utc"]=iso_ms(0);r["assets"][0]["quote_age_ms"]=60_001
        r["assets"].pop()
        a=audit_observation(r,0)
        self.assertFalse(a["covered"]);self.assertEqual(a["ready_assets"],2)

    def test_wrong_slot_and_duplicate(self):
        a=audit_observation(sample(QUARTER),0)
        self.assertFalse(a["covered"])
        self.assertIn("WRONG_SIGNAL_SLOT",a["assets"][0]["reasons"])
        r=sample();r["assets"].append(r["assets"][0])
        with self.assertRaises(ValueError):audit_observation(r,0)

    def test_guard_conflict_is_independently_detected(self):
        r=sample();x=r["assets"][0]
        x["at_decision"]["OKX_4H"]="SHORT"
        x["models"]["OKX_CORE"]=candidate()
        a=audit_observation(r,0)
        self.assertFalse(a["covered"])
        self.assertTrue(a["critical_guard_violations"])

    def test_eligible_research_plan_is_not_notification(self):
        r=sample();r["assets"][0]["models"]["OKX_CORE"]=candidate()
        a=audit_observation(r,0)
        self.assertTrue(a["covered"])
        self.assertEqual(a["research_gate_admissions"]["OKX_CORE:full_gate"],1)

    def test_invalid_or_expired_admission_never_credited(self):
        r=sample(age=700_000);r["assets"][0]["models"]["OKX_CORE"]=candidate(age=700_000)
        a=audit_observation(r,0)
        self.assertTrue(a["critical_guard_violations"])
        r=sample();r["assets"][0]["models"]["OKX_CORE"]={"status":"NO_SETUP","full_gate":{"eligible":True}}
        self.assertTrue(audit_observation(r,0)["critical_guard_violations"])

    def test_safety_contract_and_stalled_clock(self):
        r=sample();r["notifications_sent"]=1
        with self.assertRaises(ValueError):audit_observation(r,0)
        with self.assertRaises(RuntimeError):wait_until(1000,lambda:0,lambda _:None)

    def test_three_windows_checkpoint_with_mock_clock(self):
        t=[50_000]
        def clock():return t[0]
        def sleep(seconds):t[0]+=round(seconds*1000)
        def probe():
            slot=t[0]//QUARTER*QUARTER
            t[0]+=3000
            return sample(slot,t[0]-slot)
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"session.json"
            r=run_session(3,path,clock,sleep,probe)
            written=json.loads(path.read_text())
        self.assertEqual(r,written);self.assertTrue(r["completed"])
        self.assertEqual(r["summary"]["fully_timely_windows"],3)
        self.assertEqual(r["summary"]["timely_asset_windows"],12)
        self.assertEqual(r["planned_slots_utc"],[iso_ms(i*QUARTER) for i in (1,2,3)])

    def test_guard_violation_halts_session_and_preserves_checkpoint(self):
        t=[0]
        def clock():return t[0]
        def sleep(s):t[0]+=round(s*1000)
        def probe():
            t[0]+=3000;r=sample(0,t[0]);r["assets"][0]["models"]["OKX_CORE"]=candidate(t[0])
            r["assets"][0]["at_decision"]["OKX_4H"]="SHORT"
            return r
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"session.json"
            with self.assertRaises(RuntimeError):run_session(3,path,clock,sleep,probe)
            r=json.loads(path.read_text())
        self.assertFalse(r["completed"])
        self.assertEqual(r["summary"]["recorded_windows"],1)
        self.assertTrue(r["summary"]["critical_guard_violations"])


if __name__=="__main__":unittest.main()
