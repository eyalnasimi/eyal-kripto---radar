"""Compare strict no-countertrend OKX candidate against identical baseline.

The user's reported SHORT-in-uptrend problem motivates a hard 1h/4h gate
after previously observing history. Not untouched validation; no live changes.
"""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
from apex_live_backtest import load_candles,_validate
from apex_model_compare import FIVE,QUARTER,DAY,check_aggregation,run_model,screen
from apex_okx_research import generate_events,validate_funding,add_funding
from apex_okx_directional import only_direction,leave_one_out
from apex_quality_report import iso
from apex_trend_guard import FOUR_HOUR,build_trend_context,filter_directional_events,assess_direction

MODELS=("OKX_BINANCE_CONFIRMED","OKX_STRUCTURE")
# 60 fully closed 4h bars for the same 60-bar EMA window across all strategies.
WARMUP=60*FOUR_HOUR


def build_report(root,prior_report=None):
    root=Path(root); data={};funding={}; raw={m:{} for m in MODELS}; contexts={}
    hashes={};starts=[];ends=[]
    for p in sorted(root.iterdir()):
        if not p.is_dir():continue
        name=p.name
        f,q,s=(load_candles(p/a) for a in ("5m.csv","15m.csv","spot15m.csv"))
        check_aggregation(f,q);_validate(s,name+" Spot",duration_ms=QUARTER)
        funding[name]=json.loads((p/"funding.json").read_text());rates=validate_funding(funding[name])
        starts.extend([max(int(f[0]["timestamp"]),int(q[0]["timestamp"]),int(s[0]["timestamp"]))+WARMUP+FOUR_HOUR,rates[0]+FIVE])
        ends.append(min(int(f[-1]["timestamp"])+FIVE,int(q[-1]["timestamp"])+QUARTER,
                        int(s[-1]["timestamp"])+QUARTER,rates[-1]))
        data[name]=f;generated=generate_events(f,q,s)
        for m in MODELS:raw[m][name]=generated[m]
        contexts[name]=build_trend_context(q,s)
        hashes[name]={a:hashlib.sha256((p/a).read_bytes()).hexdigest() for a in ("5m.csv","15m.csv","spot15m.csv","funding.json")}
    if len(data)<2:raise ValueError("At least two assets required")
    if prior_report is not None and hashes!=prior_report["input_sha256"]:
        raise ValueError("Data hash mismatch against prior OKX audit")
    start=((max(starts)+QUARTER-1)//QUARTER)*QUARTER;end=min(ends)//QUARTER*QUARTER
    if end-start<30*DAY:raise ValueError("Insufficient common data after 4h warmup")
    def adjust(symbol,bars,trades):return add_funding(bars,trades,funding[symbol])
    results={}
    for m in MODELS:
        for direction in ("LONG","SHORT"):
            base=only_direction(raw[m],direction)
            base={k:[(t,s) for t,s in v if start<=t<end] for k,v in base.items()}
            gated={};filter_diag={}
            for symbol,entries in base.items():
                gated[symbol],filter_diag[symbol]=filter_directional_events(entries,contexts[symbol])
            comparisons={}
            for label,events in (("baseline",base),("strict",gated)):
                r=run_model(data,events,start,end,key_mode="okx",trade_adjuster=adjust)
                r["target_1R_sensitivity"]=r.pop("target_2R_sensitivity")
                r["screen"]=screen(r)
                r["leave_one_out"]={scenario:leave_one_out(r[scenario]["assets"])
                                         for scenario in ("ideal","cost_stress","combined_stress")}
                comparisons[label]=r
            key=m+"_"+direction
            results[key]={"diagnostics":filter_diag,"comparisons":comparisons}
            print(key,
                  "before",sum(len(v) for v in base.values()),
                  "after",sum(len(v) for v in gated.values()),
                  "baseline",comparisons["baseline"]["ideal"]["pooled"]["expectancy_r"],
                  "strict",comparisons["strict"]["ideal"]["pooled"]["expectancy_r"],flush=True)
    return {"research_only":True,"deployment_authorized":False,"market":"OKX_USDT_SWAP",
            "start_utc":iso(start),"end_utc_exclusive":iso(end),"days":(end-start)/DAY,
            "symbols":sorted(data),"input_sha256":hashes,"results":results,
            "hard_gate":"Exact direction agreement in own OKX and secondary Binance Spot 15m/1h/4h, plus existing OKX 5m rule.",
            "trend_definition":"EMA20 vs EMA50 and last closed price vs EMA20, with same trailing 60-bar window as baseline",
            "limitations":["Same previously observed data; research hypothesis, not prospective validation.",
               "A strict trend definition can miss reversals and profitable countertrend trades.",
               "Candle closes are not discretionary chart readings; a specific user alert requires timestamp and chart timeframe.",
               "Live scanner is untouched and this code cannot send alerts or place trades."]}


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--data-dir",required=True)
    p.add_argument("--prior-report");p.add_argument("--output",required=True)
    a=p.parse_args();prior=json.loads(Path(a.prior_report).read_text()) if a.prior_report else None
    r=build_report(a.data_dir,prior)
    Path(a.output).write_text(json.dumps(r,ensure_ascii=False,indent=2,allow_nan=False)+"\n")

if __name__=="__main__":main()
