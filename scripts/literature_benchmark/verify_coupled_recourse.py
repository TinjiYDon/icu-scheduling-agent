"""Independent reconstruction from actual beds, not solver objective values."""
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import mean
import numpy as np

from evaluation import evaluate_trace, score_at, state_rows, check_assignment
from recourse_archive import ARCHIVE, BASE, OUT, archived, sha
from recourse_oracle import check_intervals
from stability_model import GuardConfig
from pressure_exact import PressureGuardedPolicy


def read(name):
    with (OUT/(name+".jsonl")).open() as file:
        manifest=json.loads(next(file))
        for n,h in manifest.get("sources",{}).items():
            assert sha(Path(__file__).with_name(n+".py"))==h
        if name=="bounds":
            assert sha(Path(__file__).with_name("recourse_oracle.py"))==manifest["source"]
        rows=[json.loads(line) for line in file]
    out={r["id"]:r for r in rows}
    assert len(out)==len(rows)
    return out


def check(s,ref,name,run):
    z=s["zones"]
    patients=s["patients"]
    prev=s["initial"]
    admitted={p:0 for p in prev}
    prior=prev
    balance=Counter()
    count=Counter()
    people=Counter()
    extra_by_patient=Counter()
    regret=occupied=0
    trace=[]
    strict=name in ("hold","look","protect")
    assert len(run["trace"])==s["horizon"]
    for t,x in enumerate(run["trace"]):
        a=x["assignment"]
        record=ref["trace"][t]
        shadow=record["assignment"]
        assert t==x["t"] and a.keys()==shadow.keys()
        old={p:b for p,b in prev.items() if p in a}
        new=sorted(a.keys()-old.keys())
        rows=state_rows(s,t,old,admitted)
        f=check_assignment(rows,z,old,s["move_budget"],a)
        trace.append(dict(t=t,assignment=a,new=new,departures=sorted(prev.keys()-old.keys()),
                          f=f,runtime_seconds=0,fallback=None))
        assert new==record["new"]
        admitted.update({p:t for p in new})
        used=0
        for p,b in a.items():
            pref=patients[p]["zone"]
            high=score_at(patients[p],t)>=4
            protected=high or patients[p]["scores"][0]>=4
            d=int(z[b]!=pref)-int(z[shadow[p]]!=pref)
            diff=int(z[b]!=z[shadow[p]])
            if strict:
                assert not diff or (p in old and b==old[p])
                if name=="protect" and protected:
                    assert not d
                if p not in old:
                    assert not diff
                if t==s["horizon"]-1:
                    assert not diff
            else:
                assert not d
            assert d>=0
            used+=d
            if d:
                extra_by_patient[p]+=d
            da=int(p in old and old[p]!=b)
            ds=int(p in old and prior[p]!=shadow[p])
            if da:
                assert z[old[p]]!=pref and z[old[p]]!=z[b]
            people[p]+=ds-da
            if strict:
                assert people[p]>=diff
            count["different_mover"]+=int(da>ds)
            count["end_difference"]+=diff*(t==s["horizon"]-1)
            for g in ("high" if high else "low","protected" if protected else "ordinary"):
                balance[g,"n"]+=1
                balance[g,"extra"]+=d
                balance[g,"move"]+=da-ds
                balance[g,"moves"]+=da
                balance[g,"match"]+=int(z[b]==pref)
        for g in ("high","low","protected","ordinary"):
            assert 200*balance[g,"extra"]<=balance[g,"n"]
        count["move_over"]+=int(any(balance[g,"move"]>0 for g in ("high","low","protected","ordinary")))
        count["extra_periods"]+=used
        count["decisions_changed"]+=int(any(z[b]!=z[shadow[p]] for p,b in a.items()))
        count["options"]+=int(x["options"]>1)
        count["selected"]+=bool(x.get("selected"))
        count["forecast"]+=bool(x.get("evaluated"))
        count["proposed"]+=bool(x.get("proposed"))
        assert f[4]-record["f"][4]==used==x["delta_d"] and f[5]-record["f"][5]==x["delta_r"]
        assert not used or (4*(len(rows)-len(z))>=len(z) and used<=2)
        guard=PressureGuardedPolicy(GuardConfig(regret_bp=100),{},"pressure_queue")
        guard(rows,z,old,s["move_budget"])
        lower=guard.last_audit["minimum_mismatch"]
        assert lower==x["dstar"]
        occupied+=len(a)
        regret+=max(0,f[4]-lower)
        assert regret==x["regret"] and regret<=occupied//100
        count["queue_above_minimum"]+=int(len(rows)>len(z) and f[4]>lower)
        prev,prior=a,shadow
    count["personal_over"]=sum(n<0 for n in people.values())
    count["extra_people"]=len(extra_by_patient)
    count["longest_extra_h"]=2*max(extra_by_patient.values(),default=0)
    count["personal_better"]=sum(n>0 for n in people.values())
    mets=evaluate_trace(s,trace,s["move_budget"],4)
    vals=run["metrics"]
    assert mets["moves"]==vals["moves"] and mets["moves_per_100_patient_days"]==vals["rate"]
    assert mets["matching_rate"]==vals["match"]
    assert mets["weighted_wait_h_per_applicant"]==ref["metrics"]["weighted_wait_h_per_applicant"]
    weights=[2*(admitted.get(p,s["horizon"])-q["arrival"]) for p,q in patients.items()
             if not q["incumbent"] and q["scores"][0]<4]
    assert mean(weights)==vals["ordinary_mean_wait_h"]==ref["placement_metrics"]["ordinary_mean_wait_h"]
    for g,tag in (("high","current_high"),("low","current_lower"),("ordinary","unprotected"),("protected","protected")):
        if balance[g,"n"]:
            assert 1200*balance[g,"moves"]/balance[g,"n"]==vals[tag+"_move_rate"]
            assert balance[g,"match"]/balance[g,"n"]==vals[tag+"_matching_rate"]
    return count


