"""One-shot APEX shadow observation of public markets, no alerts/orders.

Only four fixed research assets, no keys, accounts, Telegram, private endpoints,
leverage, or scheduler state. A live observation is an engineering check, not
prospective performance approval. Native timeframes must agree with available
lower-timeframe closes; stale/missing inputs fail closed.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
import json
import math
from pathlib import Path
import time
import urllib.parse

from apex_data_downloader import _get_json,OKX,BINANCE
from apex_freshness_guard import FIVE,QUOTE_MAX_AGE,assess_freshness
from apex_live_backtest import _validate
from apex_live_signals import _trend,okx_signal
from apex_okx_research import structure_signal
from apex_model_compare import QUARTER
from apex_trend_guard import HOUR,FOUR_HOUR

ASSETS=("BTC","ETH","SOL","XRP")
TIMEFRAMES={"5M":FIVE,"15M":QUARTER,"1H":HOUR,"4H":FOUR_HOUR}
OKX_BARS={"5M":"5m","15M":"15m","1H":"1H","4H":"4H"}
BN_BARS={"15M":"15m","1H":"1h","4H":"4h"}
REQUIRED=("OKX_5M","OKX_15M","OKX_1H","OKX_4H","BINANCE_15M","BINANCE_1H","BINANCE_4H")


def now_ms():return time.time_ns()//1_000_000


def iso_ms(t):return datetime.fromtimestamp(t/1000,timezone.utc).isoformat()


def parse_okx(payload,tf,received):
    if payload.get("code")!="0":raise ValueError("OKX market API unavailable")
    rows=[];partial=None;seen=set()
    for c in payload.get("data",[]):
        stamp=int(c[0])
        if stamp in seen:raise ValueError("Duplicate OKX candle")
        seen.add(stamp)
        row={"timestamp":stamp,"open":float(c[1]),"high":float(c[2]),"low":float(c[3]),"close":float(c[4]),"volume":float(c[5])}
        if len(c)<9 or c[8] not in ("0","1"):raise ValueError("Unknown OKX candle confirmation")
        if c[8]=="1" and stamp+tf<=received:rows.append(row)
        elif c[8]=="0" and stamp<=received<stamp+tf:
            if partial is not None:raise ValueError("Duplicate partial OKX candle")
            partial=row
    rows.sort(key=lambda x:x["timestamp"]);_validate(rows,"OKX",duration_ms=tf)
    if partial is not None:
        o,h,l,c,v=(partial[k] for k in ("open","high","low","close","volume"))
        if not all(math.isfinite(x) for x in (o,h,l,c,v)) or not h>=max(o,c,l) or not 0<l<=min(o,c) or v<0:
            raise ValueError("Invalid partial candle")
    return rows,partial


def parse_binance(payload,tf,received):
    if not isinstance(payload,list):raise ValueError("Binance market API unavailable")
    rows=[];seen=set()
    for c in payload:
        stamp=int(c[0])
        if stamp in seen:raise ValueError("Duplicate Binance candle")
        seen.add(stamp)
        if int(c[6])!=stamp+tf-1:raise ValueError("Binance candle duration mismatch")
        if stamp+tf<=received:
            rows.append({"timestamp":stamp,"open":float(c[1]),"high":float(c[2]),"low":float(c[3]),"close":float(c[4]),"volume":float(c[7])})
    rows.sort(key=lambda x:x["timestamp"]);_validate(rows,"Binance",duration_ms=tf)
    return rows


def closed_slice(rows,tf,asof):
    _validate(rows,"native candle series",duration_ms=tf)
    eligible=[r for r in rows if int(r["timestamp"])+tf<=asof]
    expected=asof//tf*tf
    if len(eligible)<60 or int(eligible[-1]["timestamp"])+tf!=expected:
        raise ValueError("Missing latest completed candle or warmup")
    return eligible[-60:]


def verify_native(lower,higher,lower_tf,higher_tf):
    """Native timeframes must agree wherever lower bars cover a full higher bar."""
    idx={int(r["timestamp"]):r for r in lower};n=higher_tf//lower_tf;checked=0
    for h in higher:
        t=int(h["timestamp"])
        if any(t+j*lower_tf not in idx for j in range(n)):continue
        lowbars=[idx[t+j*lower_tf] for j in range(n)]
        ohlc={"open":lowbars[0]["open"],"close":lowbars[-1]["close"],
              "high":max(r["high"] for r in lowbars),"low":min(r["low"] for r in lowbars)}
        if any(not math.isclose(float(h[k]),float(v),rel_tol=1e-8,abs_tol=1e-12) for k,v in ohlc.items()):
            raise ValueError("Native timeframe price mismatch")
        checked+=1
    if not checked:raise ValueError("No overlap for native timeframe check")
    return checked


def aligned_states(series,when):
    return {name:_trend(closed_slice(series[name],TIMEFRAMES[name.split("_")[1]],when))
            for name in REQUIRED}


def candle_consistency(series):
    checks={}
    for venue,low,hi in (("OKX","5M","15M"),("OKX","15M","1H"),("OKX","15M","4H"),
                         ("BINANCE","15M","1H"),("BINANCE","15M","4H")):
        checks[f"{venue}_{low}_{hi}"]=verify_native(series[f"{venue}_{low}"],series[f"{venue}_{hi}"],TIMEFRAMES[low],TIMEFRAMES[hi])
    return checks


def assess_snapshot(asset,started,decided,series,quote,quote_ms,partial,partial_received):
    """Deterministic snapshot evaluation; never use forming bars as signals."""
    slot=started//QUARTER*QUARTER
    if decided<started:raise ValueError("Clock reversed")
    if not math.isfinite(float(quote)) or float(quote)<=0 or not 0<=decided-quote_ms<=QUOTE_MAX_AGE:
        raise ValueError("Stale or invalid market quote")
    consistency=candle_consistency(series)
    at_signal=aligned_states(series,slot)
    at_decision=aligned_states(series,decided)
    f=closed_slice(series["OKX_5M"],FIVE,slot);q=closed_slice(series["OKX_15M"],QUARTER,slot)
    wait=[b for b in series["OKX_5M"] if slot<=int(b["timestamp"]) and int(b["timestamp"])+FIVE<=decided]
    observed_range=None
    if decided%FIVE and partial is not None and int(partial["timestamp"])==decided//FIVE*FIVE and 0<=decided-partial_received<=10_000:
        observed_range=(float(partial["high"]),float(partial["low"]))
    if decided%FIVE and (observed_range is None or quote_ms<decided//FIVE*FIVE or not observed_range[1]<=quote<=observed_range[0]):
        raise ValueError("Current path missing or inconsistent with quote")
    models={}
    for name,signal in (("OKX_CORE",okx_signal(f,q)),("OKX_STRUCTURE",structure_signal(f,q))):
        if signal is None:
            models[name]={"status":"NO_SETUP"}
            continue
        direction=signal["direction"]
        plan={k:signal[k] for k in ("direction","signal_close","stop","target2")}
        if not all(v==direction for v in at_signal.values()):
            models[name]={"status":"REJECTED","reason":"SIGNAL_TREND_NOT_ALIGNED","plan":plan}
            continue
        eligible=all(v==direction for v in at_decision.values())
        safety=assess_freshness(signal,slot,decided,quote,quote_ms,wait,eligible,at_decision["OKX_5M"],partial_range=observed_range,enforce_price_quality=False)
        quality=assess_freshness(signal,slot,decided,quote,quote_ms,wait,eligible,at_decision["OKX_5M"],partial_range=observed_range)
        models[name]={"status":"SHADOW_ONLY","plan":plan,"safety_only":safety,"full_gate":quality}
    return {"asset":asset,"status":"OBSERVED","signal_close_utc":iso_ms(slot),"started_utc":iso_ms(started),
            "decision_utc":iso_ms(decided),"elapsed_ms":decided-started,"signal_age_ms":decided-slot,
            "market_quote":quote,"quote_utc":iso_ms(quote_ms),"quote_age_ms":decided-quote_ms,
            "at_signal":at_signal,"at_decision":at_decision,"native_consistency":consistency,
            "models":models,"partial_path_available":observed_range is not None or not decided%FIVE}


def get_market(asset,fetch=_get_json,clock=now_ms):
    if asset not in ASSETS:raise ValueError("Not a fixed research asset")
    series={};partial=None;partial_received=None
    inst=asset+"-USDT-SWAP";symbol=asset+"USDT"
    def okx_get(label):
        url=OKX+"/api/v5/market/candles?"+urllib.parse.urlencode({"instId":inst,"bar":OKX_BARS[label],"limit":100})
        x=fetch(url);received=clock()
        return parse_okx(x,TIMEFRAMES[label],received),received
    for label in ("15M","1H","4H"):
        (series["OKX_"+label],_),_=okx_get(label)
    for label in ("15M","1H","4H"):
        url=BINANCE+"/api/v3/klines?"+urllib.parse.urlencode({"symbol":symbol,"interval":BN_BARS[label],"limit":100})
        x=fetch(url);series["BINANCE_"+label]=parse_binance(x,TIMEFRAMES[label],clock())
    # Fetch current per-contract last trade quote, then current 5m path.
    x=fetch(OKX+"/api/v5/market/ticker?"+urllib.parse.urlencode({"instId":inst}))
    if x.get("code")!="0" or len(x.get("data",[]))!=1:raise ValueError("Quote API unavailable")
    tick=x["data"][0]
    if tick["instId"]!=inst:raise ValueError("Quote instrument mismatch")
    quote,quote_ms=float(tick["last"]),int(tick["ts"])
    if not math.isfinite(quote) or quote<=0:raise ValueError("Invalid quote")
    (series["OKX_5M"],partial),partial_received=okx_get("5M")
    return series,quote,quote_ms,partial,partial_received


def observe_asset(asset,fetch=_get_json,clock=now_ms):
    started=clock()
    try:
        args=get_market(asset,fetch,clock);decided=clock()
        return assess_snapshot(asset,started,decided,*args)
    except Exception as exc:
        # Public data failures are explicit observations, not fabricated signals.
        return {"asset":asset,"status":"DATA_UNAVAILABLE","started_utc":iso_ms(started),
                "decision_utc":iso_ms(clock()),"error_type":type(exc).__name__,"reason":str(exc)[:180]}


def run_shadow():
    started=now_ms()
    with ThreadPoolExecutor(max_workers=2) as pool:rows=list(pool.map(observe_asset,ASSETS))
    return {"research_only":True,"deployment_authorized":False,"notifications_sent":0,"orders_placed":0,
            "started_utc":iso_ms(started),"finished_utc":iso_ms(now_ms()),
            "observed_assets":sum(r["status"]=="OBSERVED" for r in rows),"total_assets":len(rows),"assets":rows,
            "limitations":["One observation, not a track record. No live system changed.",
                           "Last-trade quote is not a guaranteed executable bid/ask; the current candle is an observed API snapshot, not complete tick-level execution proof.",
                           "If any required closed candle or current path is missing, candidate approval must fail closed."]}


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--output",required=True)
    a=p.parse_args();report=run_shadow()
    Path(a.output).write_text(json.dumps(report,indent=2,allow_nan=False)+"\n")
    print("Shadow observation complete:",report["observed_assets"],"/",report["total_assets"],"assets; no alerts, no orders.")
    if report["observed_assets"]==0:raise SystemExit("All market observations unavailable; review artifact.")


if __name__=="__main__":main()
