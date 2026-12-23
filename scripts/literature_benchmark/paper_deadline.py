"""2 s rolling deadline with a common strict reference and isolated one-clock decisions."""
from paper_run import *
from clinical_los_policy import ClinicalRosterPolicy,ClinicalConfig
from run_equity_refinement import EquityPolicy,RULES as E
from run_churn_refinement import ChurnPolicy,RULES as C
from pressure_exact import PressureGuardedPolicy
from stability_model import GuardConfig
import paper_hifo,paper_adp,oreilly
from paper_vanc_window import solve_window
def ready():
    init();paper_adp.weights();return True
def propose(name,rows,z,prev,M,ad,t,arr,pressure,seed,knots,state,fees):
    extra=()
    if name=='score_greedy':return greedy_policy(rows,z,prev,M)
    if name=='oreilly':return oreilly.oreilly_policy(rows,z,prev,M)
    if name=='adp':return paper_adp.decide(rows,z,prev,M,[],t)[0]
    if name=='hifo':
        paths=clinical_paths(rows,prev,ad,t,arr,min(3,59-t),4,(seed*1000003+t*9176+479)%2**32,ref.MODEL,knots,'clinical',beds=len(z)) if t<59 else []
        return paper_hifo.decide(rows,z,prev,M,paths,t,fees[name],10)[0]
    if name=='vanc':
        path=paper_vanc.point(rows,z,prev,ad,t,arr,ref.MODEL,knots)
        for i,p in path['patients'].items():
            start=ad[i] if i in prev else max(t,p['arrival'])
            p['service_steps']=min(p['service_steps'],path['horizon']-start)
        return solve_window(rows,z,prev,M,[path],tick=t,admitted=ad,mode='vanc',move_cost=int(fees[name]),time_limit=10)[0]
    args=pressure,DESIGN,ref.MODEL,online.WAIT,seed,knots
    if name==MAIN:po=DualPolicy(ProactiveConfig(300,'placement',4),*args)
    elif name==RISK:po=ChurnPolicy(C[name],*args)
    elif name=='exact_penalty':po=EquityPolicy(E[name],*args)
    else:
        assert name=='clinical_locked_48'
        po=ClinicalRosterPolicy(ClinicalConfig(cost_horizon=48),*args)
    for k,v in state.items():
        if hasattr(po,k):setattr(po,k,v)
    return po.decide(rows,z,prev,M,ad,t,arr)

def worker(items):
    from concurrent.futures import TimeoutError
    sel=read(OUT/'selection.json');fees={k:sel[k] for k in ('hifo','vanc')}
    data=loadpool('C16')
    with ProcessPoolExecutor(1) as ex:
        assert ex.submit(ready).result()
        for r in items:
            s=scene(r,data);pressure=pressure_for(s,DESIGN)
            for name in BASE+EXTERNAL:
                path=OUT/'deadline'/(sid(r)+'_'+name+'.json')
                if path.exists():continue
                ad={p:0 for p in s['initial']};arr=[];times=[];late=[];retired=[]
                state=dict(total_occupied=0,total_regret=0,total_low_admitted=0,total_score_loss=0,
                   move_counts=Counter(),occupancy=Counter(),queue_occupied=0,lower_occupied=0,unprotected_occupied=0)
                def decide(rows,z,prev,M):
                    t=len(arr);start=time.perf_counter()
                    visible_features(rows,s['patients'],DESIGN,ad,prev,t);visible_los(rows,s['patients'])
                    arr.append(sum(r['arrival']==t and r['pid'] not in prev for r in rows))
                    strict=PressureGuardedPolicy(GuardConfig(regret_bp=100,instant_cap_bp=250),pressure,'pressure_queue')
                    strict.total_occupied=state['total_occupied']
                    strict.total_regret=state['total_regret'] if name in BASE else shadow[0]
                    safe=strict(rows,z,prev,M);g=strict.last_audit
                    if time.perf_counter()-start>=2:raise AssertionError('Reference missed deadline')
                    shadow[0]=strict.total_regret;act=safe
                    fut=None
                    if name!='exact_default':
                        fut=ex.submit(propose,name,rows,z,prev,M,ad.copy(),t,list(arr),pressure,s['seed'],s['los_knots'],
                                      {k:(v.copy() if isinstance(v,Counter) else v) for k,v in state.items()},fees)
                        try:
                            act=fut.result(timeout=max(0.,2-time.perf_counter()+start))
                            if time.perf_counter()-start>2:raise TimeoutError()
                        except TimeoutError:
                            act=safe;late.append(t)
                    times.append(time.perf_counter()-start)
                    if fut and t in late:
                        # No speculative state commits. Drain outside the response clock before the next tick.
                        fut.result();retired.append(time.perf_counter()-start)
                    f=check_assignment(rows,z,prev,M,act)
                    high={x['pid'] for x in rows if x['score']>=4}
                    prot=high|{x['pid'] for x in rows if x['initial_score']>=4}
                    new=act.keys()-prev.keys()
                    state['total_occupied']+=len(act);state['total_regret']+=max(f[4]-g['minimum_mismatch'],0)
                    state['total_low_admitted']+=len(new-prot);state['total_score_loss']+=(g['priority_optimum']-f[1])//100
                    state['queue_occupied']+=len(act)*int(len(rows)>len(z))
                    state['lower_occupied']+=len(act.keys()-high);state['unprotected_occupied']+=len(act.keys()-prot)
                    state['move_counts'].update(i for i,b in prev.items() if act[i]!=b)
                    state['occupancy'].update('high' if i in high else 'lower' for i in act)
                    state['occupancy'].update('protected' if i in prot else 'ordinary' for i in act)
                    if name in BASE:
                        assert state['total_regret']<=state['total_occupied']//100 and state['total_score_loss']<=state['total_low_admitted']//4
                    ad.update({i:t for i in new})
                    return act
                shadow=[0]
                result=simulate(s,decide,s['move_budget'],4);metrics=validate(s,result)
                assert len(times)==60 and metrics['moves']==sum(state['move_counts'].values())
                write(path,dict(id=sid(r),method=name,times=times,late=late,late_compute_s=retired,metrics=metrics))
            print(sid(r),flush=True)
if __name__=='__main__':
    n=int(sys.argv[1])
    with ProcessPoolExecutor(n) as ex:
        list(ex.map(worker,[grid()[:48][i::n] for i in range(n)]))

