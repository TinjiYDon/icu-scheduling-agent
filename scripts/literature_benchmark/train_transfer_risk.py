"""Fit on authenticated cohort 11 only, then diagnose on historical cohort 12.

Run once before freezing the scheduling study. No test-cohort dependency.
"""
from collections import Counter
from hashlib import sha256
import json
import mmap
from pathlib import Path
import re
from time import perf_counter

import numpy as np
import sklearn
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score, average_precision_score
from threadpoolctl import threadpool_limits

from clinical_los_policy import visible_los
from evaluation import state_rows, scenario_digest
from multistage_policy import visible_features
from multistage_forecast_v2 import load_training_forecast_v2
from transfer_risk_forecast import (OUT, MODEL_FILE, FEATURES, PROB_SCALE, RISK_HORIZON,
                                    COUNT_FIELDS, TransferRiskPredictor, risk_labels,
                                    evaluate_predictions, prediction_record)

TRAIN = OUT.parent / "icu_balanced_refinement/proactive"
DIAG = OUT.parent / "icu_placement_refinement/extension"
METHOD = "place300_dyn4"


def digest(path):
    h = sha256()
    with path.open("rb") as f:
        for block in iter(lambda:f.read(1<<20),b""):
            h.update(block)
    return h.hexdigest()


def save(path,data):
    content = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True,allow_nan=False)+"\n"
    if path.exists() and json.loads(path.read_text(encoding="utf8")) != data:
        raise ValueError(f"Refuse to overwrite a different frozen prediction artifact {path}")
    if not path.exists():
        path.write_text(content,encoding="utf8")


def authenticate(root):
    result = root/"confirmation.json"
    validation = root/"confirmation_validation.json"
    protocol = root/"protocol.json"
    profiles = root.parent/"sealed_test_profiles.json"
    v = json.loads(validation.read_bytes())
    spec = json.loads(protocol.read_bytes())
    checks = dict(result_sha256=digest(result),protocol_sha256=digest(protocol))
    if v["status"]!="passed" or v["scenarios"]!=192 or any(v[k]!=z for k,z in checks.items()):
        raise ValueError("Unverified historical study")
    if digest(profiles)!=spec["sealed_test_sha256"]:
        raise ValueError("Profile provenance changed")
    return (dict(**checks,validation_sha256=digest(validation),profile_sha256=spec["sealed_test_sha256"],
                 directory=str(root.relative_to(OUT.parent)),method=METHOD),
            spec["design"],json.loads(profiles.read_bytes())["profiles"])


def archive(root):
    """Index compact historical JSON via memory map, decode one pair at a time."""
    with (root/"confirmation.json").open("rb") as f, mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ) as mm:
        boundary = mm.find(b'],"runs":[')
        end = mm.rfind(b'],"summary":',boundary)
        if boundary<0 or end<0:
            raise ValueError("Unexpected archive layout")
        sr = list(re.compile(br'\{"id":"(equal-[-a-z0-9]+)","sha256":').finditer(mm,0,boundary))
        tr = list(re.compile(br'\{"scenario":"(equal-[-a-z0-9]+)","method":"([^"]+)"').finditer(mm,boundary,end))
        ranges = {m[1].decode():(m.start(),tr[i+1].start()-1 if i+1<len(tr) else end)
                  for i,m in enumerate(tr) if m[2].decode()==METHOD}
        if len(sr)!=192 or len(ranges)!=192 or set(ranges)!={m[1].decode() for m in sr}:
            raise ValueError("Missing, duplicate or unexpected scenarios")
        for i,m in enumerate(sr):
            obj = json.loads(mm[m.start():sr[i+1].start()-1 if i+1<len(sr) else boundary])
            a,b = ranges[obj["id"]]
            run = json.loads(mm[a:b])
            s = obj["scenario"]
            s["zones"] = {int(k):g for k,g in s["zones"].items()}
            if (scenario_digest(s)!=obj["sha256"] or len(run["trace"])!=60 or
                    run["metrics"]["fallback_count"] or run["scenario"]!=obj["id"] or run["method"]!=METHOD):
                raise ValueError("Invalid source trajectory")
            yield s, run["trace"]


