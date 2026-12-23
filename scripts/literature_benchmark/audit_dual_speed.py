"""Audit the four wall-clock series independently of the benchmark harness."""
from collections import Counter
from hashlib import sha256
from pathlib import Path
from statistics import quantiles
import csv
import json

HERE = Path(__file__).resolve().parent
OUTPUT = HERE.parents[2]/"output"
BASE = OUTPUT/"icu_certified_speed"/"rolling"
OUT = OUTPUT/"icu_dual_speed"
ARMS = ("original","previous","single","parallel")
KEYS = ("tie","bounded","previous_tie","previous_bounded","dual_try","dual_prune","dual_exact",
        "both_pinned","terminal_value","terminal_fixed","terminal_projection","observation_reuse",
        "solve_reuse","action_solve","leaf_solve","unique_flow","retained","generic","forecast_paths")


def verify(value,msg):
    if not value:
        raise AssertionError(msg)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def summarize(rows):
    timings = {k:[r[k] for r in rows] for k in ARMS}
    sums = {k:sum(x) for k,x in timings.items()}
    p95 = {k:quantiles(x,n=100,method="inclusive")[94] for k,x in timings.items()}
    events = {k:sum(r.get(k,0) for r in rows) for k in KEYS}
    return dict(n=len(rows),times=sums,p95=p95,
                faster={k:sum(a>b for a,b in zip(timings["original"],timings[k])) for k in ARMS[1:]},
                speed={k:sums["original"]/sums[k] for k in ARMS[1:]},
                saving_pct={k:100*(1-sums[k]/sums["original"]) for k in ARMS[1:]},
                vs_previous={k:sums["previous"]/sums[k] for k in ARMS[2:]},
                moves=sum(r["moves"] for r in rows),miss=sum(r["miss"] for r in rows),
                max_patients=max(r["patients"] for r in rows),events=events)


def audit():
    folder = OUT/"rolling"
    meta = read(folder/"summary.json")
    header = read(BASE/"summary.json")
    verify(meta["seed"]=="0" and meta["args"]["workers"]==4,"Unexpected settings")
    verify(meta["args"]["ticks"]==60 and meta["args"]["repeats"]==2,"Incomplete design")
    for name,h in meta["files"].items():
        verify(digest(HERE/(name+".py"))==h,"Source changed: "+name)
        if name in header["files"]:
            verify(header["files"][name]==h,"Historical source differs")
    with (BASE/"paired.csv").open(encoding="utf-8",newline="") as stream:
        previous = {(r["sid"],int(r["tick"])):r for r in csv.DictReader(stream)}
    with (folder/"paired.csv").open(encoding="utf-8",newline="") as stream:
        paired = {(r["sid"],int(r["tick"])):r for r in csv.DictReader(stream)}
    verify(len(paired)==240,"Missing decisions")
    rows = []
    paths = [folder/"summary.json",folder/"paired.csv",OUT/"oracle.log",OUT/"paths.log"]
    cases = {}
    for size in (160,320):
        for j in range(2):
            sid = f"stress-{size}-{j}"
            verify(meta["inputs"][sid]["sha256"]==header["inputs"][sid]["sha256"],"Wrong case")
            path = folder/(sid+".jsonl")
            paths.append(path)
            series = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            verify([r["tick"] for r in series]==list(range(60)),"Tick order")
            for pos in range(4):
                verify(Counter(r["order"][pos] for r in series)==dict.fromkeys("0123",15),"Order imbalance")
            for r in series:
                key = sid,r["tick"]
                verify(r["sid"]==sid and r["same"]==1 and r["beds"]==size,"Pair mismatch")
                verify(all(r[k]>0 for k in ARMS),"Clock failed")
                for k,v in r.items():
                    verify(str(v)==paired[key][k],"CSV disagreement: "+k)
                for k,col in (("moves","moves"),("miss","mismatch"),("weight","priority"),
                              ("patients","patients"),("candidates","candidates"),
                              ("previous_tie","tie"),("previous_bounded","bounded")):
                    verify(r[k]==int(previous[key][col]),"Historical audit mismatch: "+k)
                verify(r.get("dual_exact",0)+r.get("dual_prune",0)<=r.get("dual_try",0),"Dual count")
            cases[sid] = summarize(series)
            rows.extend(series)
    total = summarize(rows)
    sizes = {str(n):summarize([r for r in rows if r["beds"]==n]) for n in (160,320)}
    for actual,saved in [(total,meta["aggregate"]),*((v,meta["cases"][s]) for s,v in cases.items()),
                         *((v,meta["sizes"][n]) for n,v in sizes.items())]:
        for field in ("times","speed","faster","p95"):
            for k,v in actual[field].items():
                verify(abs(v-saved[field][k])<1e-7,"Summary mismatch")
    for name in ("paths.log","oracle.log"):
        log = (OUT/name).read_text(encoding="utf-8")
        verify("OK" in log and "FAILED" not in log,"Test failed")
    return dict(passed=True,aggregate=total,cases=cases,sizes=sizes,
                checksums={str(p.relative_to(OUT)):digest(p) for p in paths})


