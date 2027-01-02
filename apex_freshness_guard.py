"""Research-only, fail-closed signal freshness and executable geometry.

The guard accepts timestamped evidence, never sends alerts or places orders.
Historical replay uses the next 5m candle open as a quote proxy. A live
implementation also needs timestamped current-bar or tick path evidence.
"""
from __future__ import annotations

import math

FIVE=300_000
TEN_MINUTES=600_000
QUOTE_MAX_AGE=60_000
MAX_DRIFT_R=.25
MIN_NET_REWARD_RISK=1.5


def assess_freshness(signal,signal_close_ms,decision_ms,quote,quote_ms,
                     completed_bars,trend_ok,trend_5m,*,fee_bps=5,slip_bps=5,
                     max_age_ms=TEN_MINUTES,partial_range=None,enforce_price_quality=True):
    """All completed bars since signal plus a current partial range if needed.

    partial_range is (observed_high, observed_low) from current 5m open to
    decision time, not full future candle OHLC. No data means no approval.
    Age is measured from the original signal's close, not its open time.
    enforce_price_quality=False is an exploratory ablation only, not live approval.
    """
    def reject(reason,**details):return {"eligible":False,"reason":reason,**details}
    if not trend_ok or trend_5m!=signal.get("direction"):
        return reject("TREND_NOT_ALIGNED")
    try:
        t,now,qt=int(signal_close_ms),int(decision_ms),int(quote_ms)
        p,origin,stop,target=(float(v) for v in (quote,signal["signal_close"],signal["stop"],signal["target2"]))
        fee,slip=float(fee_bps)/10_000,float(slip_bps)/10_000
        direction=signal["direction"]
        if direction not in ("LONG","SHORT") or t%FIVE or not 0<=max_age_ms<=TEN_MINUTES:
            return reject("INVALID_PLAN")
        if not all(math.isfinite(v) and v>0 for v in (p,origin,stop,target)) or not 0<=fee<1 or not 0<=slip<1:
            return reject("INVALID_PLAN")
    except (KeyError,TypeError,ValueError,OverflowError):
        return reject("INVALID_PLAN")
    age=now-t
    if age<0:return reject("FUTURE_SIGNAL")
    if age>max_age_ms:return reject("EXPIRED",age_ms=age)
    if not 0<=now-qt<=QUOTE_MAX_AGE or qt<t:
        return reject("STALE_QUOTE",age_ms=age)
    sign=1 if direction=="LONG" else -1
    planned=sign*(origin-stop)
    if planned<=0 or sign*(target-origin)<=0:return reject("INVALID_PLAN")
    # Must know all completed post-signal bars, no duplicate, stale, gap, or future data.
    current_open=now//FIVE*FIVE
    expected=list(range(t,current_open,FIVE))
    try:
        bars=list(completed_bars)
        if [int(b["timestamp"]) for b in bars]!=expected:
            return reject("MISSING_OR_FUTURE_PATH",age_ms=age)
        ranges=[(float(b["high"]),float(b["low"])) for b in bars]
        if now%FIVE:
            if partial_range is None:return reject("MISSING_CURRENT_PATH",age_ms=age)
            ranges.append(tuple(float(v) for v in partial_range))
        elif partial_range is not None:
            return reject("INVALID_CURRENT_PATH",age_ms=age)
        if any(not math.isfinite(h) or not math.isfinite(l) or not h>=l>0 for h,l in ranges):
            return reject("INVALID_PATH",age_ms=age)
        if now%FIVE and not ranges[-1][1]<=p<=ranges[-1][0]:
            return reject("QUOTE_PATH_MISMATCH",age_ms=age)
    except (TypeError,ValueError,KeyError,OverflowError):
        return reject("INVALID_PATH",age_ms=age)
    if any((l<=stop or h>=target) if sign==1 else (h>=stop or l<=target) for h,l in ranges):
        return reject("LEVEL_ALREADY_TOUCHED",age_ms=age)
    if sign*(p-stop)<=0 or sign*(target-p)<=0:
        return reject("PRICE_OUTSIDE_PLAN",age_ms=age)
    drift=abs(p-origin)/planned
    if enforce_price_quality and drift>MAX_DRIFT_R+1e-12:return reject("PRICE_DRIFT",age_ms=age,drift_r=drift)
    # Conservative estimated entry/exit friction; no funding forecast.
    fill=p*(1+sign*slip)
    stop_fill=stop*(1-sign*slip)
    target_fill=target*(1-sign*slip)
    net_loss=sign*(fill-stop_fill)+2*fee*fill
    net_reward=sign*(target_fill-fill)-2*fee*fill
    if net_loss<=0 or net_reward<=0:return reject("INVALID_NET_GEOMETRY",age_ms=age)
    rr=net_reward/net_loss
    if enforce_price_quality and rr<MIN_NET_REWARD_RISK:return reject("INSUFFICIENT_NET_RR",age_ms=age,drift_r=drift,net_rr=rr)
    return {"eligible":True,"reason":"FRESH","age_ms":age,"drift_r":drift,"net_rr":rr,"quote":p}
