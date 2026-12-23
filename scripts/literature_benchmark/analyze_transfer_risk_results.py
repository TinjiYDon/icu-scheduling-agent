"""Independent descriptive analysis of previously validated transfer-risk runs.

Read only the authenticated result, selection and validation artifacts. No
patient pool, fitted estimator, policy implementation or solver is imported.
Example: python -B analyze_transfer_risk_results.py confirmation capacity_sensitivity
For the expanded study add --directory output/icu_transfer_risk_refinement/extension.
"""
from argparse import ArgumentParser
from collections import Counter, defaultdict
from hashlib import file_digest
import json
from math import isclose
import mmap
from pathlib import Path
import re

import numpy as np


ROOT = Path(__file__).resolve().parents[3] / "output/icu_transfer_risk_refinement"
REFERENCE = "place300_dyn4"
STAGES = ("development", "confirmation", "capacity_sensitivity")
PREDICTIONS = tuple(k+"_count_"+c for k in
                    ("arrival","adaptive","static","improved","recent","finite","median")
                    for c in ("high","total"))
SCALE = 10000
HORIZON = 6
BINS = (0,250,500,1000,2000,3500,5000,7500,10001)
SCOPES = {"overall":{"low","medium","high","surge"}, "heavy":{"high","surge"}, "surge":{"surge"}}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as f:
        return file_digest(f,"sha256").hexdigest()


def read(name):
    return json.loads((ROOT/name).read_bytes())


def authorize(stage):
    # In particular, do not open or hash a confirmation result before all
    # required gates and the validation for that same result are present.
    require(stage in STAGES,"Unknown stage")
    for name in ("protocol.json","selection.json","development_validation.json",stage+"_validation.json"):
        require((ROOT/name).is_file(), f"Analysis blocked until {name} exists")
    dev,selection = read("development_validation.json"),read("selection.json")
    validation = read(stage+"_validation.json")
    protocol = digest(ROOT/"protocol.json")
    selected = digest(ROOT/"selection.json")
    require(dev["status"]=="passed" and dev["stage"]=="development"
            and dev["selection_recomputed"]==selection and dev["selection_sha256"]==selected
            and dev["protocol_sha256"]==protocol,"Development selection not authenticated")
    require(validation["status"]=="passed" and validation["stage"]==stage
            and validation["protocol_sha256"]==protocol,"Stage validation not authenticated")
    require(dev["result_sha256"]==digest(ROOT/"development.json"),"Development result changed")
    path = ROOT/(stage+".json")
    require(digest(path)==validation["result_sha256"],"Stage result changed after validation")
    return dict(stage=stage,chosen=selection["chosen"],reference=REFERENCE,
                development_qualified=selection["qualified"],scenarios=validation["scenarios"],
                protocol_sha256=protocol,selection_sha256=selected,result_sha256=validation["result_sha256"],
                validation_sha256=digest(ROOT/(stage+"_validation.json")),analysis_sha256=digest(Path(__file__)))


def records(meta):
    """Decode one scenario and two requested traces at a time from compact JSON."""
    path = ROOT/(meta["stage"]+".json")
    with path.open("rb") as f, mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ) as mm:
        left = mm.find(b',"scenarios":[')
        mid = mm.find(b'],"runs":[',left)
        right = mm.rfind(b'],"manifest":',mid)
        require(0<left<mid<right,"Unknown compact result format")
        header = json.loads(mm[:left]+b'}')
        manifest = json.loads(mm[right+len(b'],"manifest":'):-1])
        require(header["stage"]==meta["stage"] and manifest["protocol_sha256"]==meta["protocol_sha256"]
                and manifest["selection_sha256"]==(None if meta["stage"]=="development" else meta["selection_sha256"]),
                "Result manifest differs")
        wanted = {meta["chosen"],REFERENCE}
        require(len(wanted)==2 and wanted<=set(header["methods"]),"Missing reference or selected method")
        scenes = list(re.compile(br'\{"id":"([^"]+)","sha256":"([0-9a-f]+)","scenario":').finditer(mm,left,mid))
        # Archived controls retain their scenario field first. Fresh trajectories
        # have method first, with the scenario key appended at serialization.
        starts = list(re.compile(br'\{(?:"scenario":"[^"]+",)?"method":"([^"]+)","metrics":').finditer(mm,mid,right))
        methods = header["methods"]
        count = len(methods)
        require(len(scenes)==meta["scenarios"] and len(starts)==count*len(scenes),"Incomplete result index")
        seen = set()
        for i,m in enumerate(scenes):
            sid = m[1].decode()
            require(sid not in seen and manifest["scenarios"][sid]==m[2].decode(),"Scenario manifest mismatch")
            seen.add(sid)
            scene = json.loads(mm[m.start():scenes[i+1].start()-1 if i+1<len(scenes) else mid])["scenario"]
            scene["zones"] = {int(b):g for b,g in scene["zones"].items()}
            for j,method in enumerate(methods):
                k = i*count+j
                require(starts[k][1].decode()==method,"Unexpected run order")
                if method not in wanted:
                    continue
                obj = json.loads(mm[starts[k].start():starts[k+1].start()-1 if k+1<len(starts) else right])
                require(obj["scenario"]==sid and obj["method"]==method,"Trajectory identity mismatch")
                yield scene,obj


