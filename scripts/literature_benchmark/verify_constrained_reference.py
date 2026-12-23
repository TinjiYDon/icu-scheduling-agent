"""Prove any states that the unconstrained physical assignment cannot certify."""
from evaluation import state_rows
from research_model import _solve
from run_stability_benchmark import OUT, load, save


def main():
    path = OUT/"physical_assignment_validation.json"
    data = load(path)
    checked = []
    for stage, methods in data["stages"].items():
        pending = [(method,s) for method,v in methods.items() for s in v["over_budget_states"]]
        if not pending:
            continue
        result = load(OUT/f"{stage}.json")
        scenarios = {x["id"]:x["scenario"] for x in result["scenarios"]}
        runs = {(r["scenario"],r["method"]):r for r in result["runs"]}
        for method,info in pending:
            s = scenarios[info["scenario"]]
            s["zones"] = {int(b):g for b,g in s["zones"].items()}
            previous = dict(s["initial"])
            admitted = {p:0 for p in previous}
            run = runs[info["scenario"],method]
            for step in run["trace"]:
                t = step["t"]
                previous = {p:b for p,b in previous.items() if p not in step["departures"]}
                if t==info["t"]:
                    rows = state_rows(s,t,previous,admitted)
                    ref = _solve(rows,s["zones"],previous,s["move_budget"])
                    assert ref["status"]=="OPTIMAL" and ref["f"][1]==step["f"][1] and ref["f"][4]==step["guard"]["minimum_mismatch"]
                    assert (step["f"][5]<ref["f"][5] if step["guard"]["regret"] else step["f"][5]==ref["f"][5])
                    checked.append(dict(stage=stage,method=method,**info,reference=ref["f"],actual=step["f"]))
                    break
                for p in step["new"]:
                    admitted[p] = t
                previous = step["assignment"]
    data["constrained_reference_checks"] = checked
    save(path,data)
    print(f"Proved {len(checked)} additional constrained reference states")


if __name__=="__main__":
    main()