def extra():
    result = {}
    used = {x["sha256"] for x in read(OUT/"rolling"/"summary.json")["inputs"].values()}
    for name,module in [("ablation","ablate_dual"),("confirmation","confirm_dual_speed")]:
        folder = OUT/name
        if not (folder/"summary.json").exists():
            raise AssertionError("Missing "+name)
        meta = read(folder/"summary.json")
        verify(digest(HERE/(module+".py"))==meta["source"],"Extra script changed")
        with (folder/"paired.csv").open(encoding="utf-8",newline="") as stream:
            rows = list(csv.DictReader(stream))
        verify(all(r["same"]=="1" for r in rows),"Decision difference")
        if name=="ablation":
            verify(meta["sha256"] not in used and meta["seed"]==24007731,"Wrong ablation case")
            used.add(meta["sha256"])
            verify([int(r["tick"]) for r in rows]==list(range(60)),"Missing ablation rows")
            counts = Counter(r["order"] for r in rows)
            verify(len(counts)==6 and set(counts.values())=={10},"Ablation order")
            for k,t in meta["times"].items():
                verify(abs(sum(float(r[k]) for r in rows)-t)<1e-7,"Ablation totals")
            for key in ("observation_reuse","forecast_paths","solve_reuse","action_solve","leaf_solve"):
                verify(len({s[key] for s in meta["events"].values()})==1,"Ablation coverage")
            verify(meta["zero_loss_check"]["metrics_equal"] and
                   meta["zero_loss_check"]["different_leaf_witness"],"Leaf guard test")
            result[name] = meta
        else:
            verify(len(rows)==120 and len(meta["cases"])==2,"Incomplete confirmation")
            for sid,case in meta["cases"].items():
                verify(case["sha256"] not in used,"Repeated input")
                used.add(case["sha256"])
                selected = [r for r in rows if r["sid"]==sid]
                verify([int(r["tick"]) for r in selected]==list(range(60)),"Confirmation timing")
                verify(Counter(r["order"] for r in selected)=={"AB":30,"BA":30},"Unbalanced pairs")
                for k in ("old","new"):
                    verify(abs(sum(float(r[k]) for r in selected)-case[k])<1e-6,"Confirmation totals")
            a,b = (sum(float(r[k]) for r in rows) for k in ("old","new"))
            verify(abs(a/b-meta["aggregate"]["speed"])<.000051,"Confirmation speed")
            result[name] = meta
        result[name]["files"] = {f:digest(folder/f) for f in ("summary.json","paired.csv")}
    return result


if __name__=="__main__":
    report = audit()
    report.update(extra())
    (OUT/"audit.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    for k,v in {**report["sizes"],"all":report["aggregate"]}.items():
        print(k,v["times"],v["speed"],v["vs_previous"])
    print(report["aggregate"]["events"])

