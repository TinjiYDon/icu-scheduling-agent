"""Average-cost API of O'Reilly et al. (2025), adapted to the common ICU replay.
The original hospital and its numerical examples are in paper_adp_original.py.
"""
from functools import lru_cache
import json
from pathlib import Path
import numpy as np

if __package__:
    from .oreilly import oreilly_policy
else:
    from oreilly import oreilly_policy

OUT = Path(__file__).resolve().parents[3] / 'output/icu_paper_run/adp'
WARDS = ('CCU', 'ISO', 'MICU', 'NICU', 'SICU')
INDEX = {g:i for i,g in enumerate(WARDS)}


def write(name, x):
    OUT.mkdir(exist_ok=True, parents=True)
    (OUT / name).write_text(json.dumps(x,ensure_ascii=False,allow_nan=False,indent=2),encoding='utf8')


def evaluate_lstd(x, nxt, costs, gain):
    """Algorithm 2 lines 8-13. Least-norm solution on the observed subspace."""
    A = x.T @ (x - nxt) / len(costs)
    b = x.T @ (costs - gain) / len(costs)
    theta, _, rank, _ = np.linalg.lstsq(A, b, rcond=1e-10)
    assert np.isfinite(theta).all()
    return theta, int(rank), float(np.linalg.norm(A @ theta - b))


def features(rows,zones,prev):
    f = np.zeros(15)
    for r in rows:
        p = r['pid']
        i = INDEX[r['zone']]
        if p in prev:
            k = INDEX[zones[prev[p]]]
            f[2*k+int(k!=i)] += 1
        else:
            f[10+i] += 1
    return f


def choose(rows,zones,prev,M,theta,survival,move_cost):
    # Algorithm 3, eq. (36). All options admit the same patients. Thus both
    # backlog and future arrivals are identical and cancel in the argmin.
    types = {r['pid']:INDEX[r['zone']] for r in rows}
    beds = {b:INDEX[z] for b,z in zones.items()}
    options = []
    for cap in sorted({0, round(.4*M), M}):
        a = oreilly_policy(rows,zones,prev,cap)
        moves = sum(a[p]!=b for p,b in prev.items())
        miss = 0
        continuation = 0.
        for p,b in a.items():
            k,i = beds[b],types[p]
            miss += (k!=i)
            continuation += theta[2*k+int(k!=i)] * survival[i]
        c = .2*miss + 1.1*move_cost*moves
        options.append((float(c+continuation), cap, a, c, moves, miss))
    value,cap,a,c,moves,miss = min(options, key=lambda z:z[:2])
    return a, dict(status='ADP',fallback=False, cap=cap,moves=moves,nonprimary=miss,
                   stage_cost=float(c), reduced_value=value, candidates=len(options))


@lru_cache(maxsize=1)
def weights():
    return json.loads((OUT/'icu_model.json').read_bytes())


def decide(rows,zones,prev,M,paths,tick,move_cost=1,time_limit=2.0):
    # No look-ahead trajectories or outcome fields needed for the stationary rule.
    model = weights()
    return choose(rows,zones,prev,M,model['theta'],model['survival'],move_cost)


def train():
    from paper_data import loadpool,scene,sha
    from evaluation import simulate
    from time import perf_counter
    start = perf_counter()
    data = loadpool('dev')
    # Geometric release per two-hour step estimated only from development data.
    durations = [max(1,np.ceil(p['residual_hours']/2)) for p in data['pool']]
    survival = []
    for g in WARDS:
        sample = [d for d,p in zip(durations,data['pool']) if p['zone']==g]
        survival.append(float(1.-1./np.mean(sample or durations)))
    def batch(theta, first, count=4):
        X, costs, limits, timings = [], [], [], []
        def step(rows,zones,prev,M):
            X.append(features(rows,zones,prev))
            t = perf_counter()
            a,stats = choose(rows,zones,prev,M,theta.tolist(),survival,1)
            timings.append((perf_counter()-t)*1000)
            costs.append(stats['stage_cost'])
            limits.append(stats['cap'])
            return a
        for seed in range(first,first+count):
            for beds in [40,80]:
                for level in ['high','surge']:
                    r=simulate(scene(dict(seed=seed,beds=beds,level=level,layout='equal'),data),step,
                               beds//10,4)
                    assert not r['metrics']['violations'] and not r['metrics']['fallback_count']
        assert len(costs)==count*240
        info=dict(seed_start=first,seed_end=first+count-1,n=len(X),
                  mean_cost=float(np.mean(costs)),pct_positive_cap=float(np.mean(np.array(limits)>0)*100),
                  ms_median_p95_max=np.percentile(timings,[50,95,100]).tolist())
        return np.array(X), np.array(costs), info

    theta=np.full(15,1.e-4)
    curve=[]
    for n in range(21):
        seed=7280001+8*n
        _,_,ev=batch(theta,seed)
        record=dict(iteration=n,theta=theta.tolist(),evaluation=ev)
        curve.append(record)
        if n==20:
            break
        x,c,fit=batch(theta,seed+4)
        # Regenerative cycles of 60 periods. Remove a constant feature offset
        # when solving relative values; E_n still comes from an independent run.
        x -= x.mean(axis=0)
        theta,rank,residual=evaluate_lstd(x,np.roll(x,-1,axis=0),c,ev['mean_cost'])
        record.update(fit=fit,rank=rank,residual=residual)
        if n in (0,1,5,10,19):
            print(n,ev,rank,flush=True)
    model=dict(wards=WARDS,theta=theta.tolist(),survival=survival,iterations=20,
               training_pool_sha256=sha(OUT.parent/'dev.json'),training_profiles=len(durations),
               formula='min[0.2*miss + 1.1*moves + expected occupied features @ theta[:10]]',
               caps='sorted unique {0, round(0.4M), M}',steps=60,terminal='restart next scenario',
               basis='batch-centered ward primary/nonprimary and waiting counts',
               evaluations=21,fit_batches=20,batch_steps=960,seed_range=[7280001,7280164])
    write('icu_curve.json',dict(curve=curve,wall_s=perf_counter()-start))
    write('icu_model.json',model)
    print('trained',curve[-1],flush=True)


if __name__=='__main__':
    train()
