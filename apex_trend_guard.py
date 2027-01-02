"""Strict, causal multi-timeframe direction consistency for RESEARCH only.

Build aligned complete UTC 1h and 4h candles from one venue's 15m series.
Never use a forming higher timeframe candle, or treat missing/stale/neutral
data as confirmation. This module does not send notifications or place orders.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter

from apex_live_backtest import _validate
from apex_live_signals import _trend

QUARTER=900_000
HOUR=4*QUARTER
FOUR_HOUR=4*HOUR
DIRECTIONS=("LONG","SHORT")


def closed_trend_index(rows, timeframe_ms):
    if timeframe_ms not in (QUARTER,HOUR,FOUR_HOUR):
        raise ValueError("Unsupported trend timeframe")
    _validate(rows,"trend source",duration_ms=QUARTER)
    count=timeframe_ms//QUARTER
    closes=[];times=[];states=[]
    for i,row in enumerate(rows):
        end=int(row["timestamp"])+QUARTER
        if end%timeframe_ms or i+1<count:
            continue
        # With validated contiguous quarters and a UTC-aligned end, exactly
        # count fully closed quarter bars constitute one complete higher bar.
        closes.append({"close":float(row["close"])})
        times.append(end)
        states.append(_trend(closes[-60:]) if len(closes)>=50 else "UNAVAILABLE")
    return times,states,timeframe_ms


def trend_as_of(index,signal_close_ms):
    times,states,tf=index
    t=int(signal_close_ms)
    pos=bisect_right(times,t)-1
    if pos<0 or t-times[pos]>=tf:
        return "UNAVAILABLE"
    return states[pos]


def build_trend_context(okx_rows,spot_rows):
    """Keep both venues separate. No Binance prices used for OKX price plans."""
    return {f"{venue}_{label}": closed_trend_index(rows,tf)
            for venue,rows in (("OKX",okx_rows),("BINANCE",spot_rows))
            for label,tf in (("15M",QUARTER),("1H",HOUR),("4H",FOUR_HOUR))}


def assess_direction(context,signal_close_ms,direction):
    if direction not in DIRECTIONS:
        raise ValueError("Unsupported signal direction")
    required=("OKX_15M","OKX_1H","OKX_4H","BINANCE_15M","BINANCE_1H","BINANCE_4H")
    observed={key:trend_as_of(context[key],signal_close_ms) if key in context else "UNAVAILABLE"
              for key in required}
    opposite="SHORT" if direction=="LONG" else "LONG"
    conflicts=[k for k,v in observed.items() if v==opposite]
    unavailable=[k for k,v in observed.items() if v=="UNAVAILABLE"]
    neutral=[k for k,v in observed.items() if v=="NEUTRAL"]
    status=("CONFLICT" if conflicts else "UNAVAILABLE" if unavailable else
            "NEUTRAL" if neutral else "ALIGNED" if all(v==direction for v in observed.values())
            else "UNAVAILABLE")
    return {"status":status,"direction":direction,"observed":observed,
            "conflicts":conflicts,"unavailable":unavailable,"neutral":neutral,
            "eligible":status=="ALIGNED"}


def filter_directional_events(events,context):
    accepted=[];counts=Counter(); conflicting_tf=Counter()
    for t,signal in events:
        assessment=assess_direction(context,t,signal["direction"])
        counts[assessment["status"]]+=1
        for k in assessment["conflicts"]:conflicting_tf[k]+=1
        if assessment["eligible"]:
            accepted.append((t,{**signal,"trend_guard":assessment["observed"]}))
    return accepted,{"evaluated":len(events),"status_counts":dict(counts),
                     "opposite_trend_counts_by_timeframe":dict(conflicting_tf),
                     "accepted":len(accepted)}
