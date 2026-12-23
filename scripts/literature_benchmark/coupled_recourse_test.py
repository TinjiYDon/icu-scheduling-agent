"""Small exhaustive comparisons independent of the combinatorial solvers."""
from collections import Counter
from itertools import product, permutations
from random import Random
import unittest

from recourse_oracle import intervals, repair_dp
from recoverable_recourse import options
from ward_recourse import project


class RecourseTests(unittest.TestCase):
    def test_flow_against_all_assignments(self):
        rng=Random(8373)
        zones="AABBCC"
        caps=Counter(zones)
        for _ in range(180):
            n=rng.randint(1,6)
            ids=list(range(n))
            pref={p:rng.choice(zones) for p in ids}
            target=dict(zip(ids,rng.sample(zones,n)))
            before=rng.sample(ids,rng.randint(0,n))
            # The two incoming censuses must agree on every patient's
            # match status. An incumbent on a preferred ward stays there.
            domain=[dict(zip(before,b)) for b in sorted(set(permutations(zones,len(before))))]
            domain=[a for a in domain if all(a[p]!=pref[p] or target[p]==pref[p] for p in before)]
            prior=rng.choice(domain)
            old=rng.choice([a for a in domain if all((a[p]==pref[p])==(prior[p]==pref[p]) for p in before)])
            def cost(a):
                moved=[p for p in before if a[p]!=old[p] and target[p]!=pref[p]]
                return (len(moved),sum(prior[p]==target[p] for p in moved),sum(a[p]!=target[p] for p in ids))
            def valid(a):
                return not Counter(a.values())-caps and all((a[p]==pref[p])==(target[p]==pref[p]) for p in ids)
            feasible=(dict(zip(ids,v)) for v in product("ABC",repeat=n))
            expected=min(cost(a) for a in feasible if valid(a))
            answer=project(old,prior,target,pref,caps)
            self.assertTrue(valid(answer))
            self.assertEqual(cost(answer),expected)

    def test_reverse_arcs(self):
        rng=Random(8374)
        zones=dict(enumerate("AABBCC"))
        for _ in range(240):
            n=rng.randint(1,6)
            ids=list(range(n))
            previous=dict(zip(ids,rng.sample(list(zones),rng.randint(0,n))))
            target={p:zones[b] for p,b in zip(ids,rng.sample(list(zones),n))}
            pref={p:rng.choice([g for g in "ABC" if p not in previous or zones[previous[p]]!=g]) for p in ids}
            room=rng.randint(0,2)
            M=rng.randint(0,4)
            allowed=set()
            for b in permutations(zones,n):
                a=dict(zip(ids,b))
                if any(zones[a[p]]!=target[p] and previous.get(p)!=a[p] for p in ids):
                    continue
                if any(a[p]!=old and zones[a[p]]==zones[old] for p,old in previous.items()):
                    continue
                if sum(a[p]!=old for p,old in previous.items())>M:
                    continue
                k=tuple(p for p in ids if zones[a[p]]!=target[p])
                e=tuple(p for p in k if target[p]==pref[p])
                if len(e)<=room and sum(p%2 for p in e)<=1:
                    allowed.add((k,e))
            got=set(options(previous,target,pref,zones,M,[({1,3,5},1)],room))
            self.assertEqual(got,allowed)

    def test_hindsight_vs_bed_enumeration(self):
        rng=Random(8390)
        z=dict(enumerate("ABC"))
        for _ in range(60):
            ids=list(range(3))
            pref={p:rng.choice("ABC") for p in ids}
            init={0:0}
            s=dict(zones=z,initial=init,patients={p:dict(zone=pref[p]) for p in ids},move_budget=3)
            prev=init
            tr=[]
            for t in range(3):
                active=ids[:2] if t==0 else ids
                fixed={p:b for p,b in prev.items() if z[b]==pref[p]}
                remain=[p for p in active if p not in fixed]
                a={**fixed,**dict(zip(remain,rng.sample(sorted(z.keys()-fixed.values()),len(remain))))}
                tr.append(dict(assignment=a,t=t,departures=[]))
                prev=a
            for mode in ("copy","lock","free"):
                def best(t,prior,shadow):
                    if t==len(tr):
                        return 0
                    ref=tr[t]["assignment"]
                    best_cost=1000
                    for b in permutations(z,len(ref)):
                        a=dict(zip(ref,b))
                        if mode=="copy":
                            if any(a[p]!=ref[p] and (t==2 or prior.get(p)!=a[p]) for p in ref):
                                continue
                        else:
                            if any((z[a[p]]==pref[p])!=(z[ref[p]]==pref[p]) for p in ref):
                                continue
                            if any(a[p]!=prior[p] and ref[p]==shadow[p] for p in prior):
                                continue
                            if mode=="lock" and any(a[p]!=ref[p] for p in ref.keys()-prior.keys()):
                                continue
                        best_cost=min(best_cost,sum(a[p]!=prior[p] for p in prior)+best(t+1,a,ref))
                    return best_cost
                oracle=repair_dp(s,tr) if mode=="copy" else intervals(s,tr,mode=="lock")
                self.assertEqual(oracle["optimum"],best(0,init,init))

    def test_lost_vacancy(self):
        # An unconstrained initial swap can force a transfer absent in shadow.
        choice=project({1:"A"},{1:"B"},{1:"B",2:"A"},{1:"C",2:"A"},Counter("AB"))
        self.assertEqual(choice,{1:"B",2:"A"})


if __name__=="__main__":
    unittest.main()

