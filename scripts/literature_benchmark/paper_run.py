"""Fair rolling replay. No outcome variables cross the decision boundary."""
from collections import Counter
from concurrent.futures import ProcessPoolExecutor,as_completed
import hashlib,json,time,sys,gzip,traceback
from dataclasses import replace
import numpy as np
from paper_data import OUT,grid,sid,scene,loadpool,DESIGN,read,write,sha,js
from evaluation import simulate,evaluate_trace,check_assignment,scenario_digest,score_at,greedy_policy,state_rows
from stability_model import priority_cutoff
from analyze_equity_groups import group_metrics
from run_waiting_optimization import add_metrics
from multistage_policy import visible_features
from clinical_los_policy import clinical_paths,visible_los
from run_stability_benchmark import pressure_for
from multistage_literature import solve_anticipatory
import run_proactive_refinement as ref
from dual_policy import DualPolicy
from proactive_refinement_policy import ProactiveConfig
import run_joint_online as online
import paper_vanc
import run_multistage as old

MAIN='place300_dyn4';RISK='risk_face_all'
BASE=['exact_default','clinical_locked_48',RISK,'exact_penalty',MAIN]
EXTERNAL=['score_greedy','oreilly','vanc','hifo','adp']
POOLS={}
def init():
    ref.init_worker();online.MODEL=ref.MODEL
def policy_for(name,s):
    cfg=ProactiveConfig(300,'placement',0 if name=='pressure0' else 4)
    if name in ['eps0','eps100']:cfg=replace(cfg,epsilon=int(name[3:]))
    args=cfg,pressure_for(s,DESIGN),DESIGN,ref.MODEL,online.WAIT,s['seed'],s['los_knots']
    if name in (MAIN,'pressure0','eps0','eps100','no_future','no_check','more_paths','short','long','score_los','donor_paths','cost_score','only_paths','static24','release08','release12'):
        po=DualPolicy(*args)
        override={'no_future':dict(horizon=0,variants=0),'no_check':dict(validation_samples=0),'more_paths':dict(samples=8,validation_samples=12),
                 'short':dict(horizon=1),'long':dict(horizon=6),'donor_paths':dict(forecast_mode='v2'),'cost_score':dict(anchor='score'),'only_paths':dict(forecast_mode='score')}
        po.config=replace(po.config,**override.get(name,{}))
        return po
    if name.startswith('abl_'):
        from paper_ablate import make
        return make(name,*args)
def options(name):
    k,_,rest=name.partition(':')
    fee,limit=(rest.split(',') if rest else ('0','2'))
    fee=float(fee)
    if not fee and k in ['vanc','hifo','hifo10']:
        fee=read(OUT/'selection.json')['hifo' if k=='hifo10' else k]
    return k,fee,float(limit)

def trajectory(name,s):
    if name in BASE[:-1] or name in ['near300','locked_prior']:
        return ref.run_trajectory(name,s,DESIGN)
    if name in ['vanc_point12','hifo1']:
        if old.MODEL is None:old.init_worker()
        import run_multistage_literature_point as point
        return point.point_trajectory(name,s,DESIGN) if name=='vanc_point12' else old.run_trajectory(name,s,DESIGN)
    k,fee,limit=options(name)
    po=policy_for(k,s)
    ad={p:0 for p in s['initial']};arr=[];logs=[]
    def decide(rows,zones,prev,M):
        t=len(arr);visible_features(rows,s['patients'],DESIGN,ad,prev,t);visible_los(rows,s['patients'])
        arr.append(sum(r['arrival']==t and r['pid'] not in prev for r in rows))
        seed=(s['seed']*1000003+t*9176+479)%2**32
        H=min(3,59-t)
        info={}
        if k in ['score_greedy','fcfs']:a=greedy_policy(rows,zones,prev,M,by_score=k!='fcfs')
        elif k=='oreilly':
            from oreilly import oreilly_policy
            a=oreilly_policy(rows,zones,prev,M)
        elif k in ('vanc','vanc_tail'):
            w=paper_vanc.point(rows,zones,prev,ad,t,arr,ref.MODEL,s['los_knots'])
            if k=='vanc':
                for p,person in w['patients'].items():
                    start=ad[p] if p in prev else max(t,person['arrival'])
                    person['service_steps']=min(person['service_steps'],w['horizon']-start)
                # Truncate the charge even when the forecast start is delayed.
                from paper_vanc_window import solve_window
                a,info=solve_window(rows,zones,prev,M,[w],tick=t,admitted=ad,mode='vanc',move_cost=int(fee),time_limit=limit)
            else:
                a,info=solve_anticipatory(rows,zones,prev,M,[w],tick=t,admitted=ad,mode='vanc',move_cost=int(fee),time_limit=limit)
        elif k in ('hifo','hifo10','adp','stoch'):
            paths=clinical_paths(rows,prev,ad,t,arr,H,10 if k=='hifo10' else 4,seed,ref.MODEL,s['los_knots'],'clinical',beds=len(zones)) if H else []
            if k=='stoch':
                if not paths:paths=[paper_vanc.point(rows,zones,prev,ad,t,arr,ref.MODEL,s['los_knots'])]
                a,info=solve_anticipatory(rows,zones,prev,M,paths,tick=t,admitted=ad,mode='hifo',move_cost=1,time_limit=limit)
            else:
                if k=='adp':import paper_adp as module
                else:import paper_hifo as module
                a,info=module.decide(rows,zones,prev,M,paths,t,move_cost=fee or 1,time_limit=limit)
        else:
            if k=='score_los':
                for row in rows:row['clinical_cdf']=row['score_cdf']
            a=po.decide(rows,zones,prev,M,ad,t,arr)
            g=po.last_audit;d=po.last_stats
            info={j:g.get(j) for j in ['regret','raw_loss_score','cumulative_limit','cumulative_regret','total_score_loss','cumulative_loss_limit']}
            info.update({j:d.get(j) for j in ['validation_checked','validation_rejected','proactive_accepted','candidates']})
            assert g['total_score_loss']<=g['cumulative_loss_limit'] and g['cumulative_regret']<=g['cumulative_limit']
            assert (priority_cutoff(rows,zones,prev)[3]-check_assignment(rows,zones,prev,M,a)[1])==100*g['raw_loss_score']
        ad.update({p:t for p in a.keys()-prev.keys()})
        logs.append(info)
        return a
    result=simulate(s,decide,s['move_budget'],4)
    assert len(logs)==60 and not result['metrics']['fallback_count']
    for step,info in zip(result['trace'],logs):step['solver_stats']=info
    return result
