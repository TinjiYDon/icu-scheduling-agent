"""Independent reconstruction, physical checks and paired-seed estimates for joint scheduling."""
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
from statistics import mean
import numpy as np
from freeze_joint_protocol import OUT,HERE,sha,load
from run_joint_confirmation import scenarios,read
from run_joint_windows import jobs,materialize,metrics,audit
import run_joint_online as online
from joint_certify import verify_episode,ARMS
from evaluation import score_at

def equal_values(a,b):
    assert set(a)==set(b)
    for key,v in a.items():
        assert v==b[key] or abs(v-b[key])<1e-9,(key,v,b[key])


def person(s,plans,ref,arm):
    def entry(sequence):
        started={}
        count=Counter()
        prev=s["initial"]
        for t,a in enumerate(sequence):
            for p,b in a.items():
                started.setdefault(p,t)
                count[p]+=p in prev and b!=prev[p]
            prev=a
        return started,count
    t0,c0=entry(ref)
    t1,c1=entry(plans)
    H=s["horizon"]
    c=Counter(exchanges=0,beyond_4h=0,unserved=0,held=0,recalled=0,expired=0)
    changes=[]
    for p,row in s["patients"].items():
        c["more_moves"]+=c1[p]>c0[p]
        c["less_moves"]+=c1[p]<c0[p]
        if row["incumbent"]:
            continue
        diff=(t1.get(p,H)-t0.get(p,H))*2
        c["requests"]+=1
        c["lost"]+=p in t0 and p not in t1
        c["gained"]+=p in t1 and p not in t0
        c["earlier"]+=int(diff<0)
        c["later"]+=int(diff>0)
        c["later_over_4h"]+=diff>4
        c["high_later"]+=int(diff>0 and row["scores"][0]>=4)
        c["high_lost"]+=int(p in t0 and p not in t1 and row["scores"][0]>=4)
        c["max_delay_h"]=max(c["max_delay_h"],diff)
        c["extra_wait_h"]+=max(0,diff)
        c["less_wait_h"]+=max(0,-diff)
    old=s["initial"]
    for a in plans:
        for p,b in a.items():
            if p in old and old[p]!=b:
                assert s["zones"][old[p]]!=s["zones"][b]
                assert s["zones"][old[p]]!=s["patients"][p]["zone"]
                c["return_moves" if s["zones"][b]==s["patients"][p]["zone"] else "between_other_wards"]+=1
        old=a
    assert c["return_moves"]+c["between_other_wards"]==arm["metrics"]["moves"]
    for e in arm.get("events",[]):
        c["opportunities"]+=e["options"]>0
        c["held"]+=bool(e.get("held"))
        c["recalled"]+=bool(e.get("recalled"))
        c["expired"]+=bool(e.get("expired"))
        if e.get("incoming") and e["incoming"]!=e["outgoing"]:
            h=e["outgoing"]
            delta=(t1.get(h,H)-e["t"])*2
            assert delta>0
            changes.append(delta)
            c["exchanges"]+=1
            c["beyond_4h"]+=delta>4
            c["unserved"]+=h not in t1
    if "audit" in arm:
        c["eligible_pairs"]=arm["pairs"]
        c["exchanges"]=len(arm["exchanges"])
        c["extra_mismatch_h"]=2*arm["extra"]
        c["first_gain"]=arm["audit"]["first_gain"]
        c["tie_difference"]=arm["priority"]["tie_difference"]
        c["lock_cuts"]=len(arm["locks"])
        c["new_timing"]=arm["audit"]["new_timing"]
        assert c["more_moves"]==0 and c["max_delay_h"]<=4
        actual=Counter()
        for a,b in zip(plans,ref,strict=True):
            for p,bed in a.items():
                target=s["patients"][p]["zone"]
                if s["zones"][bed]!=target and (p not in b or s["zones"][b[p]]==target):
                    actual[p]+=1
        assert max(actual.values(),default=0)<=2 and sum(actual.values())==arm["extra"]
    return dict(c),changes

def check(arg):
    sid,s,trace,src,ora=arg
    ref=[x["assignment"] for x in trace]
    assert len(ref)==60 and not verify_episode(s,trace,ref,False)[0]
    base=metrics(s,trace)
    for r in (src,ora):
        assert r["id"]==sid and r["seed"]==s["seed"] and r["layout"]==s["layout"]
        equal_values(r["base"],base)
    stats={"base":base}
    info={"base":person(s,ref,ref,{"metrics":base})}
    live=[]
    for n,arm in {**src["arms"],**ora["arms"]}.items():
        plans=arm["assignments"]
        if n in ARMS:
            assert arm["cost"]==arm["cost_bound"] and arm["status"]=="OPTIMAL"
            answer=audit(s,trace,arm,ARMS[n])
            assert answer["audit"]==arm["audit"]
            calculated=answer["metrics"]
        else:
            calculated=metrics(s,materialize(s,plans))
            if plans!=ref and (n=="chance" or (n in ("immediate","recall") and s["seed"]%100<=3)):
                other=online.execute(s,trace,n,live=True)
                assert other["assignments"]==plans, (sid,n)
                live.append(n)
        locks,counts=verify_episode(s,trace,plans,n in ARMS)
        assert not locks and ("priority" not in arm or counts==arm["priority"])
        equal_values(calculated,arm["metrics"])
        info[n]=person(s,plans,ref,arm)
        stats[n]=calculated
    for left,right in [("base","fixed"),("fixed","timing"),("timing","return"),
                       ("return","joint"),("return","first_only"),("joint","joint_first"),("first_only","joint_first")]:
        assert stats[right]["moves"]<=stats[left]["moves"]
    return dict(id=sid,layout=s["layout"],seed=s["seed"],stats=stats,info=info,live=live)


