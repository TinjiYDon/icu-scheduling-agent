"""Isolated synthetic §3.4/§4.2 demonstration. No patient or test inputs."""
from fractions import Fraction
from itertools import product
from pathlib import Path
import json

from paper_hifo import decide


def weekly(arrivals, discharges, beta):
    if len(arrivals) != 7 or len(discharges) != 7 or not 0 < beta <= 1:
        raise ValueError("Expected seven daily forecasts and a discount in (0,1]")
    return sum(beta**d*(a-b) for d,(a,b) in enumerate(zip(arrivals,discharges),1))


def small_support():
    # Two application periods and two ICUs. Enforce volume, timing, unit mix
    # and one possible request per original inpatient, including discharge.
    for vector in product(range(3), repeat=4):
        total = sum(vector)
        if not 2 <= total <= 3:
            continue
        if not total <= 3*sum(vector[:2]) <= 2*total:
            continue
        if not total <= 3*sum(vector[::2]) <= 2*total:
            continue
        for d in product((1,2,3),repeat=2):
            if d[0]<=2 and 1<=sum(t<=2 for t in d)<=2:
                yield vector,d


def main():
    arrivals = [6,8,5,4,6,3,4]
    discharges = [5,7,4,3,5,2,2]
    beta = Fraction(1,2)
    target = weekly(arrivals,discharges,beta)
    assert target == 1
    beds = {0:"A",1:"A",2:"B",3:"B"}
    old = {0:0,1:2}
    rows = [dict(pid=i,zone=g,score=2,W=1200,arrival=0) for i,g in enumerate("ABABA")]
    paths = []
    support = list(small_support())
    assert len(support)==60 and len(set(support))==60
    for vector,d in support:
        people = {i:dict(zone=r["zone"],arrival=0,scores=[2],service_steps=d[i] if i<2 else 3)
                  for i,r in enumerate(rows)}
        for ix,n in enumerate(vector):
            for _ in range(n):
                people[len(people)] = dict(zone="AB"[ix%2],arrival=ix//2+1,scores=[2],service_steps=3)
        paths.append(dict(initial=old,root_tick=0,admitted={0:0,1:0},horizon=3,patients=people))
    out = dict(synthetic=True,days_in=arrivals,days_out=discharges,beta=float(beta),
               weekly_target=int(target),support=support,runs=[])
    for adaptive,reserve in product((False,True),(0,int(target))):
        a,stats = decide(rows,beds,old,1,paths,0,adaptive=adaptive,reserve=reserve,audit=True)
        assert stats["optimal"] and stats["objective"]==stats["bound"]
        # Evaluate every integer realization from physical beds and exported flows.
        replay = []
        for s,(vector,d) in enumerate(support):
            demand = {g:sum(r["zone"]==g and r["pid"] not in a for r in rows) for g in "AB"}
            used = dict.fromkeys("AB",0)
            cost = 0
            for h in (1,2):
                left = 0
                for i,g in enumerate("AB"):
                    demand[g] += vector[2*h-2+i]
                    used[g] += stats["flows"][f"{h}/{g}"][s]
                    staying = sum(beds[b]==g and (p>=2 or d[p]>h) for p,b in a.items())
                    assert staying+used[g]<=2
                    left += 2-staying-used[g]
                    cost += max(0,demand[g]-used[g])
                assert sum(used.values())<=sum(demand.values())
                cost += sum(demand.values())-sum(used.values())
            replay.append(cost+max(0,reserve-left))
        assert max(replay)==stats["future"]
        out["runs"].append(dict(action=a,realized_costs=replay,**stats))
    assert all(out["runs"][i+2]["objective"]<=out["runs"][i]["objective"] for i in (0,1))
    dest = Path(__file__).resolve().parents[3]/"output"/"icu_paper_run"/"hifo"/"week.json"
    dest.parent.mkdir(parents=True,exist_ok=True)
    dest.write_text(json.dumps(out,indent=2),encoding="utf8")
    print(len(support),[r["objective"] for r in out["runs"]])


if __name__=="__main__":
    main()