def validate(s,r):
    trace=r['trace'];z=s['zones'];M=s['move_budget'];patients=s['patients']
    m=evaluate_trace(s,trace,M,4)
    assert not m['violations'] and not m['fallback_count']
    ad={i:0 for i in s['initial']};prev=s['initial'];moves=Counter();statuses=Counter();gaps=[];inner=0;loss=0
    initial_bad=set();delay={};total=0;waiting=0;miss=0;area=0;extra=Counter()
    for step in trace:
        t=step['t'];a=step['assignment'];info=step.get('solver_stats') or {}
        prev={p:b for p,b in prev.items() if p not in step['departures']}
        available={p for p,u in patients.items() if u['arrival']<=t and p not in ad}
        assert set(prev)<=a.keys() and set(a)-set(prev)<=available
        new=a.keys()-prev.keys()
        score=lambda p:score_at(patients[p],t)
        diff=sum(sorted((score(i) for i in available),reverse=True)[:len(new)])-sum(score(p) for p in new)
        assert diff>=0;loss+=diff;step['priority_loss']=100*diff
        waiting+=sum(2*(1+.1*score(p)) for p in available-new)
        miss+=sum(z[b]!=patients[i]['zone'] for i,b in a.items());area+=len(a)
        for p in new:
            ad[p]=t
            if z[a[p]]!=patients[p]['zone']:initial_bad.add(p)
        for p,b in prev.items():
            if a[p]!=b:
                moves[p]+=1
                if p in initial_bad:delay.setdefault(p,t-ad[p])
        prev=a
        statuses[str(info.get('status','NA'))]+=1
        inner+=int(bool(info.get('fallback',False)))
        if info.get('bound') is not None and info.get('objective') is not None:gaps.append(abs(info['objective']-info['bound'])/max(1,abs(info['objective'])))
        for key in ('regret','validation_checked','validation_rejected','proactive_accepted','candidates'):extra[key]+=info.get(key) or 0
    assert m['moves']==sum(moves.values()) and m['occupied_patient_h']==2*area and m['mismatch_patient_h']==2*miss
    assert abs(m['weighted_wait_h_per_applicant']-waiting/s['application_count'])<1e-6
    for h in [6,12]:
        ids=[i for i in initial_bad if ad[i]+h<60]
        m[f'return{h*2}_eligible']=len(ids);m[f'return{h*2}_moved']=sum(delay.get(i,999)<=h for i in ids)
    m.update(group_metrics(s,trace))
    for step in trace:
        if step.get('guard') is None:step['guard']={}
    add_metrics(s,dict(metrics=m,trace=trace))
    m['severe_violations']=None
    m.update(loss=loss,repeat_moves=sum(moves.values())-len(moves),statuses=dict(statuses),inner_fallback=inner,
             mean_gap=float(np.mean(gaps)) if gaps else None,**extra)
    return m