def stats(rows):
    groups=defaultdict(list)
    for s,base,x,a in rows:
        groups[s].append(x["rate"]-base["rate"])
    diffs=np.array([mean(v) for v in groups.values()])
    boot=np.random.default_rng(20261222).choice(diffs,(50000,len(groups))).mean(axis=1)
    keys=("rate","match","current_high_matching_rate","current_high_move_rate","unprotected_matching_rate",
          "unprotected_move_rate","ordinary_mean_wait_h","high_new_first_match_rate")
    vals={k:mean(x[k] for _,_,x,_ in rows if x.get(k) is not None) for k in keys}
    count=Counter()
    for _,_,_,a in rows:
        count.update(a)
    count["longest_extra_h"]=max(a.get("longest_extra_h",0) for _,_,_,a in rows)
    baseline=mean(b["rate"] for _,b,_,_ in rows)
    return dict(n=len(rows),clusters=len(groups),moves=sum(x["moves"] for _,_,x,_ in rows),**vals,
                relative_reduction=1-vals["rate"]/baseline,delta_rate=mean(diffs),
                paired_ci95=np.quantile(boot,[.025,.975]).tolist(),improved=sum(x["moves"]<b["moves"] for _,b,x,_ in rows),
                worsened=sum(x["moves"]>b["moves"] for _,b,x,_ in rows),audit=dict(count))


def main():
    h,f,bounds=map(read,("final_hold","final_flow","bounds"))
    assert len(h)==208 and len(f)==len(bounds)==56
    result=defaultdict(lambda:defaultdict(list))
    total=0
    for stage in ("confirmation","capacity_sensitivity"):
        for sid,s,r in archived(stage):
            ref=r[BASE]
            baseline=h[sid]["baseline"]
            assert baseline["moves"]==ref["metrics"]["moves"]
            assert baseline["rate"]==ref["metrics"]["moves_per_100_patient_days"]
            methods={**h[sid]["runs"],**f.get(sid,{}).get("runs",{})}
            scores={BASE:(baseline,{})}
            for name,run in methods.items():
                scores[name]=(run["metrics"],check(s,ref,name,run))
                total+=1
            if s["level"]=="surge":
                bound=bounds[sid]
                assert bound["baseline"]==baseline["moves"]
                for k in ("repair","lock","free"):
                    oracle=bound[k]
                    if k!="repair":
                        assert oracle["status"]=="OPTIMAL" and oracle["optimum"]==oracle["lower"]
                        check_intervals(s,ref["trace"],oracle,k=="lock")
                    else:
                        assert oracle["optimum"]<=scores["protect"][0]["moves"]
                    scores[k]=(dict(moves=oracle["optimum"],rate=2400*oracle["optimum"]/ref["metrics"]["occupied_patient_h"]),{})
            for k,(x,a) in scores.items():
                result[s["layout"]+"_"+s["level"]][k].append((s["seed"],baseline,x,a))
    out={}
    for scope,methods in result.items():
        out[scope]={}
        for name,rows in methods.items():
            if name in ("repair","lock","free"):
                out[scope][name]=dict(moves=sum(x["moves"] for _,_,x,_ in rows),rate=mean(x["rate"] for _,_,x,_ in rows),
                   reduction=1-sum(x["rate"] for _,_,x,_ in rows)/sum(b["rate"] for _,b,_,_ in rows),
                   improved=sum(x["moves"]<b["moves"] for _,b,x,_ in rows))
            else:
                out[scope][name]=stats(rows)
    assert total==736
    report=dict(status="passed",trajectories=total,decisions=total*60,interval_certificates=2*len(bounds),
                inputs={n:sha(OUT/(n+".jsonl")) for n in ("final_hold","final_flow","bounds")},results=out)
    (OUT/"verified_results.json").write_text(json.dumps(report,indent=2))
    for scope in ("equal_surge","proportional_surge"):
        for name,x in out[scope].items():
            print(scope,name,x["moves"],round(x["rate"],6),x.get("paired_ci95",""),x.get("audit",{}))


if __name__=="__main__":
    main()

