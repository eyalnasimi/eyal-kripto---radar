"""Separate, research-only OKX USDT swap analysis with Binance trend context.

Downloads public completed market candles and actual funding rates, never keys,
orders, telegram, account data, leverage or position sizes. Compare the current
rule replica with/without Spot confirmation and a structural breakout candidate.
Funding uses actual settled rate and historical hourly mark-price open as a
settlement-value proxy (not an exchange-provided position ledger).
"""
from __future__ import annotations

import argparse
from bisect import bisect_left,bisect_right
from datetime import datetime,timezone
import hashlib
import json
import math
from pathlib import Path
import urllib.parse

from apex_data_downloader import download_binance,download_okx,write_csv,_get_json,OKX
from apex_live_backtest import _validate,load_candles
from apex_live_signals import okx_signal,_trend,_atr_simple
from apex_model_compare import FIVE,QUARTER,DAY,WARMUP,check_aggregation,run_model,screen
from apex_quality_report import iso

HOUR=4*QUARTER
MODELS=("OKX_CORE","OKX_BINANCE_CONFIRMED","OKX_STRUCTURE")
DEFAULT_SYMBOLS=("BTC","ETH","SOL","XRP")
FUNDING_URL=OKX+"/api/v5/public/funding-rate-history"


def download_funding(inst,start,end,opener=None):
    """Actual settled rates, not announced forecasts; bounded backward pagination."""
    rows={}; after=None
    for _ in range(30):
        params={"instId":inst,"limit":"400"}
        if after is not None:
            params["after"]=str(after)
        data=_get_json(FUNDING_URL+"?"+urllib.parse.urlencode(params),opener=opener)
        if data.get("code")!="0":
            raise RuntimeError("OKX funding API error: "+str(data.get("msg")))
        batch=data.get("data") or []
        if not batch: break
        oldest=min(int(r["fundingTime"]) for r in batch)
        for r in batch:
            ts=int(r["fundingTime"])
            if r.get("instId")!=inst:
                raise ValueError("Funding instrument mismatch")
            if ts>end: continue
            actual=r.get("realizedRate")
            if actual in (None,""):
                raise ValueError("Missing actual settled funding rate")
            rate=float(actual)
            if not math.isfinite(rate) or abs(rate)>=1:
                raise ValueError("Invalid funding rate")
            if ts in rows and rows[ts]!=rate:
                raise ValueError("Conflicting duplicate funding rate")
            rows[ts]=rate
        if oldest<=start or len(batch)<400: break
        if after is not None and oldest>=after:
            raise RuntimeError("Funding pagination did not advance")
        after=oldest
    else:
        raise RuntimeError("Funding pagination limit reached")
    # Keep the first earlier record if any; the comparison uses common coverage.
    keys=sorted(rows)
    cut=max(0,bisect_left(keys,start)-1)
    return [{"timestamp":k,"rate":rows[k]} for k in keys[cut:]]


def download_mark_opens(inst,start,end,opener=None):
    """Historical complete 1h mark candles; use mark open at hourly settlement."""
    rows={};after=None
    for _ in range(120):
        params={"instId":inst,"bar":"1H","limit":"100"}
        if after is not None:params["after"]=str(after)
        payload=_get_json(OKX+"/api/v5/market/history-mark-price-candles?"+urllib.parse.urlencode(params),opener=opener)
        if payload.get("code")!="0":raise RuntimeError("OKX mark history API error")
        batch=payload.get("data") or []
        if not batch:break
        oldest=min(int(r[0]) for r in batch)
        for r in batch:
            t=int(r[0])
            if len(r)<6 or r[5]!="1" or not start-HOUR<=t<end:continue
            value=float(r[1])
            if not math.isfinite(value) or value<=0:raise ValueError("Invalid mark price")
            if t in rows and rows[t]!=value:raise ValueError("Conflicting mark price")
            rows[t]=value
        if oldest<=start-HOUR or len(batch)<100:break
        if after is not None and oldest>=after:raise RuntimeError("Mark pagination did not advance")
        after=oldest
    else:raise RuntimeError("Mark pagination limit reached")
    if not rows:raise ValueError("No closed mark history")
    return rows


def attach_marks(rates,marks):
    """Trim only boundary settlements; never silently impute a missing interior mark."""
    first,last=min(marks),max(marks)
    result=[]
    for r in rates:
        t=int(r["timestamp"])
        if t<first or t>last:continue
        if t not in marks:raise ValueError("Missing hourly mark open for settlement")
        result.append({**r,"mark_open":marks[t]})
    validate_funding(result)
    return result


def validate_funding(rows):
    if len(rows)<2:
        raise ValueError("Insufficient settled funding records")
    ts=[int(r["timestamp"]) for r in rows]
    if any(t%HOUR for t in ts):
        raise ValueError("Settlement does not align with 1h mark-price proxy")
    if any(not math.isfinite(float(r["rate"])) or abs(float(r["rate"]))>=1 for r in rows):
        raise ValueError("Invalid settled funding rate")
    if any(not 0<b-a<=8*HOUR for a,b in zip(ts,ts[1:])):
        raise ValueError("Funding chronology/gap must be investigated rather than assumed zero")
    return ts


