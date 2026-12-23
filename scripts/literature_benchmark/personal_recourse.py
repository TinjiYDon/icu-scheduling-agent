"""Sensitivity study of a hard per-patient incremental mismatch time limit.

The horizon used by the option valuation stays unchanged. When one outstanding
patient has exhausted their limit the executable action must clear all extra
mismatch at that decision. The forecast itself remains the uncapped heuristic.
"""
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path

import run_coupled_recourse as runner
from recourse_archive import BASE, OUT, archived, sha
from recoverable_recourse import Recoverable
from verify_coupled_recourse import check, stats


class PersonalLimit(Recoverable):
    def __init__(self,*args,max_steps,**kwargs):
        super().__init__(*args,**kwargs)
        if type(max_steps)!=int or max_steps<=0:
            raise ValueError("positive limit expected")
        self.max_steps=max_steps
        self.used=Counter()

    def decide(self,rows,zones,prev,M,shadow,admitted,tick,arrivals):
        pref={r["pid"]:r["zone"] for r in rows}
        due=any(self.used[p]>=self.max_steps and zones[b]!=pref[p] for p,b in prev.items())
        rule=self.rule
        if due:
            self.rule=replace(rule,cap=0)
        try:
            a=super().decide(rows,zones,prev,M,shadow,admitted,tick,arrivals)
        finally:
            self.rule=rule
        for p,b in a.items():
            if zones[shadow[p]]==pref[p] and zones[b]!=pref[p]:
                self.used[p]+=1
                if self.used[p]>self.max_steps:
                    raise AssertionError("individual budget exceeded")
        self.audit[-1]["clearance"]=due
        return a


def simulate_limit(s,ref,limit,model):
    from evaluation import simulate
    from clinical_los_policy import visible_los
    from multistage_policy import visible_features
    rule=runner.RECOVER["protect"]
    policy=PersonalLimit(rule,s["initial"],s["los_knots"],model,s["seed"],runner.DESIGN,
                         runner.pressure_for(s,runner.DESIGN),max_steps=limit)
    a={p:0 for p in s["initial"]}
    history=[]
    def decide(rows,zones,prev,M):
        t=len(history)
        visible_features(rows,s["patients"],runner.DESIGN,a,prev,t)
        visible_los(rows,s["patients"])
        history.append(sum(r["arrival"]==t and r["pid"] not in prev for r in rows))
        plan=policy.decide(rows,zones,prev,M,ref["trace"][t]["assignment"],a,t,history)
        a.update({p:t for p in plan if p not in prev})
        return plan
    r=simulate(s,decide,s["move_budget"],4)
    if r["metrics"]["fallback_count"]:
        raise AssertionError("fallback detected")
    run=dict(metrics=runner.summarize(s,r),trace=[dict(audit,assignment=step["assignment"])
             for audit,step in zip(policy.audit,r["trace"],strict=True)])
    audit=check(s,ref,"protect",run)
    if audit["longest_extra_h"]>limit*2:
        raise AssertionError("physical audit failed")
    return run,audit


def main():
    from multistage_forecast_v2 import load_training_forecast_v2
    model=load_training_forecast_v2()
    out={}
    live=json.loads((OUT/"live_validation.json").read_bytes())
    assert live["reference_steps"]==12480 and live["files"]["final_hold"]==sha(OUT/"final_hold.jsonl")
    with (OUT/"personal_limits.jsonl").open("x",encoding="utf-8") as file:
        for stage in ("confirmation","capacity_sensitivity"):
            data={i:[] for i in (1,2,3)}
            for sid,s,r in archived(stage):
                if s["level"]!="surge":
                    continue
                baseline=runner.summarize(s,r[BASE])
                row={}
                for limit in data:
                    run,audit=simulate_limit(s,r[BASE],limit,model)
                    data[limit].append((s["seed"],baseline,run["metrics"],audit))
                    row[limit]=run
                file.write(json.dumps(dict(id=sid,runs=row),separators=(",",":"))+"\n")
            out[stage]={str(2*limit)+"h":stats(rows) for limit,rows in data.items()}
            for limit,q in out[stage].items():
                print(stage,limit,q["moves"],q["rate"],q["audit"],flush=True)
    out["provenance"]={n:sha(Path(__file__).with_name(n+".py")) for n in
                        ("personal_recourse","verify_coupled_recourse","recoverable_recourse","run_coupled_recourse")}
    out["results_sha256"]=sha(OUT/"personal_limits.jsonl")
    (OUT/"personal_summary.json").write_text(json.dumps(out,indent=2))


if __name__=="__main__":
    main()

