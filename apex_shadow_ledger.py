"""Research-only observation ledger: every planned 15m window is accounted for.

Inputs are retained shadow-session JSON artifacts, not historical backfilled
signals. Re-audit each source, retain source hashes, include missing windows, and
refuse duplicate slots rather than selecting the most attractive observation.
No network, trading, Telegram, positions or credentials.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

from apex_model_compare import QUARTER
from apex_shadow_scan import ASSETS
from apex_shadow_session import audit_observation,parse_utc,iso_ms,atomic_json

MODELS=("OKX_CORE","OKX_STRUCTURE")
PROFILES=("safety_only","full_gate")
RULE_FILES=("apex_live_signals.py","apex_okx_research.py","apex_trend_guard.py",
            "apex_freshness_guard.py","apex_shadow_scan.py","apex_shadow_session.py",
            "apex_data_downloader.py","apex_live_backtest.py","apex_model_compare.py",
            "apex_quality_report.py","apex_indicators.py","apex_shadow_ledger.py","apex_shadow_paper.py")
SCHEMA="nasimi-apex-shadow-ledger-v1"


def lock_rules(root=None):
    root=Path(root) if root is not None else Path(__file__).resolve().parent
    return {f:hashlib.sha256((root/f).read_bytes()).hexdigest() for f in RULE_FILES}


def sha256_bytes(raw):return hashlib.sha256(raw).hexdigest()


def source_from_file(path,run_id,artifact_id,archive_sha256):
    p=Path(path);raw=p.read_bytes()
    if int(run_id)<=0 or int(artifact_id)<=0 or len(archive_sha256)!=64 or any(c not in "0123456789abcdef" for c in archive_sha256):
        raise ValueError("Invalid source provenance")
    return {"run_id":int(run_id),"artifact_id":int(artifact_id),"archive_sha256":archive_sha256,
            "report_sha256":sha256_bytes(raw),"report":json.loads(raw)}


def validate_source(src):
    r=src["report"]
    if (r.get("research_only") is not True or r.get("deployment_authorized") is not False
            or r.get("notifications_sent")!=0 or r.get("orders_placed")!=0):
        raise ValueError("Invalid research-only source")
    planned=[parse_utc(x) for x in r["planned_slots_utc"]]
    if not planned or any(t%QUARTER for t in planned) or any(b-a!=QUARTER for a,b in zip(planned,planned[1:])):
        raise ValueError("Malformed planned slots")
    seen={}
    for w in r["windows"]:
        t=parse_utc(w["expected_slot_utc"])
        if t not in planned or t in seen:raise ValueError("Unexpected or duplicate recorded slot")
        if w["status"]=="OBSERVED":
            audit=audit_observation(w["observation"],t)
            if audit!=w["audit"]:raise ValueError("Stored audit does not reproduce")
            if audit["critical_guard_violations"]:raise ValueError("Critical guard violation in source")
        elif w["status"] not in ("MISSED","FAILED"):
            raise ValueError("Unknown recorded window status")
        seen[t]=w
    if r.get("completed") is True and set(seen)!=set(planned):
        raise ValueError("Completed source lacks planned windows")
    return {t:seen.get(t) for t in planned}


def make_ledger(sources,start,end,*,study="ENGINEERING_PILOT",rules=None,registry=None):
    if start%QUARTER or end%QUARTER or not 0<end-start<=180*86_400_000:
        raise ValueError("Invalid or excessive UTC interval")
    if study not in ("ENGINEERING_PILOT","PROSPECTIVE"):
        raise ValueError("Unknown study")
    rule_lock=rules if rules is not None else lock_rules()
    if study=="PROSPECTIVE":
        if not registry or registry.get("rules_sha256")!=rule_lock:
            raise ValueError("Prospective registration and matching rule lock required")
        registered=parse_utc(registry["registered_utc"])
        frozen_start=parse_utc(registry["start_utc"])
        if not registered<frozen_start<=start:
            raise ValueError("Prospective interval must begin after registered rules")
    slots={};metadata=[];used=set()
    for src in sources:
        if study=="PROSPECTIVE" and src["report"].get("rules_sha256")!=rule_lock:
            raise ValueError("Prospective source does not carry the registered rule lock")
        key=(src["run_id"],src["artifact_id"])
        if key in used:raise ValueError("Duplicate source")
        used.add(key)
        metadata.append({k:src[k] for k in ("run_id","artifact_id","archive_sha256","report_sha256")})
        for t,w in validate_source(src).items():
            if t not in range(start,end,QUARTER):continue
            if t in slots:raise ValueError("Overlapping source slots; no favorable duplicate selection")
            slots[t]=(src,w)
    windows=[];entries=[]
    for t in range(start,end,QUARTER):
        src,w=slots.get(t,(None,None))
        covered=bool(w and w["status"]=="OBSERVED" and w["audit"]["covered"])
        status="COVERED" if covered else (w["status"] if w and w["status"]!="OBSERVED" else "INCOMPLETE" if w else "UNOBSERVED")
        if src and w is None:status="UNRECORDED_PLANNED"
        run_id=src["run_id"] if src else None
        a_rows={}
        if w and w.get("observation"):
            a_rows={a["asset"]:a for a in w["observation"]["assets"]}
        windows.append({"slot_utc":iso_ms(t),"status":status,"source_run_id":run_id,
                        "covered":covered,"ready_assets":w["audit"]["ready_assets"] if w and w.get("audit") else 0})
        for asset in ASSETS:
            row=a_rows.get(asset,{})
            for model in MODELS:
                block=row.get("models",{}).get(model)
                event={"event_id":f"{t}:{asset}:{model}","slot_utc":iso_ms(t),"asset":asset,"model":model,
                       "source_run_id":run_id,"window_status":status,"decision_utc":row.get("decision_utc"),
                       "model_snapshot":block}
                if not covered:event["status"]="WINDOW_NOT_COVERED"
                elif not block:raise ValueError("Covered window has missing model")
                else:event["status"]=block["status"]
                event["admissions"]={p:bool(covered and block and block.get("status")=="SHADOW_ONLY" and block.get(p,{}).get("eligible") is True)
                                     for p in PROFILES}
                entries.append(event)
    counts=Counter(e["status"] for e in entries)
    return {"schema":SCHEMA,"research_only":True,"deployment_authorized":False,
            "study":study,"start_utc":iso_ms(start),"end_utc_exclusive":iso_ms(end),"rules_sha256":rule_lock,
            "prospective_registry":registry if study=="PROSPECTIVE" else None,
            "sources":metadata,"windows":windows,"events":entries,
            "summary":{"expected_windows":len(windows),"covered_windows":sum(w["covered"] for w in windows),
                       "expected_asset_windows":len(windows)*len(ASSETS),"ready_asset_windows":sum(w["ready_assets"] for w in windows),
                       "expected_model_records":len(entries),"status_counts":dict(counts),
                       "admissions":{p:sum(e["admissions"][p] for e in entries) for p in PROFILES}},
            "limitations":["Only actual retained shadow observations. Missing windows never backfilled.",
                           "A full observed window is required for paper admission. Uncovered windows and rejected candidates remain recorded.",
                           "Pilot is engineering only; prospective study begins after rules and start are frozen. No trades or alerts."]}
    

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source",nargs=4,action="append",metavar=("REPORT","RUN_ID","ARTIFACT_ID","ARCHIVE_SHA256"),required=True)
    p.add_argument("--start",required=True);p.add_argument("--end",required=True)
    p.add_argument("--study",choices=("ENGINEERING_PILOT","PROSPECTIVE"),default="ENGINEERING_PILOT")
    p.add_argument("--registry");p.add_argument("--output",required=True)
    a=p.parse_args();sources=[source_from_file(*x) for x in a.source]
    registry=json.loads(Path(a.registry).read_text()) if a.registry else None
    result=make_ledger(sources,parse_utc(a.start),parse_utc(a.end),study=a.study,registry=registry)
    atomic_json(a.output,result);print(json.dumps(result["summary"],indent=2))


if __name__=="__main__":main()
