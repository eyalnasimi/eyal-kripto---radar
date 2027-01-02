"""Research-only replay of observed scheduler gaps versus regular cadence.

An actual recorded run-start/finish pattern is repeated across older market
history. These are alternative synthetic schedules, not actual past alerts.
Admission uses latest closed 15m signal at run start, next 5m open at/after
completion as quote/fill proxy, then strict trend + age + price geometry.
The failed scheduled run is retained as missed observation. No credentials.
"""
from __future__ import annotations
import argparse
from bisect import bisect_left
from collections import Counter
from datetime import datetime
import hashlib
import json
from pathlib import Path
from statistics import median
from apex_freshness_guard import FIVE,assess_freshness
from apex_live_backtest import load_candles,_validate,_apply_signal_cooldown,_simulate
from apex_live_signals import _trend
from apex_model_compare import QUARTER,DAY,check_aggregation,normalize_to_planned_r
from apex_okx_research import generate_events,add_funding,validate_funding
from apex_quality_report import iso,pooled_metrics
from apex_trend_guard import FOUR_HOUR,build_trend_context,assess_direction,filter_directional_events

MINUTE=60_000
MODELS=("OKX_BINANCE_CONFIRMED","OKX_STRUCTURE")
WARMUP=60*FOUR_HOUR
HYPOTHESES=("NO_PRICE_GATE","SAFETY_ONLY","FRESHNESS_GATE")


def epoch(s):
    return int(datetime.fromisoformat(s.replace("Z","+00:00")).timestamp()*1000)


def read_schedule(rows):
    if len(rows)<10:raise ValueError("Need at least ten observed scheduler runs")
    starts=[epoch(x["started_at"]) for x in rows]
    gaps=[b-a for a,b in zip(starts,starts[1:])]
    if min(gaps)<=0:raise ValueError("Non-chronological scheduler sample")
    durations=[epoch(x["finished_at"])-t for x,t in zip(rows,starts)]
    if any(d<0 or d>30*MINUTE for d in durations):raise ValueError("Unexpected run duration")
    # Use observed gaps, with one median wrap gap between repeated blocks.
    pattern=[(gap,duration,row["conclusion"]=="success") for gap,duration,row in
             zip(gaps+[int(median(gaps))],durations,rows)]
    return starts,pattern


def synthetic_schedule(pattern,start,end,*,phase_minutes=0,rotation=0):
    if not pattern:raise ValueError("Empty pattern")
    if any(g<=0 or d<0 for g,d,_ in pattern):raise ValueError("Invalid pattern")
    t=start+phase_minutes*MINUTE;i=rotation%len(pattern)
    while t<end:
        gap,dur,ok=pattern[i]
        stop=t+dur
        if ok and stop<end:yield t,stop
        t+=gap;i=(i+1)%len(pattern)


def regular_schedule(start,end,*,every_minutes,latency_minutes=2,phase_minutes=0):
    if every_minutes<=0 or latency_minutes<0:raise ValueError("Invalid timing")
    yield from synthetic_schedule([(every_minutes*MINUTE,latency_minutes*MINUTE,True)],
                                  start,end,phase_minutes=phase_minutes)


