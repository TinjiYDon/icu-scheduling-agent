"""Cold-state paired benchmark of the whole strict reference + waiting optimizer.

Two generated stress regimes. They do not represent additional MIMIC patients.
"""
import argparse
from collections import Counter
from random import Random
from benchmark_certified_speed import HERE, OUTPUT, paired, protocol, report, save, sha
from certified_policy import CertifiedWaiting
from run_stability_benchmark import CONFIGS, ZONE_NAMES
from waiting_model import WaitingPolicy


def problem(beds, regime, seed):
    rng = Random(seed)
    names = list(ZONE_NAMES)
    zones = {i:names[i%len(names)] for i in range(beds)}
    price = dict(zip(names,(75,100,125,150,200)))
    old_count = 9*beds//10
    rows = []
    prev = {}
    bed_order = rng.sample(list(zones),old_count)
    for i in range(old_count+beds//2):
        pid = f"S{i:06d}"
        score = rng.randrange(4)
        if i<old_count:
            prev[pid] = bed_order[i]
            target = zones[prev[pid]]
            if regime=="mixed" and rng.random()<.08:
                target = rng.choice([g for g in names if g!=target])
            age,charge = 0,0
        else:
            target = rng.choices(names,(4,3,2,2,1) if regime=="mixed" else (1,)*5)[0]
            if rng.random()<.04:
                score = rng.randint(4,8)
            age = rng.randrange(12)
            charge = rng.randint(-120,2350)
        rows.append(dict(pid=pid,rank=i,zone=target,score=score,initial_score=score,
                         W=1000+100*score,remaining_est_steps=rng.choice((4,8,12,24,36,48)),
                         wait_steps=age,waiting_cost=charge))
    return price,(rows,zones,prev,beds//10)


def trial(beds,regime,seed,reverse):
    pressure,inputs = problem(beds,regime,seed)
    policies = [cls(CONFIGS["budget_010"],pressure,"pressure_queue",
                    loss_limit=1,age_guard_steps=6,loss_budget_bp=2500)
                for cls in (WaitingPolicy,CertifiedWaiting)]
    plan,times = paired(policies,inputs,reverse)
    a,b = policies
    if a.last_audit!=b.last_audit:
        raise AssertionError("Different objective, safety check or cumulative budget")
    return dict(beds=beds,regime=regime,seed=seed,patients=len(inputs[0]),same=1,
                old_path=a.last_stats["path"],stages=a.last_stats.get("stages",0),
                route=b.last_stats.get("certificate","no_choice"),
                moved=b.last_audit["moves"],miss=b.last_audit["mismatch"],
                loss=b.last_audit["raw_loss_score"],cost=b.last_audit["waiting_cost"],**times)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    parser.add_argument("--beds",nargs="+",type=int,default=[100,400,800,1600])
    parser.add_argument("--repeats",type=int,default=10)
    parser.add_argument("--seed",type=int,default=712000)
    args = parser.parse_args()
    folder = OUTPUT/args.name
    folder.mkdir(parents=True,exist_ok=False)
    info = protocol(args)
    info["files"]["benchmark_certified_waiting"] = sha(HERE/"benchmark_certified_waiting.py")
    for j,regime in enumerate(("matched","mixed")):
        trial(100,regime,111+j,j)
    rows = []
    for j in range(args.repeats):
        for beds in (args.beds if j%2==0 else args.beds[::-1]):
            for i,regime in enumerate(("matched","mixed")):
                seed = args.seed+beds*100+j*2+i
                row = trial(beds,regime,seed,(j+i)%2)
                rows.append(row)
        save(rows,folder,info)
        print(j+1,report(rows),dict(Counter(r["route"] for r in rows)),flush=True)


if __name__=="__main__":
    main()