def risk_summary(hist,baseline):
    """Exact empirical AUROC with half ties and threshold-weighted AP."""
    negative,positive = hist
    cases = negative+positive
    n = int(cases.sum())
    events = int(positive.sum())
    if not n:
        return dict(n=0,events=0)
    x = np.arange(SCALE+1)/SCALE
    brier = float((negative*x*x+positive*(1-x)**2).sum()/n)
    prevalence = events/n
    baseline_brier = prevalence*(1-baseline)**2+(1-prevalence)*baseline**2
    if events and events<n:
        auc = float((positive*(np.cumsum(negative)-.5*negative)).sum()/(events*(n-events)))
        precision = np.cumsum(positive[::-1])/np.maximum(1,np.cumsum(cases[::-1]))
        ap = float((precision*positive[::-1]).sum()/events)
    else:
        auc = ap = None
    bins = []
    ece = 0.
    for lo,hi in zip(BINS,BINS[1:]):
        h = cases[lo:hi]
        count = int(h.sum())
        if count:
            forecast = float((h*x[lo:hi]).sum()/count)
            obs = float(positive[lo:hi].sum()/count)
            ece += count*abs(forecast-obs)/n
            bins.append(dict(lower=lo/SCALE,upper=min(1.,hi/SCALE),n=count,predicted=forecast,observed=obs))
    return dict(n=n,events=events,auroc=auc,average_precision=ap,brier=brier,baseline_brier=baseline_brier,
                predicted=float((cases*x).sum()/n),observed=prevalence,ece=ece,reliability=bins)


def deferral_outcomes(scene,trace,t,p,kind,first):
    last = min(t+HORIZON,len(trace)-1)
    pref = scene["patients"][p]["zone"]
    old = trace[t]["assignment"][p]
    moves = 0
    ever_preferred = False
    for u in range(t+1,last+1):
        b = trace[u]["assignment"].get(p)
        if b is None:
            require(p in trace[u]["departures"],"Deferred patient vanished without discharge")
            break
        moves += int(b!=old)
        ever_preferred |= scene["zones"][b]==pref
        old = b
    end = trace[last]["assignment"].get(p)
    preferred = end is not None and scene["zones"][end]==pref
    return Counter(decisions=1,first_for_patient=int(first),repeat=int(not first),
                   full_window=int(last-t==HORIZON),truncated=int(last-t<HORIZON),
                   moved=int(moves>0),movement_count=moves,ever_preferred=int(ever_preferred),
                   discharged=int(end is None),discharged_without_move=int(end is None and not moves),
                   still_mismatched=int(end is not None and not preferred),preferred=int(preferred),
                   held_without_move=int(end is not None and not moves),**{kind:1})


def new_hist():
    return np.zeros((2,SCALE+1),dtype=np.int64)