def observations(schedule,events,by_stamp,full_5m,context,*,guard,fee,slip,price_quality=True,end=None):
    """Once per original signal. Decision time rounded UP after run completion."""
    event_by_close=dict(events)
    seen=set();ready=[];diag=Counter()
    delays=[]
    for started,finished in schedule:
        diag["asset_scan_observations"]+=1
        slot=started//QUARTER*QUARTER
        signal=event_by_close.get(slot)
        if signal is None:continue
        if slot in seen:
            diag["duplicate_observation"]+=1
            continue
        seen.add(slot);diag["observed"]+=1
        # Never use a future bar open as if it were known at run start. Instead
        # approximate the decision/quote/entry at that next 5m boundary.
        t=((finished+FIVE-1)//FIVE)*FIVE
        first,j=by_stamp.get(slot),by_stamp.get(t)
        if first is None or j is None or (end is not None and t>=end):
            diag["outside_window"]+=1
            continue
        p=float(full_5m[j]["open"])
        waits=full_5m[first:j]
        # Even the control must reject stop/target already reached and unusable
        # price plan (same semantics as the prior research).
        sign=1 if signal["direction"]=="LONG" else -1
        stop,target=float(signal["stop"]),float(signal["target2"])
        if guard:
            check=assess_direction(context,t,signal["direction"])
            last5=_trend(full_5m[max(0,j-60):j]) if j>=50 else "UNAVAILABLE"
            result=assess_freshness(signal,slot,t,p,t,waits,check["eligible"],last5,fee_bps=fee,slip_bps=slip,enforce_price_quality=price_quality)
            if not result["eligible"]:
                diag[result["reason"]]+=1
                continue
        else:
            if any((b["low"]<=stop or b["high"]>=target) if sign==1 else
                   (b["high"]>=stop or b["low"]<=target) for b in waits):
                diag["LEVEL_ALREADY_TOUCHED"]+=1;continue
            if sign*(p-stop)<=0 or sign*(target-p)<=0:
                diag["PRICE_OUTSIDE_PLAN"]+=1;continue
        delays.append((t-slot)/MINUTE)
        ready.append((t,signal))
        diag["admitted"]+=1
    # No duplicate entry times even under unusually overlapping schedules.
    unique={}
    for t,s in ready:
        if t in unique:
            diag["same_execution_slot"]+=1
        else:unique[t]=s
    diag["not_observed"]=len(events)-len(seen)
    return sorted(unique.items()),dict(diag),delays


def evaluate(data,events,contexts,funding,start,end,schedule,*,guard,fee,slip,price_quality=True):
    all_trades=[];all_diag=Counter();ages=[];assets={}
    for a,bars in data.items():
        idx={int(b["timestamp"]):i for i,b in enumerate(bars)}
        selected=[(t,s) for t,s in events[a] if start<=t<end]
        ready,diag,delays=observations(schedule,selected,idx,bars,contexts[a],guard=guard,fee=fee,slip=slip,price_quality=price_quality,end=end)
        ready=[(t,s) for t,s in ready if start<=t<end]
        accepted,cooldown=_apply_signal_cooldown(ready,key_mode="okx")
        bounded=bars[bisect_left(list(idx),start):bisect_left(list(idx),end)]
        execution={}
        trades=_simulate(bounded,accepted,FIVE,fee,slip,"target2","signal",diagnostics=execution)
        trades=add_funding(bounded,trades,funding[a])
        trades=normalize_to_planned_r(trades,bounded,accepted)
        all_trades.extend(trades);ages.extend(delays)
        diag.update(cooldown_skipped=cooldown,**execution)
        all_diag.update(diag);assets[a]={"metrics":pooled_metrics(trades),"diagnostics":diag}
    return {"pooled":pooled_metrics(all_trades),"diagnostics":dict(all_diag),"assets":assets,
            "age_minutes":{"median":median(ages) if ages else None,"max":max(ages) if ages else None}}


def compare_schedules(data,events,contexts,funding,start,end,pattern):
    variants=[]
    for n in (5,15):
        for phase in (0,5,10) if n==15 else (0,):
            variants.append((f"REGULAR_{n}M_PHASE_{phase}",list(regular_schedule(start,end,every_minutes=n,phase_minutes=phase))))
    # Nine alternative schedules: three phase shifts and three rotations.
    for phase in (0,5,10):
        for rot in (0,10,20):
            variants.append((f"OBSERVED_PATTERN_PHASE_{phase}_ROTATION_{rot}",
                             list(synthetic_schedule(pattern,start,end,phase_minutes=phase,rotation=rot))))
    out={}
    for name,scans in variants:
        modes={}
        for mode,guard,quality in ((HYPOTHESES[0],False,False),(HYPOTHESES[1],True,False),(HYPOTHESES[2],True,True)):
            modes[mode]={}
            for cost,fee,slip in (("baseline",5,5),("stress",10,10)):
                modes[mode][cost]=evaluate(data,events,contexts,funding,start,end,scans,guard=guard,fee=fee,slip=slip,price_quality=quality)
        out[name]={"scans":len(scans),"results":modes}
    return out


def build_report(root,schedule_path,prior_report):
    root=Path(root); data={};funding={};contexts={};hashes={};raw={};starts=[];ends=[]
    rows=json.loads(Path(schedule_path).read_text())
    sample_start,pattern=read_schedule(rows)
    for p in sorted(root.iterdir()):
        if not p.is_dir():continue
        a=p.name;f,q,s=(load_candles(p/x) for x in ("5m.csv","15m.csv","spot15m.csv"))
        check_aggregation(f,q);_validate(s,a+" Binance Spot",duration_ms=QUARTER)
        fund=json.loads((p/"funding.json").read_text());ft=validate_funding(fund)
        hashes[a]={x:hashlib.sha256((p/x).read_bytes()).hexdigest() for x in ("5m.csv","15m.csv","spot15m.csv","funding.json")}
        data[a]=f;funding[a]=fund;contexts[a]=build_trend_context(q,s)
        starts.extend([max(int(f[0]["timestamp"]),int(q[0]["timestamp"]),int(s[0]["timestamp"]))+WARMUP+FOUR_HOUR,ft[0]+FIVE])
        ends.append(min(int(f[-1]["timestamp"])+FIVE,int(q[-1]["timestamp"])+QUARTER,int(s[-1]["timestamp"])+QUARTER,ft[-1]))
        raw[a]=generate_events(f,q,s)
    if hashes!=prior_report["input_sha256"]:raise ValueError("Prior input hashes do not match")
    start=((max(starts)+QUARTER-1)//QUARTER)*QUARTER;end=min(ends)//QUARTER*QUARTER
    if end-start<30*DAY:raise ValueError("Insufficient data")
    results={}
    # Both directions (separately) of both stage-3 models. No direction pooling.
    for m in MODELS:
        for d in ("LONG","SHORT"):
            events={a:filter_directional_events([(t,s) for t,s in by[m] if start<=t<end and s["direction"]==d],contexts[a])[0] for a,by in raw.items()}
            key=m+"_"+d
            results[key]={"eligible_signals":sum(map(len,events.values())),"schedules":compare_schedules(data,events,contexts,funding,start,end,pattern)}
            print(key,"eligible",results[key]["eligible_signals"],flush=True)
    return {"research_only":True,"deployment_authorized":False,"start_utc":iso(start),"end_utc_exclusive":iso(end),"days":(end-start)/DAY,
            "input_sha256":hashes,"schedule_sha256":hashlib.sha256(Path(schedule_path).read_bytes()).hexdigest(),
            "sample":{"runs":len(rows),"successes":sum(r["conclusion"]=="success" for r in rows),"from_utc":rows[0]["started_at"],"to_utc":rows[-1]["started_at"],
                      "median_gap_minutes":median([(b-a)/MINUTE for a,b in zip(sample_start,sample_start[1:])]),
                      "median_duration_minutes":median([d/MINUTE for _,d,_ in pattern])},
            "guard":{"max_age_minutes":10,"max_quote_age_seconds":60,"max_absolute_drift_original_r":.25,"min_estimated_net_reward_risk":1.5,
                     "repeat_trend_check":True,"no_repricing":True},
            "limitations":["Schedule pattern repeats 30 recent runs across historical price data. Not actual historical scanner notifications.",
                           "Completion rounded up to next 5m open as a conservative time proxy, not observed intrabar quote or actual delivery.",
                           "Regular 5m/15m schedules assume 2-minute runtime, not a measured hosting guarantee.",
                           "Reused stage-3 data, direction discovery and guard thresholds are research hypotheses. No independent forward evaluation.",
                           "One position per asset, no leverage, fixed levels, actual settled funding with mark-hour-open proxy; baseline 5+5 bps, stress 10+10 bps per side.",
                           "Control checks prior target/stop touch and price geometry but does not recheck trend or freshness at decision. Both begin strictly trend-aligned at signal close.",
                           "SAFETY_ONLY is an exploratory ablation added after inspecting full-gate results. It keeps trend, expiry, evidence, stop/target and positive net geometry but omits the drift and minimum-net-RR cutoffs. Not an independent hypothesis test.",
                           "Cost-aware admission changes sample size when costs change; compare profiles, not paired identical positions.",
                           "No live scanner, Telegram, or orders are modified."],"results":results}


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--data-dir",required=True);p.add_argument("--schedule",required=True);p.add_argument("--prior-report",required=True);p.add_argument("--output",required=True)
    a=p.parse_args();r=build_report(a.data_dir,a.schedule,json.loads(Path(a.prior_report).read_text()));Path(a.output).write_text(json.dumps(r,indent=2,allow_nan=False)+"\n")


if __name__=="__main__":main()
