"""Aggregate population and out-of-sample load and ward calibration checks."""
from paper_run import *
from paper_data import *
from multistage_forecast_v2 import arrival_mean
import paper_lock
def stats(d):
    p=d['pool'];hh=[i['residual_hours'] for i in p]
    return dict(n=len(p),wards=Counter(i['zone'] for i in p),high=sum(i['scores'][0]>=4 for i in p),score=float(np.mean([i['scores'][0] for i in p])),residual_quantiles_h=np.quantile(hh,[.1,.5,.9]).tolist(),mean_h=float(np.mean(hh)))
def run():
    paper_lock.verify();init()
    pools={k:loadpool(k) for k in ('C16','C17','dev')};mix={k:stats(d) for k,d in pools.items()}
    counts=Counter(ref.MODEL._zones)
    rows=[]
    for r in grid():
        s=scene(r,pools[r['pool']])
        z=sorted(set(s['zones'].values()))
        arrivals=Counter((v['arrival'],v['zone']) for v in s['patients'].values() if not v['incumbent'])
        az=[sum(n for (h,g),n in arrivals.items() if h==t) for t in range(60)]
        assert sum(az)==s['application_count']
        m=dict(**r,id=sid(r),offered=s['offered_load'],new=s['application_count'],unique=len(s['patients']),digest=scenario_digest(s))
        for H in (1,3,6):
            errors=[]
            for t in range(60-H):
                expected=arrival_mean(az[:t+1],len(s['zones']),H,ref.MODEL)
                e=[expected*counts[g]/sum(counts.values())-sum(arrivals[t+h,g] for h in range(1,H+1)) for g in z]
                errors.append(e)
            a=np.asarray(errors);m[str(H)]=dict(ward_mae=float(np.abs(a).mean()),total_mae=float(np.abs(a.sum(axis=1)).mean()),ward_bias=dict(zip(z,a.mean(axis=0).tolist())))
        rows.append(m)
    assert len(rows)==len({x['id'] for x in rows})==624
    write(OUT/'population.json',dict(mix=mix,rows=rows))
    print(mix)
if __name__=='__main__':run()