class Diagnostics:
    def __init__(self):
        self.risk = defaultdict(new_hist)
        self.arrivals = defaultdict(Counter)
        self.deferred = defaultdict(Counter)
        self.n = 0
        self.baseline = None

    def add(self,other):
        self.n += other.n
        if self.baseline is None:
            self.baseline = other.baseline
        require(self.baseline==other.baseline,"Inconsistent baseline risk")
        for name,h in other.risk.items():
            self.risk[name] += h
        for dst,src in ((self.arrivals,other.arrivals),(self.deferred,other.deferred)):
            for name,v in src.items():
                dst[name].update(v)

    def summary(self):
        arrivals = {}
        for group,h in self.arrivals.items():
            n = h["n"]
            arrivals[group] = dict(n=n,**{k:dict(mae=h[k+"_ae"]/n/1000,
                rmse=(h[k+"_se"]/n)**.5/1000,bias=h[k+"_error"]/n/1000) for k in PREDICTIONS})
        risk = {key:risk_summary(hist,self.baseline) for key,hist in self.risk.items()}
        for x in self.deferred.values():
            require(x["preferred"]+x["still_mismatched"]+x["discharged"]==x["decisions"],"Deferral endpoint mismatch")
        return dict(scenarios=self.n,risk=risk,arrivals=arrivals,
                    deferrals={key:dict(v) for key,v in self.deferred.items()} or {"all":{"decisions":0}})


def evaluate(scene,run):
    trace = run["trace"]
    patients,zones = scene["patients"],scene["zones"]
    require(len(trace)==scene["horizon"]==60,"Wrong horizon")
    dates = defaultdict(list)
    for person in patients.values():
        if not person["incumbent"]:
            dates[person["zone"]].append((person["arrival"],int(person["scores"][0]>=4)))
    result = Diagnostics()
    result.n = 1
    seen = set()
    for t,step in enumerate(trace):
        h = step["guard"]["transfer"]
        rec = h["forecast_evaluation"]
        require(step["t"]==t and (rec is None)==(t==len(trace)-1),"Wrong observation window")
        if rec is None:
            continue
        if result.baseline is None:
            result.baseline = rec["baseline_risk"]/SCALE
        require(result.baseline==rec["baseline_risk"]/SCALE,"Changing baseline risk")
        current = step["assignment"]
        earlier = trace[t-1]["assignment"] if t else scene["initial"]
        new = current.keys()-earlier.keys()
        require(new==set(step["new"]) and current.keys()==rec["assigned_risk"].keys(),"Inconsistent assignment")
        end = min(len(trace)-1,t+HORIZON)
        for p,b in current.items():
            risk = rec["assigned_risk"][p]
            require(type(risk) is int and 0<=risk<=SCALE,"Invalid risk")
            # Directly inspect future beds. Once discharged, absence does not
            # count as a movement, and this simulator never readmits a patient.
            moved = int(any(trace[u]["assignment"].get(p,b)!=b for u in range(t+1,end+1)))
            if zones[b]==patients[p]["zone"]:
                require(not moved and risk==0,"Matched lock contradicted")
                continue
            profile = patients[p]
            scores = profile["scores"]
            high = scores[min(len(scores)-1,t-profile["arrival"])]>=4
            severity = "high" if high else "lower"
            for key in (("mismatch","new_mismatch") if p in new else ("mismatch",)):
                result.risk[key][moved,risk] += 1
                result.risk[key+"_"+severity][moved,risk] += 1
                if end-t==HORIZON:
                    result.risk[key+"_full_window"][moved,risk] += 1

        require(rec["horizons"]==[horizon for horizon in (1,3,6) if t+horizon<len(trace)],"Wrong arrival horizons")
        for j,lag in enumerate(rec["horizons"]):
            for g in set(zones.values()):
                actual = [severity for when,severity in dates[g] if t<when<=t+lag]
                high = 1000*sum(actual)
                count = 1000*len(actual)
                buckets = (result.arrivals["all"],result.arrivals[f"h{lag}"],result.arrivals["ward_"+g])
                for bucket in buckets:
                    bucket["n"] += 1
                for k in PREDICTIONS:
                    error = rec[k][g][j]-(high if k.endswith("_high") else count)
                    for bucket in buckets:
                        bucket[k+"_ae"] += abs(error)
                        bucket[k+"_se"] += error*error
                        bucket[k+"_error"] += error

        if "anchor" in h:
            held = {p for p in earlier.keys()&current.keys() if current[p]==earlier[p] and h["anchor"][p]!=current[p]}
            alt = h["alternate"] or {}
            require(held==set(alt.get("deferred",[])),"Deferred identities disagree")
            for p in held:
                kind = ("unpaired_return" if p in alt["unpaired"] else "paired_return"
                        if zones[h["anchor"][p]]==patients[p]["zone"] else "wrong_to_wrong")
                outcome = deferral_outcomes(scene,trace,t,p,kind,p not in seen)
                result.deferred["all"].update(outcome)
                result.deferred[kind].update(outcome)
                if p not in seen:
                    result.deferred["first_per_patient"].update(outcome)
                if end-t==HORIZON:
                    result.deferred["full_window"].update(outcome)
                seen.add(p)

    # Cross-check source aggregates after reconstructing the endpoints.
    saved = run["prediction_totals"]
    require(result.arrivals["all"]["n"]==saved["arrival_n"],"Arrival count differs")
    for k in PREDICTIONS:
        for suffix,factor in (("_ae",1000),("_se",1000000)):
            require(isclose(result.arrivals["all"][k+suffix]/factor,saved[k+suffix],abs_tol=1e-7,rel_tol=1e-10),
                    "Arrival loss differs")
    for k in ("mismatch","new_mismatch"):
        summary = risk_summary(result.risk[k],result.baseline)
        require(summary["n"]==saved.get(k+"_n",0) and summary["events"]==saved.get(k+"_events",0),"Risk count differs")
        for metric,field in (("brier","se"),("baseline_brier","baseline_se"),("predicted","predicted")):
            require(isclose(summary.get(metric,0)*summary["n"],saved.get(k+"_"+field,0),abs_tol=1e-7),"Risk loss differs")
    require(len(seen)<=result.deferred.get("all",{}).get("decisions",0)
            ==run.get("mechanism",{}).get("deferred",0),"Deferrals disagree")
    return result