def states(s,trace,design,predictor):
    prev = s["initial"]
    admitted = dict.fromkeys(prev,0)
    movements,observed,arrivals = Counter(),Counter(),[]
    for t,step in enumerate(trace):
        if step["t"]!=t:
            raise ValueError("Out of order source")
        prev = {p:b for p,b in prev.items() if p not in step["departures"]}
        rows = state_rows(s,t,prev,admitted)
        visible_features(rows,s["patients"],design,admitted,prev,t)
        visible_los(rows,s["patients"])
        arrivals.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        predictor.history_update(observed,rows,prev,t)
        chosen = step["assignment"]
        yield (rows,s["zones"],prev,chosen,admitted,t,arrivals,observed,s["los_knots"],movements)
        movements.update(p for p,b in prev.items() if chosen[p]!=b)
        admitted.update(dict.fromkeys(step["new"],t))
        prev = chosen


def train_data(design,profiles,predictor):
    # Repeated instances of the same patient always go to the same side of
    # the calibration split. They can still share simulation environments.
    partition = {p["profile_id"]:int(sha256(("transfer-fit-v1:"+p["profile_id"]).encode()).hexdigest(),16)%5==0
                 for p in profiles}
    matrices, targets, cal, newcomers = [], [], [], []
    n = 0
    for i,(s,trace) in enumerate(archive(TRAIN)):
        outcomes = risk_labels(trace)
        mask = {p:partition[r["profile_id"]] for p,r in s["patients"].items()}
        for args in states(s,trace,design,predictor):
            _,keys,features = predictor.features(*args,actual_only=True)
            t = args[5]
            if not keys:
                continue
            matrices.append(np.asarray(features,dtype=np.float32))
            targets.extend(int(p in outcomes[t]) for p,_ in keys)
            cal.extend(mask[p] for p,_ in keys)
            newcomers.extend(p not in args[2] for p,_ in keys)
            n += len(keys)
        if (i+1)%32==0:
            print(f"Training inputs: {i+1}/192, {n} mismatched patient-periods",flush=True)
    return np.vstack(matrices),np.asarray(targets),np.asarray(cal),np.asarray(newcomers),sum(partition.values())


def diagnostic(y,p,base):
    bins = []
    bounds = [0,.025,.05,.10,.20,.35,.50,.75,1.00001]
    for a,b in zip(bounds,bounds[1:]):
        m = (p>=a)&(p<b)
        if m.any():
            bins.append(dict(lower=a,upper=min(b,1),n=int(m.sum()),predicted=float(p[m].mean()),
                             observed=float(y[m].mean())))
    return dict(n=len(y),events=int(y.sum()),predicted=float(p.mean()),observed=float(y.mean()),
                brier=float(np.mean((y-p)**2)),baseline_brier=float(np.mean((y-base)**2)),
                auc=float(roc_auc_score(y,p)),average_precision=float(average_precision_score(y,p)),bins=bins)


