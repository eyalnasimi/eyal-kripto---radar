"""Research-only logistic classifier for pre-breakout FOLLOWTHROUGH.

Chronological train/validation/test, with labels completed inside each window.
Fixed transparent features, standardization fitted on TRAIN ONLY, fixed L2
penalty and optimizer. Threshold chosen on VALIDATION ONLY. History was already
examined in other research; this is not a pristine or prospective holdout.
No trading, credentials, alerts, or claims of calibrated trading probabilities.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from statistics import mean

from apex_live_backtest import _validate, load_candles
from apex_live_signals import _atr_simple, _ema
from apex_select import bullish_as_of, hourly_trend_index
from apex_quality_report import iso
from apex_watch_metrics import BAR, DAY, HORIZON, WARMUP, baseline_watches, dedupe_watch_episodes, label_watch

FEATURES = (
    "distance_to_level_atr", "prior_range_contraction", "prior_atr_ratio",
    "prior_volume_dryup", "watch_volume_ratio", "asset_return_4h", "btc_return_4h",
    "relative_strength_5h", "close_above_ema20_atr", "ema20_minus_ema50_atr",
    "close_fraction_of_range", "asset_hourly_bullish", "btc_hourly_bullish",
)
THRESHOLDS = (.30,.35,.40,.45,.50,.55,.60,.65)
MIN_VALIDATION_PRECISION = .45
MIN_VALIDATION_ALERTS = 50
L2 = .05
ITERATIONS = 300
LEARNING_RATE = .15


def sigmoid(z):
    if z >= 0:
        return 1/(1+math.exp(-z))
    e=math.exp(z)
    return e/(1+e)


def make_features(asset, i, watch, btc_by_ts, asset_regime, btc_regime):
    if i < 60 or int(asset[i]["timestamp"]) != int(watch["timestamp"]):
        return None
    t = int(watch["timestamp"])
    b0 = btc_by_ts.get(t)
    b16 = btc_by_ts.get(int(asset[i-16]["timestamp"]))
    b20 = btc_by_ts.get(int(asset[i-20]["timestamp"]))
    if None in (b0,b16,b20) or min(b0,b16,b20)<=0:
        return None
    hist = asset[max(0,i-79):i+1]
    closes = [float(b["close"]) for b in hist]
    close = closes[-1]
    atr = _atr_simple(asset[i-14:i+1])
    prior14, prior50 = _atr_simple(asset[i-51:i],14), _atr_simple(asset[i-51:i],50)
    recent10, older10 = asset[i-10:i], asset[i-20:i-10]
    range_of = lambda bars: max(float(x["high"]) for x in bars)-min(float(x["low"]) for x in bars)
    vr, vp = mean(float(b["volume"]) for b in recent10), mean(float(b["volume"]) for b in asset[i-30:i-10])
    avg = mean(float(b["volume"]) for b in asset[i-20:i])
    e20,e50 = _ema(closes,20),_ema(closes,50)
    bar=asset[i]
    span=float(bar["high"])-float(bar["low"])
    if min(atr,prior50,range_of(older10),vp,avg)<=0:
        return None
    features = [
        (float(watch["resistance"])-close)/atr,
        range_of(recent10)/range_of(older10), prior14/prior50,
        vr/vp, float(bar["volume"])/avg,
        math.log(close/float(asset[i-16]["close"])),
        math.log(b0/b16),
        math.log((close/b0)/(float(asset[i-20]["close"])/b20)),
        (close-e20)/atr, (e20-e50)/atr,
        (close-float(bar["low"]))/span if span>0 else .5,
        float(bullish_as_of(asset_regime,t+BAR)), float(bullish_as_of(btc_regime,t+BAR)),
    ]
    if not all(math.isfinite(x) for x in features):
        return None
    return features


def fit(train, *, iterations=ITERATIONS, learning_rate=LEARNING_RATE, l2=L2):
    """Full-batch regularized logistic regression; intercept unpenalized."""
    if not train or len({r["y"] for r in train})!=2:
        raise ValueError("Training needs both classes")
    width=len(train[0]["x"])
    if any(len(r["x"])!=width or not all(math.isfinite(z) for z in r["x"]) or r["y"] not in (0,1) for r in train):
        raise ValueError("Invalid feature row")
    centers=[mean(r["x"][j] for r in train) for j in range(width)]
    scales=[max(1e-12, math.sqrt(mean((r["x"][j]-centers[j])**2 for r in train))) for j in range(width)]
    x=[[max(-8,min(8,(z-centers[j])/scales[j])) for j,z in enumerate(r["x"])] for r in train]
    y=[r["y"] for r in train]
    rate=mean(y)
    weights=[0.0]*width
    intercept=math.log(rate/(1-rate))
    for _ in range(iterations):
        g=[0.0]*width
        gi=0.0
        for xs, label in zip(x,y):
            err=sigmoid(intercept+sum(w*z for w,z in zip(weights,xs)))-label
            gi+=err
            for j,z in enumerate(xs):
                g[j]+=err*z
        n=len(x)
        intercept-=learning_rate*gi/n
        weights=[w-learning_rate*(g[j]/n+l2*w) for j,w in enumerate(weights)]
    return {"centers":centers,"scales":scales,"weights":weights,"intercept":intercept,
            "train_positive_rate":rate,"iterations":iterations,"l2":l2}


def predict(model, x):
    if len(x)!=len(model["weights"]):
        raise ValueError("Feature count mismatch")
    scaled=[max(-8,min(8,(z-a)/s)) for z,a,s in zip(x,model["centers"],model["scales"])]
    return sigmoid(model["intercept"]+sum(w*z for w,z in zip(model["weights"],scaled)))


def assess(rows, model, threshold=None):
    probs=[predict(model,r["x"]) for r in rows]
    actual=[r["y"] for r in rows]
    positives=sum(actual)
    selected=[y for y,p in zip(actual,probs) if threshold is not None and p>=threshold]
    base_rate=model["train_positive_rate"]
    return {"episodes":len(rows),"positives":positives,
            "baseline_precision_pct":100*positives/len(rows) if rows else None,
            "brier":mean((p-y)**2 for p,y in zip(probs,actual)) if rows else None,
            "train_base_rate_brier":mean((base_rate-y)**2 for y in actual) if rows else None,
            "threshold":threshold,"selected":len(selected) if threshold is not None else None,
            "selected_positives":sum(selected) if threshold is not None else None,
            "selected_precision_pct":100*mean(selected) if selected else None,
            "coverage_pct":100*len(selected)/len(rows) if rows and threshold is not None else None,
            "recall_pct":100*sum(selected)/positives if positives and threshold is not None else None}


def choose_threshold(validation, model):
    rows=[assess(validation,model,t) for t in THRESHOLDS]
    qualified=[r for r in rows if r["selected"]>=MIN_VALIDATION_ALERTS and
               r["selected_precision_pct"] is not None and r["selected_precision_pct"]>=100*MIN_VALIDATION_PRECISION]
    # Most coverage among qualifying validation thresholds; no access to test here.
    winner=max(qualified,key=lambda r:(r["selected"],r["selected_precision_pct"])) if qualified else None
    return (winner["threshold"] if winner else None), rows


def build_report(root):
    root=Path(root); data={}; hashes={}
    for p in sorted(root.glob("*/15m.csv")):
        data[p.parent.name]=load_candles(p)
        _validate(data[p.parent.name],p.parent.name,duration_ms=BAR)
        hashes[p.parent.name]=hashlib.sha256(p.read_bytes()).hexdigest()
    if "BTCUSDT" not in data or len(data)<2:
        raise ValueError("BTC benchmark plus asset histories required")
    start=max(int(a[0]["timestamp"]) for a in data.values())+WARMUP*BAR
    end=min(int(a[-1]["timestamp"])+BAR for a in data.values())
    if end-start<270*DAY:
        raise ValueError("At least 270 days after common warmup required")
    split={"train":(start,end-180*DAY),"validation":(end-180*DAY,end-90*DAY),"test":(end-90*DAY,end)}
    btc=data.pop("BTCUSDT")
    btc_by_ts={int(b["timestamp"]):float(b["close"]) for b in btc}
    btc_regime=hourly_trend_index(btc)
    samples={k:[] for k in split}
    for symbol,asset in sorted(data.items()):
        idx={int(b["timestamp"]):i for i,b in enumerate(asset)}
        watches=baseline_watches(asset)
        asset_regime=hourly_trend_index(asset)
        for kind,(a,b) in split.items():
            selected,_=dedupe_watch_episodes(watches,a,b)
            for watch in selected:
                i=idx[int(watch["timestamp"])]
                x=make_features(asset,i,watch,btc_by_ts,asset_regime,btc_regime)
                if x is None:
                    continue
                label=label_watch(asset,i,watch)
                if label["outcome"]=="UNSCORABLE":
                    continue
                samples[kind].append({"x":x,"y":int(label["outcome"]=="FOLLOWTHROUGH"),
                    "time":int(watch["timestamp"])+BAR,"symbol":symbol})
        print(symbol,{k:sum(r["symbol"]==symbol for r in v) for k,v in samples.items()},flush=True)
    # Invariant: each outcome is fully determined before the next window starts.
    for kind,(a,b) in split.items():
        if not all(a<=r["time"] and r["time"]+HORIZON*BAR<=b for r in samples[kind]):
            raise RuntimeError("Label leaks across chronological split")
    model=fit(samples["train"])
    threshold, validation_grid=choose_threshold(samples["validation"],model)
    # Test score quality evaluated once; selection metrics omitted if validation fails.
    results={k:assess(rows,model,threshold) for k,rows in samples.items()}
    return {"research_only":True,"deployment_authorized":False,"market":"BINANCE_SPOT_LONG_WATCH_ONLY",
            "target":"close >= fixed resistance + 1 ATR after volume-confirmed breakout within 4h",
            "splits":{k:{"start_utc":iso(a),"end_utc_exclusive":iso(b)} for k,(a,b) in split.items()},
            "feature_names":list(FEATURES),"model":model,"input_sha256":hashes,
            "validation_gate":{"min_selected":MIN_VALIDATION_ALERTS,"min_precision_pct":100*MIN_VALIDATION_PRECISION,
                               "threshold_candidates":list(THRESHOLDS),"chosen_threshold":threshold},
            "validation_grid":validation_grid,"results":results,
            "status":"VALIDATION_REJECTED" if threshold is None else "TEST_EVALUATED_RESEARCH_ONLY",
            "limitations":["Selected asset history was previously examined for other research; test is not pristine.",
                           "Episodes overlap across correlated assets; no independent-sample guarantee.",
                           "Classifier scores are not calibrated trade probabilities; Brier reported for diagnostic use.",
                           "This learns watch follow-through, not profitability, and never authorizes execution."]}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data-dir",required=True); p.add_argument("--output",default="watch_model.json")
    args=p.parse_args(); r=build_report(args.data_dir)
    print(r["status"],r["validation_gate"],r["results"],flush=True)
    Path(args.output).write_text(json.dumps(r,ensure_ascii=False,indent=2,allow_nan=False)+"\n")


if __name__=="__main__":
    main()
