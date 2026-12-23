"""Record and independently replay effective actions for the two-second response experiment."""
import inspect,sys,gzip
import paper_deadline as dl
from paper_deadline import *
import paper_lock
def recorded(items):
    src=inspect.getsource(dl.worker)
    def change(a,b):
        nonlocal src
        assert src.count(a)==1
        src=src.replace(a,b)
    change("'deadline'","'deadline_valid'")
    change('shadow=[0]','shadow=[0]; actions=[]; ledgers=[]')
    change('return act','actions.append(dict(act))\n                    ledgers.append([state[k] for k in ("total_occupied","total_regret","total_low_admitted","total_score_loss")])\n                    return act')
    change('metrics=metrics))','metrics=metrics,actions=actions,ledgers=ledgers))')
    scope=vars(dl).copy();exec(compile(src,__file__,'exec'),scope)
    scope['worker'](items)
def replay(r):
    if 'C16' not in POOLS:POOLS['C16']=loadpool('C16')
    s=scene(r,POOLS['C16']);z=s['zones'];M=s['move_budget']
    results=[]
    for name in BASE+EXTERNAL:
        x=read(OUT/'deadline_valid'/(sid(r)+'_'+name+'.json'))
        a=s['initial'];ad={i:0 for i in a}
        strict=PressureGuardedPolicy(GuardConfig(regret_bp=100,instant_cap_bp=250),pressure_for(s,DESIGN),'pressure_queue')
        loss=occ=low=extra=0
        trace=[];actions=x.pop('actions');ledger=x.pop('ledgers')
        assert len(actions)==len(ledger)==len(x['times'])==60 and len(x['late'])==len(x['late_compute_s'])
        for t,act in enumerate(actions):
            departures=[i for i in a if ad[i]+s['patients'][i]['service_steps']<=t]
            old={i:b for i,b in a.items() if i not in departures}
            rows=state_rows(s,t,old,ad);visible_features(rows,s['patients'],DESIGN,ad,old,t)
            safe=strict(rows,z,old,M);g=strict.last_audit
            new=act.keys()-old.keys()
            if t in x['late']:assert act==safe
            f=check_assignment(rows,z,old,M,act)
            ids={i['pid'] for i in rows if max(i['score'],i['initial_score'])<4}
            occ+=len(act);low+=len(new&ids);extra+=max(0,f[4]-g['minimum_mismatch'])
            loss+=(g['priority_optimum']-f[1])//100
            if name in BASE:
                strict.total_regret=extra
                assert (safe.keys()^act.keys())<=ids and f[4]<=g['mismatch_upper']
            assert [occ,extra,low,loss]==ledger[t]
            trace.append(dict(t=t,assignment=act,new=sorted(new),departures=departures,runtime_seconds=x['times'][t],fallback=None,f=f))
            ad.update({i:t for i in new});a=act
        m=evaluate_trace(s,trace,M,4)
        for key in ['moves','mismatch_patient_h','admitted_count','weighted_wait_h_per_applicant','occupied_patient_h']:
            assert abs(m[key]-x['metrics'][key])<1e-8
        origin=json.loads(gzip.decompress((OUT/'traces'/(sid(r)+'_'+name+'.gz')).read_bytes()))
        x.update(seed=r['seed'],digest=scenario_digest(s),difference_ticks=sum(o['a']!=b for o,b in zip(origin,actions)))
        if name in BASE+['oreilly','score_greedy','adp'] and not x['late']:
            assert not x['difference_ticks'],(sid(r),name,x['difference_ticks'])
        results.append(x)
    return results
if __name__=='__main__':
    paper_lock.verify();n=int(sys.argv[1]);r=grid()[:48]
    with ProcessPoolExecutor(n) as ex:
        list(ex.map(recorded,[r[i::n] for i in range(n)]))
        result=sum(ex.map(replay,r),[])
    write(OUT/'deadline_verified.json',result)
    print('verified',len(result),sum(len(x['late']) for x in result),flush=True)
