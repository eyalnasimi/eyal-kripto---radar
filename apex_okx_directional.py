"""Research-only directional specialization of the frozen OKX structural model.

This follow-up was motivated by a previously observed short subgroup. Its entire
historical sample is therefore discovery data, even if a fixed quality gate passes.
Signals of the other direction are removed BEFORE cooldown and execution.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from apex_live_backtest import _validate, load_candles
from apex_model_compare import FIVE, QUARTER, DAY, WARMUP, check_aggregation, run_model, evaluate, screen
from apex_okx_research import add_funding, generate_events, validate_funding
from apex_quality_report import iso

DIRECTIONS = ("LONG", "SHORT")
GATE_SCENARIOS = ("ideal", "cost_stress", "combined_stress")


def only_direction(events, direction):
    if direction not in DIRECTIONS:
        raise ValueError("Invalid direction")
    return {symbol: [(t,s) for t,s in entries if s["direction"] == direction]
            for symbol,entries in events.items()}


def leave_one_out(per_asset):
    """Equal-weight trade-level planned R, not a simulated portfolio."""
    result = {}
    for excluded in per_asset:
        kept=[m for k,m in per_asset.items() if k != excluded and m["trades"]]
        n=sum(m["trades"] for m in kept)
        value=sum(m["trades"]*m["expectancy_r"] for m in kept)/n if n else None
        result[excluded]={"trades":n,"expectancy_r":value}
    return result


def weekly_windows(start,end):
    """Contiguous 7-day blocks from aligned common start, final partial explicit."""
    return [(a,min(a+7*DAY,end)) for a in range(start,end,7*DAY)]


def weekly_stability(data,events,start,end,adjust):
    weeks=[]
    for a,b in weekly_windows(start,end):
        row={"start_utc":iso(a),"end_utc_exclusive":iso(b),"days":(b-a)/DAY}
        for name,params in (("base",{}),("combined_stress",{"fee":10.0,"slip":10.0,"delay":15})):
            row[name]=evaluate(data,events,a,b,key_mode="okx",trade_adjuster=adjust,**params)["pooled"]
        weeks.append(row)
    full=[r for r in weeks if r["days"]==7 and r["base"]["trades"]]
    return {"weeks":weeks,"full_nonempty_weeks":len(full),
            "base_positive_weeks":sum(r["base"]["expectancy_r"]>0 for r in full),
            "stress_positive_weeks":sum(r["combined_stress"]["expectancy_r"] is not None
                                         and r["combined_stress"]["expectancy_r"]>0 for r in full)}


def build_report(root, prior_report=None):
    root=Path(root);data={};events={"OKX_BINANCE_CONFIRMED":{},"OKX_STRUCTURE":{}}
    funding={};hashes={};starts=[];ends=[]
    for p in sorted(root.iterdir()):
        if not p.is_dir():continue
        symbol=p.name
        f,q,s=(load_candles(p/a) for a in ("5m.csv","15m.csv","spot15m.csv"))
        check_aggregation(f,q);_validate(s,symbol+" Spot",duration_ms=QUARTER)
        funding[symbol]=json.loads((p/"funding.json").read_text());rates=validate_funding(funding[symbol])
        starts.extend([max(int(f[0]["timestamp"]),int(q[0]["timestamp"]),int(s[0]["timestamp"]))+WARMUP,rates[0]+FIVE])
        ends.append(min(int(f[-1]["timestamp"])+FIVE,int(q[-1]["timestamp"])+QUARTER,
                        int(s[-1]["timestamp"])+QUARTER,rates[-1]))
        data[symbol]=f;generated=generate_events(f,q,s)
        for m in events:events[m][symbol]=generated[m]
        hashes[symbol]={a:hashlib.sha256((p/a).read_bytes()).hexdigest()
                        for a in ("5m.csv","15m.csv","spot15m.csv","funding.json")}
    if len(data)<2:raise ValueError("At least two contracts required")
    if prior_report is not None and hashes!=prior_report["input_sha256"]:
        raise ValueError("Input hashes differ from original independent OKX audit")
    start=((max(starts)+QUARTER-1)//QUARTER)*QUARTER;end=min(ends)//QUARTER*QUARTER
    if end-start<30*DAY:raise ValueError("Insufficient common funding/history")
    def adjust(symbol,bars,trades):return add_funding(bars,trades,funding[symbol])
    results={}
    for model,all_events in events.items():
        for direction in DIRECTIONS:
            subset=only_direction(all_events,direction)
            r=run_model(data,subset,start,end,key_mode="okx",trade_adjuster=adjust)
            r["target_1R_sensitivity"]=r.pop("target_2R_sensitivity")
            r["original_screen"]=screen(r)
            r["leave_one_out"]={name:leave_one_out(r[name]["assets"]) for name in GATE_SCENARIOS}
            # These were not original screen thresholds. Treat as additional descriptive robustness.
            r["leave_one_out_all_positive"]=all(
                row["expectancy_r"] is not None and row["expectancy_r"]>0
                for rows in r["leave_one_out"].values() for row in rows.values())
            if model=="OKX_STRUCTURE":
                r["weekly_stability"]=weekly_stability(data,subset,start,end,adjust)
            # Never upgrade to prospective proof from this same discovery interval.
            r["deployment_authorized"]=False
            r["status"]="DISCOVERY_ONLY_DIRECTION_SELECTED_AFTER_OBSERVATION"
            name=model+"_"+direction
            results[name]=r
            print(name,r["ideal"]["pooled"],r["original_screen"]["status"],
                  "leave-one-out",r["leave_one_out_all_positive"],flush=True)
    return {"market":"OKX_USDT_SWAP","research_only":True,"deployment_authorized":False,
            "direction_selected_after_observation":True,"start_utc":iso(start),"end_utc_exclusive":iso(end),
            "days":(end-start)/DAY,"symbols":sorted(data),"input_sha256":hashes,"fixed_target":"2R from original signal",
            "results":results,"limitations":["This is the same discovery sample, not validation on new history.",
                 "Funding based on actual settlement rates and approximate historical mark open; not actual fills.",
                 "Historical symbols were preselected and may be correlated.",
                 "Weekly windows restart without open positions and mark remaining trades at end.",
                 "Short-only specialization chosen after seeing the directional subgroup, so even passing prior gates cannot justify deployment."]}


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--data-dir",required=True)
    p.add_argument("--prior-report");p.add_argument("--output",required=True)
    a=p.parse_args();prior=json.loads(Path(a.prior_report).read_text()) if a.prior_report else None
    r=build_report(a.data_dir,prior)
    Path(a.output).write_text(json.dumps(r,ensure_ascii=False,indent=2,allow_nan=False)+"\n")


if __name__=="__main__":main()