def summarize(rows,cfg):
    seeds=sorted(set(x["seed"] for x in rows))
    block=[[row for row in rows if row["seed"]==seed] for seed in seeds]
    assert len(set(map(len,block)))==1
    spec=cfg["bootstrap"]
    draw=np.random.default_rng(spec["seed"]).integers(0,len(block),size=(spec["repetitions"],len(block)))
    counts=np.zeros((len(draw),len(block)),dtype=float)
    for j in range(len(block)):
        counts[:,j]=(draw==j).sum(axis=1)/len(block)
    keys=[k for k,v in rows[0]["stats"]["base"].items() if v is not None]
    def table(n):
        return np.array([[mean(r["stats"][n][k] for r in group) for k in keys] for group in block])
    ref=table("base")
    methods={}
    for n in rows[0]["stats"]:
        array=table(n)
        d=array-ref
        q=np.quantile(counts@d,[.025,.05,.95,.975],axis=0)
        obj={k:dict(mean=float(array[:,j].mean()),delta=float(d[:,j].mean()),
                    ci95=[float(q[0,j]),float(q[3,j])],lower95=float(q[1,j]),upper95=float(q[2,j])) for j,k in enumerate(keys)}
        rate="moves_per_100_patient_days"
        gain=float(-obj[rate]["delta"]/ref[:,keys.index(rate)].mean())
        m=cfg["gates"]
        gates={"gain":gain>=m["move_rate_reduction_min"],"upper95":obj[rate]["upper95"]<m["move_rate_difference_upper95_strict"]}
        for rule,margin in m.items():
            if rule.endswith("_max_delta"):
                gates[rule]=obj[rule[:-10]]["delta"]<=margin
            elif rule.endswith("_min_delta"):
                gates[rule]=obj[rule[:-10]]["delta"]>=margin
        totals=Counter()
        durations=[]
        for r in rows:
            counts0,vals=r["info"][n]
            cap=max(totals["max_delay_h"],counts0.get("max_delay_h",0))
            totals.update(counts0)
            totals["max_delay_h"]=cap
            durations.extend(vals)
        methods[n]=dict(total=sum(r["stats"][n]["moves"] for r in rows),rate_reduction=gain,
                        scene_moves=dict(better=sum(r["stats"][n]["moves"]<r["stats"]["base"]["moves"] for r in rows),
                                         worse=sum(r["stats"][n]["moves"]>r["stats"]["base"]["moves"] for r in rows)),
                        changed_seeds=sum(any(r["info"][n][0]["exchanges"] or r["info"][n][0]["held"] for r in group) for group in block) if n!="base" else 0,
                        live_replays=sum(n in r["live"] for r in rows),persons=dict(totals),
                        direct_delays_h=sorted(durations),metrics=obj,
                        gates=gates if n==cfg["primary"] else None,passed=all(gates.values()) if n==cfg["primary"] else None)
    return dict(scenes=len(rows),seed_clusters=len(seeds),methods=methods)

def phase_inputs(phase,cfg):
    dev=phase=="development"
    a,b=("expanded.jsonl","certified.jsonl") if dev else ("confirmation.jsonl","oracle.jsonl")
    head,src=read(OUT/a)
    oracle_head,ora=read(OUT/b)
    assert src.keys()==ora.keys() and len(src)==56
    if dev:
        for n,d in {**head["sources"],**oracle_head}.items():
            assert cfg["source_sha256"][n+".py"]==d
        items=[(sid,s,ref,src[sid],ora[sid]) for sid,s,ref,_ in jobs(24)]
    else:
        _,cohort,inputs=scenarios()
        assert head==oracle_head and head["protocol"]==sha(OUT/"protocol.json") and head["cohort"]==cohort
        assert head["runner"]==sha(HERE/"run_joint_confirmation.py")
        items=[]
        for item in inputs:
            sid=item["id"]
            s=item["scenario"]
            assert head["inputs"][sid]==item["sha256"]==src[sid]["scenario_sha256"]
            assert set(src[sid]["arms"])=={cfg["primary"],*cfg["other_online"]}
            items.append((sid,s,materialize(s,src[sid]["reference"]),src[sid],ora[sid]))
    assert {x[0] for x in items}==set(src)
    assert all(list(r["arms"])==cfg["offline"] for r in ora.values())
    unique={q["profile_id"] for _,s,*_ in items for q in s["patients"].values()}
    return items,dict(sources={p:sha(OUT/p) for p in (a,b)},profiles_used=len(unique))


def main():
    import sys
    cfg=load(OUT/"protocol.json")
    for phase in sys.argv[1:] or ["development","independent"]:
        assert phase in ("development","independent")
        items,meta=phase_inputs(phase,cfg)
        with ProcessPoolExecutor(max_workers=8,initializer=online.init) as pool:
            results=[]
            for result in pool.map(check,items):
                results.append(result)
                if len(results)%8==0:
                    print(phase,len(results),flush=True)
        meta.update(validation="passed",verifier=sha(Path(__file__)),protocol=sha(OUT/"protocol.json"),
                    trajectories=sum(len(r["stats"]) for r in results))
        for layout in ("equal","proportional"):
            group=[r for r in results if r["layout"]==layout]
            meta[layout]=summarize(group,cfg)
            methods=meta[layout]["methods"]
            print(layout,{n:r["total"] for n,r in methods.items()},methods["chance"]["gates"],flush=True)
        (OUT/(phase+"_summary.json")).write_text(json.dumps(meta,ensure_ascii=False,indent=2,allow_nan=False),encoding="utf8")


if __name__=="__main__":
    main()