def analyze(stage):
    meta = authorize(stage)
    data = {label:{method:Diagnostics() for method in (REFERENCE,meta["chosen"])} for label in SCOPES}
    for s,r in records(meta):
        value = evaluate(s,r)
        for scope,levels in SCOPES.items():
            if s["level"] in levels:
                data[scope][r["method"]].add(value)
    scopes = {label:{method:v.summary() for method,v in group.items()} for label,group in data.items()}
    for v in scopes["overall"].values():
        require(v["scenarios"]==meta["scenarios"],"Missing analysis trajectories")
    notes = dict(target="Any actual bed change in t+1 through min(t+6,59), including movements before discharge. No terminal predictions.",
                 weights="Pooled patient-decision observations, with repeat patients and overlapping windows. Arrival errors pool ward, horizon and decision cells. No causal interpretation or independence assumption.",
                 severity="Current score at prediction, high >=4. New mismatch includes only first admission decisions outside preferred ward. Full-window subsets exclude t>53.",
                 bins="Probability bins include their lower bound and exclude upper except final 1. AUROC uses half ties. AP sums precision over empirical recall increments. Both undefined for single-class strata.",
                 arrivals="Actual cumulative new requests by preferred ward, high uses initial score >=4. Arrival is the policy-active forecast. Pooled mean is improved, median is a separate absolute-loss diagnostic. Bias is predicted minus observed.",
                 deferrals="Each held patient-decision, also first per patient in each scene and full windows. Discharged, still_mismatched and preferred partition endpoints. Moved and ever_preferred may overlap discharge. Deferrals are descriptive, not prevented movements.")
    return dict(**meta,notes=notes,scopes=scopes)


if __name__=="__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--directory",type=Path,default=ROOT,
                        help="Study directory, absolute or relative to the workspace or working directory")
    parser.add_argument("stages",nargs="+",choices=STAGES)
    args = parser.parse_args()
    directory = args.directory
    if not directory.is_absolute() and directory.parts[:1]==("output",):
        directory = ROOT.parents[1]/directory
    ROOT = directory.resolve()
    for stage in args.stages:
        result = analyze(stage)
        folder = ROOT/"analysis"
        folder.mkdir(exist_ok=True)
        target = folder/(stage+"_analysis.json")
        content = json.dumps(result,ensure_ascii=False,sort_keys=True,indent=2,allow_nan=False)+"\n"
        if target.exists():
            require(target.read_text(encoding="utf8")==content,"Refuse to replace different analysis")
        else:
            with target.open("x",encoding="utf8") as f:
                f.write(content)
        print(target,flush=True)