def job(task):
    row,name=task
    if row['pool'] not in POOLS:POOLS[row['pool']]=loadpool(row['pool'])
    s=scene(row,POOLS[row['pool']])
    if name=='static24':
        for p in s['patients'].values():p['scores']=[p['scores'][0]]*len(p['scores'])
    if name in ('release08','release12'):
        for p in s['patients'].values():
            knots=np.array(s['los_knots']);p['clinical_cdf']=np.interp(knots/(.8 if name=='release08' else 1.2),knots,p['clinical_cdf']).tolist()
            p['clinical_cdf'][-1]=1.
    before=scenario_digest(s);res=trajectory(name,s)
    assert before==scenario_digest(s)
    m=validate(s,res)
    keep=['status','objective','bound','fallback','solver_seconds','active_slopes','slope_count','regret','raw_loss_score','cumulative_limit','cumulative_regret','total_score_loss','cumulative_loss_limit','validation_checked','validation_rejected','proactive_accepted','candidates','cap']
    steps=[dict(a=step['assignment'],s=step['runtime_seconds'],f=step['f'],audit={k:v for k,v in ((step.get('guard') or {}) | (step.get('solver_stats') or {})).items() if k in keep}) for step in res['trace']]
    plain=json.dumps(steps,default=js,separators=(',',':')).encode()
    label=sid(row)+'_'+name.replace(':','_')
    f=OUT/'traces'/(label+'.gz');f.parent.mkdir(parents=True,exist_ok=True);f.write_bytes(gzip.compress(plain,2,mtime=0))
    return dict(**row,id=sid(row),method=name,digest=before,trace=sha(f),metrics=m)
def run(batch,tasks,workers):
    p=OUT/(batch+'.jsonl')
    seen={(x['id'],x['method']) for x in (map(json.loads,p.read_bytes().splitlines()) if p.exists() else [])}
    pending=[t for t in tasks if (sid(t[0]),t[1]) not in seen]
    print(batch,len(tasks),len(pending),'pending',flush=True)
    if not pending:return
    start=time.perf_counter()
    with ProcessPoolExecutor(workers,initializer=init) as ex,p.open('a',encoding='utf8') as f:
        jobs={ex.submit(job,t):t for t in pending}
        for i,k in enumerate(as_completed(jobs),1):
            try:x=k.result()
            except Exception:
                print('failure',jobs[k],flush=True);traceback.print_exc()
                for j in jobs:j.cancel()
                raise
            f.write(json.dumps(x,default=js,allow_nan=False)+'\n');f.flush()
            if i%20==0 or i in (1,len(pending)):print(i,round(time.perf_counter()-start,2),flush=True)
def dev():
    return [dict(block='dev',pool='dev',layout='equal',seed=seed,beds=b,level=l) for seed in range(7299001,7299013) for b in [40,80] for l in ('high','surge')]
def tasks(batch):
    for r in grid():
        b=r['block'];i=r['seed']-7301000
        if batch==b and b!='speed':
            for name in BASE+(EXTERNAL if b in ('main','replication') else []):yield r,name
        if batch=='ablate' and b=='main':
            for name in ['no_future','pressure0','abl_fixed','abl_base','eps0','eps100']:yield r,name
        if batch=='extra' and b=='main' and i<=12:
            for name in ['fcfs','vanc_point12','hifo1','hifo10','stoch','short','long','more_paths','no_check','static24','release08','release12','score_los','only_paths','cost_score','donor_paths','abl_current','abl_total','abl_zero','abl_open','abl_reverse','abl_uncapped']:yield r,name
def command():
    batch=sys.argv[1];workers=int(sys.argv[2])
    if batch.startswith('dev'):
        methods={'devv':[RISK]+[f'vanc:{c},2' for c in (6,12,24,36)],'devh':[f'hifo:{c},2' for c in (.5,1,2,3)],'devb':[f'abl_budget_{x}_{y}' for x in [25,50,100] for y in [25,50,100]]}
        methods['devh2']=[f'hifo:{c},2.0' for c in (.5,1,2,3)]
        methods['devv2']=[f'vanc:{c},2.0' for c in (6,12,24,36)]
        t=[(r,m) for r in dev() for m in methods[batch]]
    elif batch=='test':
        init()
        for n in sys.argv[3:]:
            start=time.perf_counter();x=job((dict(dev()[1],block='test'),n))
            print(n,round(time.perf_counter()-start,2),x['metrics']['moves'],x['metrics']['statuses'],flush=True)
        return
    else:
        from paper_lock import verify
        verify()
        t=list(tasks(batch))
    run(batch,t,workers)
if __name__=='__main__':command()

