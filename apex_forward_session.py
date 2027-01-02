"""Bounded prospective APEX observation, with registration before market data.

Two-step workflow: register an immutable rule lock, upload it as an Actions
artifact, then run at most eight preselected 15m windows. No accounts, alerts,
orders, cron, or writes to the active scanner. The registration and result
artifacts must be independently verified before forming a prospective ledger.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import time

from apex_freshness_guard import TEN_MINUTES
from apex_model_compare import QUARTER
from apex_shadow_scan import ASSETS,run_shadow,now_ms
from apex_shadow_session import GRACE_MS,parse_utc,iso_ms,wait_until,audit_observation,summarize,atomic_json
from apex_shadow_ledger import MODELS,PROFILES,lock_rules,source_from_file,make_ledger

MAX_ROUNDS=8
REGISTER_MARGIN_MS=120_000
REGISTRY_SCHEMA="nasimi-apex-forward-registration-v1"
PARAMETERS={"grace_seconds":GRACE_MS/1000,"max_signal_age_seconds":TEN_MINUTES/1000,
            "registration_margin_seconds":REGISTER_MARGIN_MS/1000,"quote_max_age_seconds":60,
            "paper_costs_bps_per_side":{"base":[5,5],"stress":[10,10]}}


def canonical_hash(data):
    raw=json.dumps(data,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def harness_hash():
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def valid_sha(v,n):
    return isinstance(v,str) and len(v)==n and all(c in "0123456789abcdef" for c in v)


def register(rounds,revision,run_id,*,clock=now_ms):
    if not 1<=rounds<=MAX_ROUNDS or not valid_sha(revision,40) or int(run_id)<=0:
        raise ValueError("Invalid bounded registration or source identity")
    registered=clock()
    first=((registered+REGISTER_MARGIN_MS+QUARTER-1)//QUARTER)*QUARTER
    slots=[first+i*QUARTER for i in range(rounds)]
    r={"schema":REGISTRY_SCHEMA,"research_only":True,"deployment_authorized":False,
       "registered_utc":iso_ms(registered),"start_utc":iso_ms(first),
       "end_utc_exclusive":iso_ms(first+rounds*QUARTER),"planned_slots_utc":[iso_ms(t) for t in slots],
       "rounds":rounds,"assets":list(ASSETS),"models":list(MODELS),"profiles":list(PROFILES),
       "rules_sha256":lock_rules(),"harness_sha256":harness_hash(),
       "revision":revision,"run_id":int(run_id),
       "parameters":PARAMETERS,
       "limitations":["Only a bounded prospective engineering sample, not a 30-day study or profitability proof.",
                      "Must retain independent registration artifact created before start. No future data is used to select slots or parameters."]}
    r["registry_sha256"]=canonical_hash(r)
    return r


def validate_registry(r,revision=None,run_id=None):
    if r.get("schema")!=REGISTRY_SCHEMA or r.get("research_only") is not True or r.get("deployment_authorized") is not False:
        raise ValueError("Invalid registry schema or scope")
    h=r.get("registry_sha256")
    if not valid_sha(h,64) or h!=canonical_hash({k:v for k,v in r.items() if k!="registry_sha256"}):
        raise ValueError("Registry content hash mismatch")
    if r.get("rules_sha256")!=lock_rules() or r.get("harness_sha256")!=harness_hash():
        raise ValueError("Frozen code does not match current rules")
    if r["assets"]!=list(ASSETS) or r["models"]!=list(MODELS) or r["profiles"]!=list(PROFILES) or r["parameters"]!=PARAMETERS:
        raise ValueError("Registered cohort or model mismatch")
    if not valid_sha(r["revision"],40) or int(r["run_id"])<=0:
        raise ValueError("Missing registered source identity")
    if (revision is not None and r["revision"]!=revision) or (run_id is not None and r["run_id"]!=int(run_id)):
        raise ValueError("Registration belongs to a different run or revision")
    registered=parse_utc(r["registered_utc"]);start=parse_utc(r["start_utc"]);end=parse_utc(r["end_utc_exclusive"])
    slots=[parse_utc(t) for t in r["planned_slots_utc"]]
    n=r["rounds"]
    if not isinstance(n,int) or not 1<=n<=MAX_ROUNDS or start%QUARTER or start-registered<REGISTER_MARGIN_MS:
        raise ValueError("Invalid registered start or window count")
    if end!=start+n*QUARTER or slots!=[start+i*QUARTER for i in range(n)]:
        raise ValueError("Registered slots are not consecutive or complete")
    return slots


def run_registered(reg,revision,run_id,output=None,*,clock=now_ms,sleeper=time.sleep,probe=run_shadow):
    slots=validate_registry(reg,revision,run_id)
    report={"research_only":True,"deployment_authorized":False,"notifications_sent":0,"orders_placed":0,
       "registry_sha256":reg["registry_sha256"],"rules_sha256":reg["rules_sha256"],
       "harness_sha256":reg["harness_sha256"],"revision":revision,"run_id":int(run_id),
       "started_utc":iso_ms(clock()),"completed":False,"grace_seconds":GRACE_MS/1000,
       "planned_slots_utc":reg["planned_slots_utc"],"windows":[],
       "limitations":["Pre-registered bounded observation; not performance approval.",
                      "All windows are predetermined; late, failed and missing windows are not backfilled.",
                      "No alerts or actual trades."]}
    def save():
        report["summary"]=summarize(report["windows"],len(slots))
        if output is not None:atomic_json(output,report)
    save()
    for slot in slots:
        target=slot+GRACE_MS
        reached=wait_until(target,clock,sleeper)
        w={"expected_slot_utc":iso_ms(slot),"planned_start_utc":iso_ms(target),
           "actual_start_utc":iso_ms(reached),"start_lag_ms":reached-target}
        if reached>slot+TEN_MINUTES:
            w.update(status="MISSED",reason="RUNNER_LATE")
        else:
            try:
                observation=probe();audit=audit_observation(observation,slot)
                w.update(status="OBSERVED",observation=observation,audit=audit)
            except Exception as exc:
                w.update(status="FAILED",error_type=type(exc).__name__,reason=str(exc)[:180])
                report["windows"].append(w);save()
                raise RuntimeError("Invalid observation; checkpoint retained") from exc
        report["windows"].append(w);save()
        print("Registered window",iso_ms(slot),"covered",w.get("audit",{}).get("covered",False),
              "ready",w.get("audit",{}).get("ready_assets",0),"/",len(ASSETS),flush=True)
        if w.get("audit",{}).get("critical_guard_violations"):
            raise RuntimeError("Critical guard violation; halted")
    report["completed"]=True;report["finished_utc"]=iso_ms(clock());save()
    return report


def build_forward_ledger(reg,src,registry_artifact_id,registry_archive_sha256,registry_created_utc):
    """Metadata is supplied only after verifying both actual GitHub artifacts."""
    validate_registry(reg)
    if not valid_sha(registry_archive_sha256,64) or int(registry_artifact_id)<=0:
        raise ValueError("Missing independent registry artifact metadata")
    # GitHub creation is second-granular, allow a one-second reporting roundoff.
    created=parse_utc(registry_created_utc)
    if not parse_utc(reg["registered_utc"])-1000<=created<parse_utc(reg["start_utc"]):
        raise ValueError("Registry artifact was not retained before first window")
    raw=src["report"]
    if (src["run_id"]!=reg["run_id"] or raw.get("run_id")!=reg["run_id"] or raw.get("revision")!=reg["revision"]
            or raw.get("registry_sha256")!=reg["registry_sha256"] or raw.get("harness_sha256")!=reg["harness_sha256"]
            or raw.get("rules_sha256")!=reg["rules_sha256"] or raw.get("planned_slots_utc")!=reg["planned_slots_utc"]):
        raise ValueError("Result artifact conflicts with registered run or rules")
    if int(registry_artifact_id)==src["artifact_id"]:
        raise ValueError("Registration and result must be distinct artifacts")
    ledger=make_ledger([src],parse_utc(reg["start_utc"]),parse_utc(reg["end_utc_exclusive"]),
                       study="PROSPECTIVE",registry=reg)
    ledger["verified_registration_artifact"]={"artifact_id":int(registry_artifact_id),
            "archive_sha256":registry_archive_sha256,"created_utc":registry_created_utc}
    return ledger


def main():
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest="action",required=True)
    a=sub.add_parser("register");a.add_argument("--rounds",type=int,default=MAX_ROUNDS);a.add_argument("--output",required=True)
    b=sub.add_parser("run");b.add_argument("--registry",required=True);b.add_argument("--output",required=True)
    c=sub.add_parser("ledger");c.add_argument("--registry",required=True);c.add_argument("--registry-artifact-id",type=int,required=True)
    c.add_argument("--registry-archive-sha256",required=True);c.add_argument("--registry-created-utc",required=True)
    c.add_argument("--source",nargs=4,required=True,metavar=("REPORT","RUN_ID","ARTIFACT_ID","ARCHIVE_SHA256"));c.add_argument("--output",required=True)
    args=p.parse_args()
    if args.action=="register":
        r=register(args.rounds,os.environ["GITHUB_SHA"],int(os.environ["GITHUB_RUN_ID"]));atomic_json(args.output,r)
        print("Registration:",r["registry_sha256"],"first planned window",r["start_utc"],flush=True)
    elif args.action=="run":
        reg=json.loads(Path(args.registry).read_text())
        report=run_registered(reg,os.environ["GITHUB_SHA"],int(os.environ["GITHUB_RUN_ID"]),args.output)
        print(json.dumps(report["summary"],ensure_ascii=False,allow_nan=False),flush=True)
        if not report["summary"]["fully_timely_windows"]:raise SystemExit("No timely windows; review retained report")
    else:
        reg=json.loads(Path(args.registry).read_text());src=source_from_file(*args.source)
        result=build_forward_ledger(reg,src,args.registry_artifact_id,args.registry_archive_sha256,args.registry_created_utc)
        atomic_json(args.output,result); print(json.dumps(result["summary"],indent=2))


if __name__=="__main__":main()
