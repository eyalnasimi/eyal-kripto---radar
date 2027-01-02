"""Bounded, read-only APEX timing experiment: at most three 15m windows.

No scheduler/default-branch changes, orders, Telegram, credentials or external
state. Wait inside a single explicitly triggered runner for UTC candle closes.
Record every intended window, including failures, and audit each shadow report.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime,timezone
import json
import math
import os
from pathlib import Path
from statistics import median
import time

from apex_freshness_guard import TEN_MINUTES,QUOTE_MAX_AGE
from apex_model_compare import QUARTER
from apex_shadow_scan import ASSETS,REQUIRED,run_shadow,now_ms,iso_ms

GRACE_MS=45_000
MAX_ROUNDS=3
NATIVE_CHECKS=("OKX_5M_15M","OKX_15M_1H","OKX_15M_4H","BINANCE_15M_1H","BINANCE_15M_4H")


def parse_utc(s):
    x=datetime.fromisoformat(s.replace("Z","+00:00"))
    if x.tzinfo is None or x.utcoffset().total_seconds()!=0:
        raise ValueError("UTC timestamp required")
    return round(x.timestamp()*1000)


def first_slot(t):
    slot=t//QUARTER*QUARTER
    return slot if t<=slot+GRACE_MS else slot+QUARTER


def wait_until(target,clock=now_ms,sleeper=time.sleep):
    """Bounded waiting; reject stalled/backward wall clock."""
    prev=clock()
    while prev<target:
        sleeper(min(30.0,(target-prev)/1000))
        cur=clock()
        if cur<=prev:raise RuntimeError("Clock did not advance while waiting")
        prev=cur
    return prev


def audit_observation(report,slot):
    """Independent integrity, trend and timeliness audit of the recorded report."""
    if (report.get("research_only") is not True or report.get("deployment_authorized") is not False
            or report.get("notifications_sent")!=0 or report.get("orders_placed")!=0):
        raise ValueError("Shadow safety contract violated")
    rows=report.get("assets")
    if not isinstance(rows,list):raise ValueError("Missing asset results")
    names=[r.get("asset") for r in rows]
    if len(names)!=len(set(names)) or not set(names)<=set(ASSETS):
        raise ValueError("Duplicate or unexpected asset result")
    by={r["asset"]:r for r in rows}
    output=[];violations=[];admitted=Counter();candidate_counts=Counter()
    for asset in ASSETS:
        row=by.get(asset)
        errors=[];age=None;quote_age=None;runtime=None
        if row is None:errors.append("MISSING_ASSET")
        elif row.get("status")!="OBSERVED":errors.append("DATA_UNAVAILABLE")
        else:
            try:
                d=parse_utc(row["decision_utc"]);s=parse_utc(row["started_utc"])
                candle=parse_utc(row["signal_close_utc"]);qt=parse_utc(row["quote_utc"])
                age=d-candle;quote_age=d-qt;runtime=d-s
                if candle!=slot:errors.append("WRONG_SIGNAL_SLOT")
                if not 0<=age<=TEN_MINUTES:errors.append("LATE_OR_FUTURE_SIGNAL")
                if s<slot or runtime<0:errors.append("INVALID_SCAN_TIMING")
                if row.get("signal_age_ms")!=age or row.get("quote_age_ms")!=quote_age or row.get("elapsed_ms")!=runtime:
                    errors.append("TIMESTAMP_MISMATCH")
                if not 0<=quote_age<=QUOTE_MAX_AGE:errors.append("STALE_OR_FUTURE_QUOTE")
                if not math.isfinite(float(row["market_quote"])) or float(row["market_quote"])<=0:
                    errors.append("INVALID_QUOTE")
                if row.get("partial_path_available") is not True:errors.append("MISSING_CURRENT_PATH")
                for phase in ("at_signal","at_decision"):
                    states=row[phase]
                    if set(states)!=set(REQUIRED) or not all(x in ("LONG","SHORT","NEUTRAL") for x in states.values()):
                        errors.append("INCOMPLETE_TREND_EVIDENCE")
                checks=row["native_consistency"]
                if set(checks)!=set(NATIVE_CHECKS) or not all(isinstance(v,int) and v>0 for v in checks.values()):
                    errors.append("NATIVE_TIMEFRAME_MISMATCH")
                models=row["models"]
                if set(models)!={"OKX_CORE","OKX_STRUCTURE"}:
                    errors.append("INCOMPLETE_MODEL_RESULTS")
                for model,block in models.items():
                    status=block.get("status")
                    if status in ("NO_SETUP","REJECTED"):
                        if any(isinstance(block.get(g),dict) and block[g].get("eligible") is True
                               for g in ("safety_only","full_gate")):
                            violations.append(f"{asset}:{model}:ADMISSION_WITHOUT_SHADOW_PLAN")
                        if status=="REJECTED":candidate_counts[model]+=1
                        continue
                    candidate_counts[model]+=1
                    if status!="SHADOW_ONLY":
                        errors.append("INVALID_MODEL_STATUS");continue
                    plan=block["plan"];direction=plan["direction"]
                    aligned=direction in ("LONG","SHORT") and all(
                        row[phase].get(k)==direction for phase in ("at_signal","at_decision") for k in REQUIRED)
                    price,stop,target=(float(plan[k]) for k in ("signal_close","stop","target2"))
                    sign=1 if direction=="LONG" else -1
                    valid=all(math.isfinite(x) and x>0 for x in (price,stop,target)) and sign*(price-stop)>0 and sign*(target-price)>0
                    for gate in ("safety_only","full_gate"):
                        decision=block.get(gate,{})
                        if decision.get("eligible") is True:
                            admitted[f"{model}:{gate}"]+=1
                            if errors or not aligned or not valid or decision.get("reason")!="FRESH" or decision.get("age_ms")!=age:
                                violations.append(f"{asset}:{model}:{gate}:UNSAFE_ADMISSION")
                        elif decision.get("eligible") is not False:
                            errors.append("MISSING_GATE_DECISION")
                    if block["full_gate"].get("eligible") is True and block["safety_only"].get("eligible") is not True:
                        violations.append(f"{asset}:{model}:FULL_WITHOUT_SAFETY")
            except (KeyError,TypeError,ValueError,OverflowError,AttributeError):
                errors.append("INVALID_OBSERVATION_RECORD")
                # Never credit a partly parsed record containing alleged admissions.
                model_data=row.get("models")
                if isinstance(model_data,dict) and any(isinstance(v,dict) and any(isinstance(v.get(g),dict) and v[g].get("eligible") is True
                           for g in ("safety_only","full_gate")) for v in model_data.values()):
                    violations.append(f"{asset}:UNVERIFIABLE_ADMISSION")
        output.append({"asset":asset,"ready":not errors,"reasons":sorted(set(errors)),
                       "signal_age_ms":age,"quote_age_ms":quote_age,"scan_runtime_ms":runtime})
    # Any independently identified unsafe admission invalidates the entire window.
    return {"expected_slot_utc":iso_ms(slot),"covered":all(a["ready"] for a in output) and not violations,
            "ready_assets":sum(a["ready"] for a in output),"expected_assets":len(ASSETS),
            "critical_guard_violations":violations,"research_candidates":dict(candidate_counts),
            "research_gate_admissions":dict(admitted),"assets":output}


def summarize(windows,planned):
    audits=[w["audit"] for w in windows if "audit" in w]
    ready=[a for au in audits for a in au["assets"] if a["ready"]]
    covered=sum(au["covered"] for au in audits)
    violations=[x for au in audits for x in au["critical_guard_violations"]]
    admissions=Counter();candidates=Counter()
    for au in audits:
        admissions.update(au["research_gate_admissions"]);candidates.update(au["research_candidates"])
    def stats(key):
        vals=[a[key] for a in ready if a[key] is not None]
        return {"min_ms":min(vals) if vals else None,"median_ms":median(vals) if vals else None,
                "max_ms":max(vals) if vals else None}
    return {"planned_windows":planned,"recorded_windows":len(windows),"fully_timely_windows":covered,
            "timely_coverage_pct":100*covered/planned,"timely_asset_windows":len(ready),
            "expected_asset_windows":planned*len(ASSETS),"critical_guard_violations":violations,
            "research_candidates":dict(candidates),"research_gate_admissions":dict(admissions),
            "signal_age":stats("signal_age_ms"),"quote_age":stats("quote_age_ms"),"scan_runtime":stats("scan_runtime_ms")}


def atomic_json(path,value):
    p=Path(path);tmp=p.with_name(p.name+".tmp")
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+"\n")
    os.replace(tmp,p)


def run_session(rounds=MAX_ROUNDS,output=None,clock=now_ms,sleeper=time.sleep,probe=run_shadow):
    if not 1<=rounds<=MAX_ROUNDS:raise ValueError("One to three windows permitted")
    begun=clock();first=first_slot(begun)
    slots=[first+i*QUARTER for i in range(rounds)]
    r={"research_only":True,"deployment_authorized":False,"notifications_sent":0,"orders_placed":0,
       "started_utc":iso_ms(begun),"completed":False,"grace_seconds":GRACE_MS/1000,
       "planned_slots_utc":[iso_ms(t) for t in slots],"windows":[],
       "limitations":["Bounded engineering experiment; does not prove long-term uptime or strategy profitability.",
                      "Only four fixed public market assets; no real alerts, positions, or credentials.",
                      "Windows not fully observed within 10 minutes are counted as missed, not backfilled.",
                      "Single-run alignment bypasses inter-run queue variation only for the duration of this probe."]}
    def save():
        r["summary"]=summarize(r["windows"],rounds)
        if output is not None:atomic_json(output,r)
    save()
    for slot in slots:
        target=slot+GRACE_MS
        reached=wait_until(target,clock,sleeper)
        w={"expected_slot_utc":iso_ms(slot),"planned_start_utc":iso_ms(target),
           "actual_start_utc":iso_ms(reached),"start_lag_ms":reached-target}
        if reached>slot+TEN_MINUTES:
            w.update(status="MISSED",reason="RUNNER_LATE")
        else:
            try:
                raw=probe();audit=audit_observation(raw,slot)
                w.update(status="OBSERVED",observation=raw,audit=audit)
            except Exception as exc:
                w.update(status="FAILED",error_type=type(exc).__name__,reason=str(exc)[:180])
                r["windows"].append(w);save()
                # Contract violations or malformed evidence terminate the probe.
                raise RuntimeError("Shadow session record failed; see checkpoint") from exc
        r["windows"].append(w);save()
        print("Window",iso_ms(slot),"covered",w.get("audit",{}).get("covered",False),
              "ready",w.get("audit",{}).get("ready_assets",0),"/",len(ASSETS),flush=True)
        if w.get("audit",{}).get("critical_guard_violations"):
            raise RuntimeError("Critical guard violation; halted research probe")
    r["finished_utc"]=iso_ms(clock());r["completed"]=True;save()
    return r


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rounds",type=int,default=MAX_ROUNDS);p.add_argument("--output",required=True)
    a=p.parse_args();r=run_session(a.rounds,a.output)
    print(json.dumps(r["summary"],ensure_ascii=False,allow_nan=False),flush=True)
    if not r["summary"]["fully_timely_windows"]:
        raise SystemExit("No complete timely windows observed; review checkpoint.")


if __name__=="__main__":main()
