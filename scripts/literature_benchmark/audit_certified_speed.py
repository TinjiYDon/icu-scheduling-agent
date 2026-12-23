"""Independent consistency audit on the paired experiment artifacts."""
import csv
import hashlib
import json
from pathlib import Path
from collections import Counter, defaultdict
from statistics import median, quantiles

HERE = Path(__file__).resolve().parent
OUTPUT = HERE.parents[2]/"output"/"icu_certified_speed"


def require(value,message):
    if not value:
        raise AssertionError(message)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def summary(rows):
    a = [float(r["old"]) for r in rows]
    b = [float(r["new"]) for r in rows]
    require(min(a)>0 and min(b)>0,"Nonpositive timing")
    q = lambda x: quantiles(x,n=100,method="inclusive")[94]
    factor = sum(a)/sum(b)
    return dict(n=len(a),old=sum(a),new=sum(b),speed=factor,saving_pct=100*(1-1/factor),
                old_p95=q(a),new_p95=q(b),median_ratio=median(i/j for i,j in zip(a,b)),
                faster=sum(i>j for i,j in zip(a,b)))


def grouped(rows,key):
    groups = defaultdict(list)
    for r in rows:
        groups[r[key]].append(r)
    return {k:summary(v) for k,v in groups.items()}


def read(name):
    path = OUTPUT/name
    data = json.loads((path/"summary.json").read_text(encoding="utf-8"))
    with (path/"paired.csv").open(encoding="utf-8",newline="") as stream:
        rows = list(csv.DictReader(stream))
    require(data["seed"]=="0","Unexpected hash seed")
    for p,h in data["files"].items():
        require(sha(HERE/(p+".py"))==h,"Source changed: "+p)
    require(all(r["same"]=="1" for r in rows),"Mismatch in paired run")
    args = data["args"]
    expected = set(map(str,args["beds"]))
    require(set(r["beds"] for r in rows)==expected,"Missing scale")
    for beds in expected:
        result = summary([r for r in rows if r["beds"]==beds])
        for k,v in data["by_beds"][beds].items():
            require(abs(result[k]-v)<.000051,"Aggregate mismatch")
    result = dict(aggregate=summary(rows),by_beds=grouped(rows,"beds"),order=grouped(rows,"order"),
                  checksums={p:sha(path/p) for p in ("summary.json","paired.csv")})
    return rows,result,data


def rolling(name):
    rows,result,data = read(name)
    args = data["args"]
    require(args["steps"]==60,"Need full episodes")
    require(len(data["cases"])==len(args["beds"])*args["repeats"],"Partial rolling results")
    require(set(r["sid"] for r in rows)==data["cases"].keys()==data["inputs"].keys(),"Missing episodes")
    require(len(set(x["sha256"] for x in data["inputs"].values()))==len(data["cases"]),"Duplicate scenario")
    counts = ["prefix","unique_flow","network_bound","tie","bounded","generic","solve_reuse",
              "price_reuse","ward_cycle","original_final"]
    def events(records):
        return {k:sum(int(r.get(k,0)) for r in records) for k in counts}
    result["events"] = events(rows)
    result["by_scenario"] = grouped(rows,"sid")
    for sid,v in result["by_scenario"].items():
        scene = [r for r in rows if r["sid"]==sid]
        require([int(r["tick"]) for r in scene]==list(range(60)),"Wrong tick order")
        require(Counter(r["order"] for r in scene)=={"AB":30,"BA":30},"Unbalanced pairs")
        require(abs(v["speed"]-data["cases"][sid]["speed"])<.000051,"Episode mismatch")
        v.update(events=events(scene),moves=sum(int(r["moves"]) for r in scene),
                 mismatch=sum(int(r["mismatch"]) for r in scene),
                 max_patients=max(int(r["patients"]) for r in scene))
    return result


def waiting(name):
    rows,result,data = read(name)
    args = data["args"]
    expected = {(str(b),regime,str(args["seed"]+100*b+j*2+i))
                for b in args["beds"] for j in range(args["repeats"])
                for i,regime in enumerate(("matched","mixed"))}
    require({(r["beds"],r["regime"],r["seed"]) for r in rows}==expected
            and len(rows)==len(expected),"Incomplete pressure test")
    result["routes"] = dict(Counter(r["route"] for r in rows))
    result["stages"] = dict(Counter(r["stages"] for r in rows))
    result["by_regime"] = grouped(rows,"regime")
    result["by_route"] = grouped(rows,"route")
    for b,v in result["by_beds"].items():
        trials = [r for r in rows if r["beds"]==b]
        v["routes"] = dict(Counter(r["route"] for r in trials))
        v["subsets"] = grouped(trials,"regime")
    return result


def ablation():
    path = OUTPUT/"ablation"
    info = json.loads((path/"summary.json").read_text(encoding="utf-8"))
    require(sha(HERE/"ablate_certified_speed.py")==info["source"],"Ablation script changed")
    with (path/"paired.csv").open(encoding="utf-8",newline="") as stream:
        rows = list(csv.DictReader(stream))
    require(len(rows)==120 and all(r["same"]=="1" for r in rows),"Incomplete ablation")
    require(len(info["inputs"])==2 and {r["sid"] for r in rows}==info["inputs"].keys(),"Cases differ")
    baseline = json.loads((OUTPUT/"rolling"/"summary.json").read_text(encoding="utf-8"))
    require(not info["inputs"].keys() & baseline["inputs"].keys(),"Ablation overlaps rolling scenarios")
    for sid in info["inputs"]:
        selected = [r for r in rows if r["sid"]==sid]
        counts = Counter(r["order"] for r in selected)
        require(len(counts)==6 and set(counts.values())=={10},"Order imbalance")
        require([int(r["tick"]) for r in selected]==list(range(60)),"Missing ticks")
    for k,v in info["total"].items():
        require(abs(sum(float(r[k]) for r in rows)-v)<1e-7,"Ablation totals differ")
    a,b,c = [info["total"][k] for k in ("old","no_cache","new")]
    return dict(**info,without_reuse_speed=a/b,with_reuse_speed=a/c,
                without_reuse_saving=100*(1-b/a),extra_saving=100*(1-c/b),full_saving=100*(1-c/a),
                checksums={p:sha(path/p) for p in ("summary.json","paired.csv")})


if __name__=="__main__":
    data = dict(rolling=rolling("rolling"),waiting=waiting("waiting"),ablation=ablation())
    (OUTPUT/"audit.json").write_text(json.dumps(data,indent=2),encoding="utf-8")
    for name,d in data.items():
        if name=="ablation":
            print(name,d["without_reuse_saving"],d["extra_saving"],d["full_saving"])
            continue
        print(name,d["aggregate"])
        for b,v in d["by_beds"].items():
            print(b,round(v["speed"],3),v.get("routes",{}))