def fit():
    audit,design,profiles = authenticate(TRAIN)
    forecast = load_training_forecast_v2()
    counts = Counter((r["zone"],int(r["scores"][0]>=4)) for r in profiles)
    model = dict(features=list(FEATURES),horizon=RISK_HORIZON,probability_scale=PROB_SCALE,
                 recent_counts=[[g,h,n] for (g,h),n in sorted(counts.items())],
                 source=audit, historical_forecast=forecast.training,sklearn=sklearn.__version__,
                 label="Any bed change after t and through min(t+6,59) under place300_dyn4, given mismatch at t. Departure before movement counts negative.",
                 split="Patient profile SHA256('transfer-fit-v1:'+profile_id) modulo five equals zero for calibration, all other patients for fit. Shared event environments.",
                 estimator="Standardized logistic regression, C=0.1, L2, no class weighting. Separate calibration-set logistic intercept and slope. Matched locked at zero.",
                 demand="Expected count using fixed 4920 historical plus 1328 eleventh-cohort frequencies. Median uses the posterior design total thinned by the corresponding pooled ward share and future time mass. Recent, finite depletion sensitivity, static and adaptive are diagnostic alternatives.",
                 source_sha256={p.name:digest(p) for p in (Path(__file__),Path(__file__).with_name("transfer_risk_forecast.py"))})
    predictor = TransferRiskPredictor(forecast,fitted=model)
    X,y,cal,new,ncal = train_data(design,profiles,predictor)
    with threadpool_limits(limits=1):
        A = X[~cal].astype(float)
        mu,sd = A.mean(0),A.std(0)
        sd[sd<1e-8] = 1.
        A -= mu
        A /= sd
        clf = LogisticRegression(C=.1,max_iter=400,tol=1e-8).fit(A,y[~cal])
        if clf.n_iter_[0]>=400:
            raise RuntimeError("Unconverged risk model")
        beta = clf.coef_[0]/sd
        intercept = clf.intercept_[0]-mu@beta
        z = np.einsum("ij,j->i",X[cal],beta)+intercept
        regr = LogisticRegression(C=10000,max_iter=200,tol=1e-8).fit(z[:,None],y[cal])
        slope,offset = float(regr.coef_[0,0]),float(regr.intercept_[0])
        if not slope>0 or regr.n_iter_[0]>=200:
            raise ValueError("Invalid calibration")
        model.update(coef=(beta*slope).tolist(),intercept=float(intercept*slope+offset),
                     baseline_risk=round(PROB_SCALE*float(y[~cal].mean())),
                     calibration_slope=slope,calibration_intercept=offset,
                     fit_profiles=len(profiles)-ncal,calibration_profiles=ncal,
                     fit_rows=int(sum(~cal)),fit_events=int(y[~cal].sum()),calibration_rows=int(sum(cal)),
                     calibration_events=int(y[cal].sum()))
        estimator = TransferRiskPredictor(forecast,fitted=model)
        p = np.asarray(estimator.score(X[cal]))/PROB_SCALE
        target = regr.predict_proba(z[:,None])[:,1]
        if np.max(np.abs(p-target))>0.50001/PROB_SCALE:
            raise ValueError("Exported logistic predictions differ")
        model["calibration_apparent"] = diagnostic(y[cal],p,model["baseline_risk"]/PROB_SCALE)
        model["calibration_new_mismatches"] = int(new[cal].sum())
    save(MODEL_FILE,model)
    print("11th-cohort model frozen",digest(MODEL_FILE),flush=True)
    return forecast


def diagnose(forecast):
    before = digest(MODEL_FILE)
    fitted = TransferRiskPredictor(forecast)
    audit,design,_ = authenticate(DIAG)
    data = {k:Counter() for k in ("all","surge")}
    observations = {k:[] for k in data}
    for i,(s,trace) in enumerate(archive(DIAG)):
        ys = risk_labels(trace)
        scene = []
        for args in states(s,trace,design,fitted):
            t = args[5]
            q = fitted.project(*args,actual_only=True)
            rec = prediction_record(q,s["zones"],args[3])
            trace[t]["guard"] = {"transfer":{"forecast_evaluation":rec}}
            if rec:
                scene.extend((int(p in ys[t]),v/PROB_SCALE,int(p in trace[t]["new"]))
                             for p,v in rec["assigned_risk"].items() if s["zones"][args[3][p]]!=s["patients"][p]["zone"])
        sums = evaluate_predictions(s,trace)
        for scope in ("all","surge") if s["level"]=="surge" else ("all",):
            data[scope].update(sums)
            observations[scope].extend(scene)
        if (i+1)%32==0:
            print(f"Historical diagnostic: {i+1}/192",flush=True)
    result = dict(model_sha256=before,source=audit,
                  role="Archived twelfth-cohort diagnostics only. No fitting or forecast selection on these outcomes.",
                  baseline="Constant fitted probability among training mismatches, zero for locked matched patients.")
    for scope,sums in data.items():
        y,p,new = np.asarray(observations[scope]).T
        m = new==1
        base = fitted.fit["baseline_risk"]/PROB_SCALE
        metrics = {k:dict(mae=sums[k+"_ae"]/sums["arrival_n"],
                          rmse=(sums[k+"_se"]/sums["arrival_n"])**.5) for k in COUNT_FIELDS}
        result[scope] = dict(counts=dict(sums),arrivals=metrics,mismatch=diagnostic(y,p,base),
                             new_mismatch=diagnostic(y[m],p[m],base))
        print(scope,{k:v["mae"] for k,v in metrics.items()})
        print(scope,{k:(v["auc"],v["brier"],v["baseline_brier"]) for k,v in result[scope].items()
                     if k in ("mismatch","new_mismatch")},flush=True)
    if digest(MODEL_FILE)!=before:
        raise ValueError("Frozen model changed")
    save(OUT/"prediction_diagnostic.json",result)


if __name__=="__main__":
    start = perf_counter()
    OUT.mkdir(parents=True,exist_ok=True)
    diagnose(fit())
    print("Elapsed",perf_counter()-start)