def add_funding(bars,trades,rows):
    """Approximate settlement using historical mark-price open; no funding at exact entry.

    Count a settlement at the start of an exit candle if entry predates it;
    for an intrabar exit the precise sequence is unknown. Conservative timing
    convention: at a stop gap on the settlement open, count a debit but not
    a credit. Non-settlement inputs are never used for signal features.
    """
    ts=validate_funding(rows)
    if any(not math.isfinite(float(r.get("mark_open",0))) or float(r.get("mark_open",0))<=0 for r in rows):
        raise ValueError("Missing or invalid settlement mark price")
    out=[]
    for trade in trades:
        entry_time=int(bars[trade["entry_index"]]["timestamp"])
        exit_open=int(bars[trade["exit_index"]]["timestamp"])
        sign=1 if trade["direction"]=="LONG" else -1
        cash=0.0; count=0
        for j in range(bisect_right(ts,entry_time),bisect_right(ts,exit_open)):
            stamp=ts[j]
            pnl=-sign*float(rows[j]["rate"])*float(rows[j]["mark_open"])
            if stamp==exit_open and trade["exit_reason"]=="STOP_GAP" and pnl>0:
                pnl=0.0
            cash+=pnl;count+=1
        entry=float(trade["entry"]);risk=abs(entry-float(trade["stop"]))
        net_pct=float(trade["net_return_pct"])+100*cash/entry
        out.append({**trade,"net_return_pct":net_pct,"net_r":net_pct/100*entry/risk,
                    "funding_estimated_pct":100*cash/entry,"funding_events":count})
    return out


def trend_indexes(spot):
    """Closed 15m and complete aligned 1h trends, with no future candles."""
    quarter={};hours=[];times=[];states=[]
    for i,r in enumerate(spot):
        t=int(r["timestamp"])+QUARTER
        quarter[t]=_trend(spot[max(0,i-59):i+1]) if i>=49 else "NEUTRAL"
        if i>=3 and t%HOUR==0:
            hours.append({"close":r["close"]})
            times.append(t);states.append(_trend(hours[-60:]) if len(hours)>=50 else "NEUTRAL")
    return quarter,times,states


def context_at(index,t,direction):
    quarter,times,states=index
    lower=quarter.get(t)
    j=bisect_right(times,t)-1
    if lower is None or j<0 or t-times[j]>=HOUR:return "UNAVAILABLE"
    upper=states[j]
    if lower==direction and upper==direction:return "CONFIRMED"
    if lower in ("LONG","SHORT") and lower!=direction or upper in ("LONG","SHORT") and upper!=direction:
        return "CONFLICT"
    return "NEUTRAL"


def structure_signal(five,quarter):
    if len(five)<55 or len(quarter)<55:return None
    direction=_trend(quarter)
    if direction=="NEUTRAL" or _trend(five)!=direction:return None
    p=float(quarter[-1]["close"]); prior=quarter[-21:-1]
    v=sum(float(b["volume"]) for b in prior)/20
    volume=float(quarter[-1]["volume"])/v if v>0 else 0
    atr=_atr_simple(quarter[:-1])
    if atr is None or atr<=0 or volume<1.5:return None
    if direction=="LONG":
        level=max(float(b["high"]) for b in prior)
        if not level<p<=level*1.01:return None
        stop=min(float(b["low"]) for b in quarter[-10:])-.25*atr
        sign=1
    else:
        level=min(float(b["low"]) for b in prior)
        if not level*.99<=p<level:return None
        stop=max(float(b["high"]) for b in quarter[-10:])+.25*atr
        sign=-1
    risk=abs(p-stop)
    if stop<=0 or sign*(p-stop)<=0 or not 0.008<=risk/p<=.03:return None
    target1,target2=p+sign*risk,p+sign*2*risk
    if min(target1,target2)<=0:return None
    return {"direction":direction,"stage":"STRUCTURE","signal_close":p,"stop":stop,
            "target1":target1,"target2":target2,"volume_ratio":volume,
            "signal_timestamp":quarter[-1]["timestamp"],"breakout_level":level}


def generate_events(five,quarter,spot):
    idx={int(b["timestamp"]):i for i,b in enumerate(five)}
    trends=trend_indexes(spot)
    out={m:[] for m in MODELS}
    for j,r in enumerate(quarter):
        t=int(r["timestamp"])+QUARTER
        i=idx.get(t-FIVE)
        if i is None or i>=len(five)-1:continue
        f=five[max(0,i-59):i+1];q=quarter[max(0,j-59):j+1]
        core=okx_signal(f,q)
        if core:
            out["OKX_CORE"].append((t,core))
            if context_at(trends,t,core["direction"])=="CONFIRMED":
                out["OKX_BINANCE_CONFIRMED"].append((t,core))
        structural=structure_signal(f,q)
        if structural and context_at(trends,t,structural["direction"])=="CONFIRMED":
            out["OKX_STRUCTURE"].append((t,structural))
    return out


