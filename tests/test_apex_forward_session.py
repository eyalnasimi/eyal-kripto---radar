import copy
import tempfile
import unittest
from pathlib import Path

from apex_forward_session import (register,validate_registry,run_registered,build_forward_ledger,
                                  REGISTER_MARGIN_MS,QUARTER,MAX_ROUNDS,canonical_hash)
from apex_shadow_session import parse_utc,iso_ms
from test_apex_shadow_session import sample

REVISION="a"*40
RUN=123


def mock_run(rounds=3,start_late=False):
    reg=register(rounds,REVISION,RUN,clock=lambda:1000)
    start=parse_utc(reg["start_utc"])
    t=[start+11*60_000 if start_late else 2000]
    def clock():return t[0]
    def sleep(s):t[0]+=round(s*1000)
    def probe():
        slot=t[0]//QUARTER*QUARTER
        t[0]+=4000
        return sample(slot,t[0]-slot)
    report=run_registered(reg,REVISION,RUN,clock=clock,sleeper=sleep,probe=probe)
    return reg,report


def source(report):
    return {"run_id":RUN,"artifact_id":2,"archive_sha256":"b"*64,"report_sha256":"c"*64,"report":report}


class ForwardTests(unittest.TestCase):
    def test_registration_has_future_slots_and_hash(self):
        r=register(8,REVISION,RUN,clock=lambda:1234)
        slots=validate_registry(r,REVISION,RUN)
        self.assertEqual(len(slots),8)
        self.assertGreaterEqual(slots[0]-1234,REGISTER_MARGIN_MS)
        self.assertTrue(all(b-a==QUARTER for a,b in zip(slots,slots[1:])))

    def test_bound_and_tampered_registration_rejected(self):
        with self.assertRaises(ValueError):register(MAX_ROUNDS+1,REVISION,RUN)
        r=register(2,REVISION,RUN,clock=lambda:0)
        r["rounds"]=1
        with self.assertRaises(ValueError):validate_registry(r)
        r=copy.deepcopy(register(2,REVISION,RUN,clock=lambda:0))
        r["parameters"]["max_signal_age_seconds"]=100000
        r["registry_sha256"]=canonical_hash({k:v for k,v in r.items() if k!="registry_sha256"})
        with self.assertRaises(ValueError):validate_registry(r)

    def test_different_run_rejected(self):
        r=register(1,REVISION,RUN,clock=lambda:0)
        with self.assertRaises(ValueError):validate_registry(r,"b"*40,RUN)
        with self.assertRaises(ValueError):validate_registry(r,REVISION,RUN+1)

    def test_eight_windows_all_recorded_mock(self):
        reg,report=mock_run(8)
        self.assertTrue(report["completed"])
        self.assertEqual(report["summary"]["fully_timely_windows"],8)
        self.assertEqual(report["summary"]["timely_asset_windows"],32)
        self.assertEqual(report["registry_sha256"],reg["registry_sha256"])

    def test_late_window_counted_not_backfilled(self):
        reg,report=mock_run(3,True)
        self.assertEqual(report["windows"][0]["status"],"MISSED")
        self.assertEqual(report["summary"]["fully_timely_windows"],2)
        self.assertEqual(report["summary"]["recorded_windows"],3)

    def test_forward_ledger_requires_separate_prior_artifact(self):
        reg,report=mock_run(2)
        good=iso_ms(parse_utc(reg["registered_utc"])+1000)
        r=build_forward_ledger(reg,source(report),1,"d"*64,good)
        self.assertEqual(r["study"],"PROSPECTIVE")
        self.assertEqual(r["summary"]["covered_windows"],2)
        with self.assertRaises(ValueError):build_forward_ledger(reg,source(report),2,"d"*64,good)
        with self.assertRaises(ValueError):build_forward_ledger(reg,source(report),1,"d"*64,reg["start_utc"])
        report["registry_sha256"]="0"*64
        with self.assertRaises(ValueError):build_forward_ledger(reg,source(report),1,"d"*64,good)

if __name__=="__main__":unittest.main()
