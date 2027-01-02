"""Paper-only follow-through of previously observed shadow admissions.

No execution, network or notifications. A previously admitted candidate is
rechecked at the first 5m open strictly AFTER the decision, with only candles
completed by that instant. The output explicitly separates unfilled, pending,
open-marked, resolved and funding-unavailable cases. Never pick new signals
from hindsight market data.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter
import hashlib
import json
from pathlib import Path

from apex_freshness_guard import FIVE,TEN_MINUTES,assess_freshness
from apex_live_backtest import _simulate,_validate,load_candles
from apex_live_signals import _trend
from apex_model_compare import QUARTER,check_aggregation,normalize_to_planned_r
from apex_okx_research import add_funding,validate_funding
from apex_quality_report import pooled_metrics
from apex_shadow_ledger import SCHEMA,MODELS,PROFILES,lock_rules
from apex_shadow_session import parse_utc,iso_ms,atomic_json
from apex_trend_guard import build_trend_context,assess_direction

COSTS={"base":(5,5),"stress":(10,10)}
COOLDOWN=60*60_000


def read_market(root,asset,cutoff):
    p=Path(root)/asset
    names=("5m.csv","15m.csv","spot15m.csv")
    hashes={n:hashlib.sha256((p/n).read_bytes()).hexdigest() for n in names}
    f,q,s=(load_candles(p/n) for n in names)
    check_aggregation(f,q);_validate(s,"Binance spot15m",duration_ms=QUARTER)
    _validate(f,"OKX 5m",duration_ms=FIVE)
    if int(f[-1]["timestamp"])+FIVE<cutoff:
        raise ValueError("Execution candles do not cover assessment cutoff")
    # No completed future candle used as an input before its close.
    bars=[r for r in f if int(r["timestamp"])+FIVE<=cutoff]
    context=build_trend_context(q,s)
    funding=None
    if (p/"funding.json").is_file():
        hashes["funding.json"]=hashlib.sha256((p/"funding.json").read_bytes()).hexdigest()
        funding=json.loads((p/"funding.json").read_text())
        validate_funding(funding)
    return bars,context,funding,hashes


def entry_check(event,profile,bars,context,cutoff,fee,slip):
    if profile not in PROFILES or not event["admissions"].get(profile):
        raise ValueError("Only recorded shadow admissions can be evaluated")
    slot=parse_utc(event["slot_utc"]);decision=parse_utc(event["decision_utc"])
    enter=(decision//FIVE+1)*FIVE
    def result(status,reason,**extra):
        return {"status":status,"reason":reason,"proxy_entry_utc":iso_ms(enter),**extra}
    plan=event["model_snapshot"]["plan"]
    if not 0<=decision-slot<=TEN_MINUTES:
        return result("NO_ENTRY","INVALID_OR_LATE_OBSERVED_DECISION")
    if enter-slot>TEN_MINUTES:
        return result("NO_ENTRY","EXPIRED_BY_PROXY_ENTRY")
    if enter>=cutoff:
        return result("PENDING_ENTRY","NEXT_OPEN_NOT_OBSERVED")
    stamps=[int(b["timestamp"]) for b in bars]
    i,j=bisect_left(stamps,slot),bisect_left(stamps,enter)
    if i>=len(stamps) or j>=len(stamps) or stamps[i]!=slot or stamps[j]!=enter or j<60:
        return result("DATA_UNAVAILABLE","ENTRY_OR_WARMUP_MISSING")
    ctx=assess_direction(context,enter,plan["direction"])
    if ctx["status"]=="UNAVAILABLE":
        return result("DATA_UNAVAILABLE","ENTRY_TREND_DATA_MISSING")
    latest5=_trend(bars[j-60:j])
    p=float(bars[j]["open"])
    gate=assess_freshness(plan,slot,enter,p,enter,bars[i:j],ctx["eligible"],latest5,
                          fee_bps=fee,slip_bps=slip,enforce_price_quality=profile=="full_gate")
    if not gate["eligible"]:
        return result("NO_ENTRY",gate["reason"],proxy_quote=p,entry_guard=gate)
    return result("READY","FRESH_AT_PROXY_ENTRY",proxy_quote=p,entry_guard=gate,
                  entry_ms=enter,entry_index=j)


def simulate_one(event,entry,bars,funding,cutoff,fee,slip):
    j=entry["entry_index"];t=entry["entry_ms"]
    end=bisect_left([int(b["timestamp"]) for b in bars],cutoff)
    execution=bars[j:end]
    plan=dict(event["model_snapshot"]["plan"])
    diag={}
    trades=_simulate(execution,[(t,plan)],FIVE,fee,slip,"target2","signal",diagnostics=diag)
    if len(trades)!=1:
        return {"status":"NO_ENTRY","reason":"INVALID_SIMULATED_FILL","simulation_diagnostics":diag}
    trade=trades[0]
    exit_time=int(execution[trade["exit_index"]]["timestamp"])
    position_end=min(cutoff,exit_time+FIVE)
    common={"proxy_entry_utc":iso_ms(t),"proxy_exit_bar_utc":iso_ms(exit_time),
            "position_end_ms":position_end,"exit_reason":trade["exit_reason"],"proxy_entry_price":trade["entry"],
            "proxy_exit_price":trade["exit"],"stop":trade["stop"],"target":trade["target"]}
    # Settled funding must span the entire simulated holding interval. Do not
    # silently assume zero or report performance before needed funding arrives.
    if not funding:
        return {"status":"WAITING_FUNDING","reason":"NO_SETTLED_FUNDING_EVIDENCE",**common}
    times=validate_funding(funding)
    if times[0]>t or times[-1]<exit_time:
        return {"status":"WAITING_FUNDING","reason":"FUNDING_COVERAGE_INCOMPLETE",**common}
    adjusted=add_funding(execution,trades,funding)
    trade=normalize_to_planned_r(adjusted,execution,[(t,plan)])[0]
    status="OPEN_MARKED" if trade["exit_reason"]=="END_OF_DATA" else "RESOLVED"
    return {"status":status,"reason":trade["exit_reason"],"net_r":trade["net_r"],
            "estimated_funding_pct":trade["funding_estimated_pct"],"funding_events":trade["funding_events"],**common}


def evaluate_sequence(events,profile,bars,context,funding,cutoff,fee,slip):
    out=[];last={};busy_until=None;uncertain=False
    for e in sorted(events,key=lambda x:parse_utc(x["decision_utc"])):
        row={"event_id":e["event_id"],"asset":e["asset"],"model":e["model"],"profile":profile,
             "direction":e["model_snapshot"]["plan"]["direction"]}
        if uncertain:
            out.append({**row,"status":"DATA_UNAVAILABLE","reason":"EARLIER_ENTRY_CANNOT_BE_RECONSTRUCTED"});continue
        check=entry_check(e,profile,bars,context,cutoff,fee,slip)
        if check["status"]!="READY":
            out.append({**row,**check})
            if check["status"]=="DATA_UNAVAILABLE":uncertain=True
            continue
        t=check["entry_ms"];direction=row["direction"];previous=last.get(direction)
        base={**row,"proxy_entry_utc":check["proxy_entry_utc"],"entry_guard":check["entry_guard"]}
        if previous is not None and t-previous<COOLDOWN:
            out.append({**base,"status":"SKIPPED_COOLDOWN","reason":"ONE_HOUR_COOLDOWN"});continue
        last[direction]=t
        if busy_until is not None and t<busy_until:
            out.append({**base,"status":"SKIPPED_OCCUPIED","reason":"ONE_POSITION_PER_ASSET_AND_MODEL"});continue
        outcome=simulate_one(e,check,bars,funding,cutoff,fee,slip)
        if outcome.get("position_end_ms") is not None:
            busy_until=outcome["position_end_ms"]
        out.append({**base,**outcome})
    return out


def metric_records(rows):
    scored=[r for r in rows if r["status"] in ("RESOLVED","OPEN_MARKED")]
    resolved=[r for r in scored if r["status"]=="RESOLVED"]
    return {"status_counts":dict(Counter(r["status"] for r in rows)),
            "resolved_only":pooled_metrics(resolved),"including_open_marks":pooled_metrics(scored),
            "incomplete_evidence":sum(r["status"] in ("DATA_UNAVAILABLE","WAITING_FUNDING","PENDING_ENTRY") for r in rows)}


def evaluate_ledger(ledger,root,cutoff):
    if ledger.get("schema")!=SCHEMA or ledger.get("research_only") is not True or ledger.get("deployment_authorized") is not False:
        raise ValueError("Invalid research ledger")
    if ledger.get("rules_sha256")!=lock_rules():
        raise ValueError("Rule-lock mismatch")
    if cutoff%FIVE or cutoff<parse_utc(ledger["end_utc_exclusive"]):
        raise ValueError("Require aligned cutoff covering ledger period")
    batches={};evidence={};market={}
    event_ids=[e["event_id"] for e in ledger["events"]]
    if len(event_ids)!=len(set(event_ids)) or len(event_ids)!=ledger["summary"]["expected_model_records"]:
        raise ValueError("Ledger contains duplicated or missing model records")
    if {p:sum(bool(e["admissions"].get(p)) for e in ledger["events"]) for p in PROFILES}!=ledger["summary"]["admissions"]:
        raise ValueError("Ledger admission counts do not match")
    for e in ledger["events"]:
        if not any(e["admissions"].values()):continue
        if e["window_status"]!="COVERED" or e["status"]!="SHADOW_ONLY":
            raise ValueError("Admission without a covered shadow observation")
        for profile in PROFILES:
            if e["admissions"][profile]:
                if e["model_snapshot"].get(profile,{}).get("eligible") is not True:
                    raise ValueError("Ledger admission conflicts with recorded gate result")
                batches.setdefault((e["asset"],e["model"],profile),[]).append(e)
    for asset in sorted({k[0] for k in batches}):
        try:
            if root is None:raise ValueError("No market data directory provided")
            f,ctx,funding,hashes=read_market(root,asset,cutoff)
            market[asset]=(f,ctx,funding);evidence[asset]={"input_sha256":hashes}
        except (OSError,ValueError,KeyError) as exc:
            evidence[asset]={"error":str(exc)[:180]}
    groups=[]
    for (asset,model,profile),events in sorted(batches.items()):
        for cost,(fee,slip) in COSTS.items():
            if asset not in market:
                rows=[{"event_id":e["event_id"],"asset":asset,"model":model,"profile":profile,
                       "direction":e["model_snapshot"]["plan"]["direction"],
                       "status":"DATA_UNAVAILABLE","reason":"MARKET_EVIDENCE_NOT_AVAILABLE"} for e in events]
            else:
                bars,ctx,funding=market[asset]
                rows=evaluate_sequence(events,profile,bars,ctx,funding,cutoff,fee,slip)
            groups.append({"asset":asset,"model":model,"profile":profile,"cost":cost,"metrics":metric_records(rows),"events":rows})
    aggregated={}
    for model in MODELS:
        for p in PROFILES:
            for cost in COSTS:
                rows=[e for g in groups if g["model"]==model and g["profile"]==p and g["cost"]==cost for e in g["events"]]
                aggregated[f"{model}:{p}:{cost}"]={"all":metric_records(rows),
                    "by_direction":{d:metric_records([x for x in rows if x.get("direction")==d]) for d in ("LONG","SHORT")}}
    return {"research_only":True,"deployment_authorized":False,"study":ledger["study"],
            "ledger_start_utc":ledger["start_utc"],"ledger_end_utc_exclusive":ledger["end_utc_exclusive"],
            "assessment_cutoff_utc":iso_ms(cutoff),"observed_admissions":ledger["summary"]["admissions"],
            "market_evidence":evidence,"groups":groups,"aggregated":aggregated,
            "limitations":["Only archived actual shadow admissions; no retroactive discovery.",
                           "Next 5m open strictly after decision is a paper proxy, not an actual fill. Stop/target held fixed; entry rechecks trend and freshness.",
                           "Stop-first intrabar ambiguity; costs per side 5+5 and 10+10 bps; settled funding uses hourly mark-open proxy.",
                           "Open marks are separate from resolved outcomes. Missing funding/data never treated as zero.",
                           "One simulated position per asset/model/profile/cost, one-hour same-direction cooldown; unrelated asset streams can overlap.",
                           "No performance approval. Empty or incomplete samples are not zero losses or wins."]}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ledger",required=True);p.add_argument("--data-dir")
    p.add_argument("--cutoff",required=True);p.add_argument("--output",required=True)
    a=p.parse_args();r=evaluate_ledger(json.loads(Path(a.ledger).read_text()),a.data_dir,parse_utc(a.cutoff))
    atomic_json(a.output,r);print("Archived admissions:",r["observed_admissions"],"paper groups:",len(r["groups"]))


if __name__=="__main__":main()