def download_all(root,symbols,days):
    end=int(datetime.now(timezone.utc).timestamp()*1000)
    for symbol in symbols:
        if not symbol.isalnum() or symbol!=symbol.upper():
            raise ValueError("Invalid base symbol")
        inst=symbol+"-USDT-SWAP";p=root/symbol;p.mkdir(parents=True,exist_ok=True)
        for tf in ("5m","15m"):
            write_csv(download_okx(inst,tf,days,now_ms=end),str(p/(tf+".csv")))
        write_csv(download_binance(symbol+"USDT","15m",days,now_ms=end),str(p/"spot15m.csv"))
        rates=download_funding(inst,end-days*DAY,end)
        marks=download_mark_opens(inst,end-days*DAY,end)
        rates=attach_marks(rates,marks)
        (p/"funding.json").write_text(json.dumps(rates,allow_nan=False)+"\n")
        print("Downloaded",symbol,flush=True)


def build_report(root):
    data={};events={m:{} for m in MODELS};funding={};hashes={};integrity={}
    starts=[];ends=[]
    for p in sorted(root.iterdir()):
        if not p.is_dir():continue
        symbol=p.name
        f,q,s=(load_candles(p/a) for a in ("5m.csv","15m.csv","spot15m.csv"))
        integrity[symbol]=check_aggregation(f,q);_validate(s,symbol+" Binance Spot",duration_ms=QUARTER)
        funding[symbol]=json.loads((p/"funding.json").read_text())
        rates=validate_funding(funding[symbol])
        starts.append(max(int(f[0]["timestamp"]),int(q[0]["timestamp"]),int(s[0]["timestamp"]))+WARMUP)
        starts.append(rates[0]+FIVE)
        ends.append(min(int(f[-1]["timestamp"])+FIVE,int(q[-1]["timestamp"])+QUARTER,
                        int(s[-1]["timestamp"])+QUARTER,rates[-1]))
        data[symbol]=f
        per=generate_events(f,q,s)
        for m in MODELS:events[m][symbol]=per[m]
        hashes[symbol]={a:hashlib.sha256((p/a).read_bytes()).hexdigest() for a in ("5m.csv","15m.csv","spot15m.csv","funding.json")}
        print(symbol,{m:len(per[m]) for m in MODELS},flush=True)
    if not data:raise ValueError("No contract histories")
    start=((max(starts)+QUARTER-1)//QUARTER)*QUARTER;end=min(ends)//QUARTER*QUARTER
    if end-start<30*DAY:raise ValueError("Less than 30 common days of funding/candles")
    def adjust(symbol,bars,trades):return add_funding(bars,trades,funding[symbol])
    results={}
    for m in MODELS:
        r=run_model(data,events[m],start,end,key_mode="okx",trade_adjuster=adjust)
        r["target_1R_sensitivity"]=r.pop("target_2R_sensitivity")
        r["gate"]=screen(r)
        results[m]=r
        print(m,r["ideal"]["pooled"],r["gate"]["status"],flush=True)
    return {"market":"OKX_USDT_SWAP_LONG_SHORT","research_only":True,"deployment_authorized":False,
            "start_utc":iso(start),"end_utc_exclusive":iso(end),"days":(end-start)/DAY,
            "symbols":sorted(data),"input_sha256":hashes,"cross_timeframe_checked":integrity,
            "funding_coverage":{k:{"records":len(v),"first_utc":iso(int(v[0]["timestamp"])),
                                   "last_utc":iso(int(v[-1]["timestamp"]))} for k,v in funding.items()},
            "fixed_primary_target":"2R from original signal","funding":"actual settled rates, historical hourly mark open at settlement as price proxy",
            "results":results,"limitations":["Historical mark opens approximate settlement value; no orderbook, leverage, liquidation or actual fills.",
               "Selected contracts and historical research; forward performance unproven.",
               "Binance Spot is context only, never used for swap execution prices.",
               "Funding availability limited; common history clipped to settled-rate coverage.",
               "Sparse cadence is a signal-sampling sensitivity, not exact scheduler replay."]}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data-dir",required=True);p.add_argument("--output",required=True)
    p.add_argument("--download",action="store_true");p.add_argument("--days",type=int,default=90)
    p.add_argument("--symbols",default=",".join(DEFAULT_SYMBOLS))
    a=p.parse_args();root=Path(a.data_dir)
    if a.download:download_all(root,[x.strip().upper() for x in a.symbols.split(",") if x.strip()],a.days)
    report=build_report(root)
    Path(a.output).write_text(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False)+"\n")


if __name__=="__main__":main()
