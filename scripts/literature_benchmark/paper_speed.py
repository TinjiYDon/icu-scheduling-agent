"""Four-arm blocked speed experiment. One timer at a time in each block."""
from concurrent.futures import ProcessPoolExecutor,as_completed
from collections import Counter
import sys,time,os,json,hashlib,ctypes,statistics
import numpy as np
from paper_data import *
import benchmark_dual_speed as bench
from dual_policy import DualPolicy, ForecastPool
from benchmark_certified_speed import normalized, CFG
from certified_policy import CertifiedPolicy,bind
from proactive_refinement_policy import ProactivePolicy
from run_stability_benchmark import pressure_for
import run_joint_online as online
from evaluation import state_rows,check_assignment
from multistage_policy import visible_features
from clinical_los_policy import visible_los
import dual_waiting,ablate_dual
from paper_stats import boot
NAMES=['original','previous','single','parallel']
def token(x):
    return hashlib.sha256(json.dumps(x,sort_keys=True,default=js).encode()).hexdigest()
def episode(s,pool,rep,arms=None,check=False):
    z=s['zones'];M=s['move_budget']
    args=CFG,pressure_for(s,DESIGN),DESIGN,online.MODEL,online.WAIT,s['seed'],s['los_knots']
    if arms is None:arms=dict(original=ProactivePolicy,previous=CertifiedPolicy,single=DualPolicy,parallel=DualPolicy)
    pol={name:cls(*args,**({'pool':pool} if name=='parallel' else {})) for name,cls in arms.items()}
    ad=dict.fromkeys(s['initial'],0);plan=s['initial'];hist=[];records=[];names=list(arms)
    for t in range(60):
        prev={p:b for p,b in plan.items() if ad[p]+s['patients'][p]['service_steps']>t}
        hist.append(sum(x['arrival']==t and p not in prev and p not in ad for p,x in s['patients'].items()))
        timevals={};cpu={};ans={}
        for idx in bench.ORDERS[(t+rep)%4] if len(arms)==4 else [(t+rep+i)%len(arms) for i in range(len(arms))]:
            key=names[idx];p=pol[key];start=time.perf_counter();c=time.process_time()
            rows=state_rows(s,t,prev,ad);visible_features(rows,s['patients'],DESIGN,ad,prev,t);visible_los(rows,s['patients'])
            ans[key]=p.decide(rows,z,prev,M,ad,t,hist)
            timevals[key]=time.perf_counter()-start;cpu[key]=time.process_time()-c
        plan=ans[names[0]];ref=pol[names[0]];f=check_assignment(rows,z,prev,M,plan)
        for k,p in pol.items():
            if ans[k]!=plan or normalized(ref.last_audit)!=normalized(p.last_audit) or normalized(ref.last_stats)!=normalized(p.last_stats) or (p.move_counts,p.match_loss,p.occupancy)!=(ref.move_counts,ref.match_loss,ref.occupancy):
                raise AssertionError((s['seed'],t,k,'action, state or forecast divergence'))
        ad.update({p:t for p in plan.keys()-prev.keys()})
        records.append(dict(t=t,wall=timevals,parent_cpu=cpu,identity=token(plan),R=f[5],D=f[4]))
    return dict(times={k:sum(r['wall'][k] for r in records) for k in names},records=records,certificates={k:dict(getattr(p,'certificates',{})) for k,p in pol.items()})
def chosen_arms():
    no_price=bind(dual_waiting.prove,dual_vertex=lambda *a:(0,0,1))
    def leaf_only(*a,terminal,counts):return bind(dual_waiting.improve,prove=no_price)(*a,terminal=terminal,counts=counts)
    def neither(*a,terminal,counts):return leaf_only(*a,terminal=False,counts=counts)
    return dict(neither=ablate_dual.variant(neither),price=ablate_dual.variant(ablate_dual.no_leaf),leaf=ablate_dual.variant(leaf_only),full=DualPolicy)
def batch(ix,items,mode,cpus):
    if os.name=='nt':
        k=ctypes.windll.kernel32
        if not k.SetProcessAffinityMask(k.GetCurrentProcess(),ctypes.c_size_t(sum(1<<c for c in cpus))):
            raise OSError('CPU affinity not set')
    from paper_lock import verify
    verify()
    data=loadpool(items[0]['pool']);online.init()
    from contextlib import nullcontext
    import paper_run
    warm=scene(paper_run.dev()[1],loadpool('dev'));warm['horizon']=60
    start=time.perf_counter()
    with (ForecastPool(DESIGN,online.WAIT,4) if mode=='speed' else nullcontext()) as pool:
        list(bench.run('warm',warm,pool,0,6)) if pool else None
        warmup=time.perf_counter()-start
        for row in items:
            s=scene(row,data);key=sid(row)
            for rep in range(3):
                dest=OUT/mode/f'{key}_{rep}.json'
                if dest.exists():continue
                x=episode(s,pool,rep+ix,chosen_arms() if mode!='speed' else None)
                write(dest,dict(row=row,rep=rep,block=ix,cores=cpus,warmup=warmup,digest=scenario_digest(s),**x))
                print(key,rep,{k:round(v,3) for k,v in x['times'].items()},flush=True)
def summarize(mode,items):
    blocks={};raw=Counter();times=defaultdict(list);pairs=[];keys=None
    for r in items:
        a=[read(OUT/mode/f'{sid(r)}_{j}.json') for j in range(3)]
        assert all(x['row']==r and len(x['records'])==60 for x in a)
        assert len({x['digest'] for x in a})==1 and len({tuple(v['identity'] for v in x['records']) for x in a})==1
        keys=list(a[0]['times'])
        med=[statistics.median(x['times'][k] for x in a) for k in keys]
        blocks.setdefault(r['seed'],[]).append(med)
        pairs.append(dict(id=sid(r),**dict(zip(keys,med))))
        for x in a:
            raw.update(x['certificates'][keys[-1]])
            for v in x['records']:
                for k in keys:times[k].append(v['wall'][k])
    a=np.array([np.sum(y,axis=0) for y in blocks.values()]);t=a.sum(axis=0)
    rs=a[boot(len(a))].sum(axis=1)
    def comparison(i,j):return dict(ratio=t[i]/t[j],ci=np.quantile(rs[:,i]/rs[:,j],[.025,.975]).tolist())
    out=dict(n=len(items),ticks=len(items)*60,repeats=3,match=True,times=dict(zip(keys,t)),speed={k:comparison(0,i) for i,k in enumerate(keys)},
            tail={k:np.quantile(v,[.50,.95,.99]).tolist() for k,v in times.items()},events=dict(raw),pairs=pairs,versus_previous=comparison(1,2))
    write(OUT/(mode+'_summary.json'),out)
    print(mode,out['speed'],out['times'])
from collections import defaultdict
if __name__=='__main__':
    mode=sys.argv[1];n=int(sys.argv[2]);rows=[x for x in grid() if x['block']=='speed' and (mode=='speed' or x['seed']<=7304003)]
    if read(OUT/'cohorts.json')['C16']['complete']<1155:
        from ward_competition_data import PRIOR
        if not (OUT/'C14.json').exists():predict('C14',read(PRIOR/'independent/sealed_test_profiles.json')['profiles'])
        for r in rows:r['pool']='C14'
    if n:
        with ProcessPoolExecutor(n) as ex:
            jobs=[ex.submit(batch,j,rows[j::n],mode,range(j*(32//n),(j+1)*(32//n))) for j in range(n)]
            for fut in as_completed(jobs):fut.result()
    summarize(mode,rows)

