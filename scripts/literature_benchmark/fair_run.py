"""State-specific online replay, with previous initial seeds and frozen predictors."""
from concurrent.futures import ProcessPoolExecutor,as_completed
from collections import Counter
from pathlib import Path
import hashlib,json,sys,time
import paper_run as pr
import paper_data as pd
from care_lock import inspect,DEST as OLD
from care_run import audit
from care_diagnosis import decompose
from fair_window import FairPolicy,ARMS
D=OLD.parent/'icu_fair_window'
def lines(f):return [json.loads(r) for r in f.read_bytes().splitlines()]
def dispatch(name,s):
    po=FairPolicy(pr.ProactiveConfig(300,'placement',0),pr.pressure_for(s,pr.DESIGN),pr.DESIGN,
        pr.ref.MODEL,pr.online.WAIT,s['seed'],s['los_knots'],variant=name)
    ad=dict.fromkeys(s['initial'],0);arr=[];logs=[]
    def decide(rows,z,prev,M):
        t=len(arr)
        pr.visible_features(rows,s['patients'],pr.DESIGN,ad,prev,t);pr.visible_los(rows,s['patients'])
        arr.append(sum(x['arrival']==t and x['pid'] not in prev for x in rows))
        a=po.decide(rows,z,prev,M,ad,t,arr)
        ad.update({p:t for p in a.keys()-prev.keys()})
        logs.append({k:po.last_audit[k] for k in ('regret','raw_loss_score','cumulative_limit','cumulative_regret','total_score_loss','cumulative_loss_limit')})
        return a
    r=pr.simulate(s,decide,s['move_budget'],4)
    assert len(logs)==len(po.decisions)==60 and not r['metrics']['fallback_count']
    for step,g in zip(r['trace'],logs):step['solver_stats']=g
    return r,po
def job(task):
    row,name=task
    if row['pool'] not in pr.POOLS:pr.POOLS[row['pool']]=pd.loadpool(row['pool'])
    s=pd.scene(row,pr.POOLS[row['pool']]);dg=pr.scenario_digest(s);start=time.perf_counter()
    r,po=dispatch(name,s) if name in ARMS+('disabled',) else (pr.trajectory(name,s),None)
    assert dg==pr.scenario_digest(s)
    m=pr.validate(s,r)
    plans=[x['assignment'] for x in r['trace']]
    det=decompose(s,plans);a=audit(s,plans,po) if po else Counter()
    assert len(plans)==60 and det['all_moves']==m['moves'] and det['high_moves']==m['current_high_moves']
    assert det['all_repeat']==m['repeat_moves'] and 2*det['all_bad']==m['mismatch_patient_h']
    if po:
        assert m['loss']==a['score_loss'] and a['queue_exceptions']==0
        del a['none']
        assert a['changed']==sum(v['kind']!='keep' for v in po.decisions)==a['confirmed']-a['rejected']
    h=hashlib.sha256(json.dumps(plans,sort_keys=True).encode()).hexdigest()
    return dict(**row,id=pd.sid(row),method=name,digest=dg,metrics=m,detail=det,actions=a,plan_hash=h,elapsed=time.perf_counter()-start)
def run(tag,rows,names,n):
    inspect();D.mkdir(exist_ok=True)
    target=D/(tag+'.jsonl')
    start=time.perf_counter();tasks=[(r,k) for r in rows for k in names]
    print(tag,len(tasks),flush=True)
    with target.open('x',encoding='utf8') as f,ProcessPoolExecutor(n,initializer=pr.init) as ex:
        jobs={ex.submit(job,t):t for t in tasks}
        for i,k in enumerate(as_completed(jobs),1):
            try:x=k.result()
            except Exception:
                print('failure',jobs[k],flush=True)
                for j in jobs:j.cancel()
                raise
            f.write(json.dumps(x,default=pd.js,allow_nan=False)+'\n');f.flush()
            if i%12==0 or i in (1,len(tasks)):print(i,round(time.perf_counter()-start,2),flush=True)
    x=lines(target)
    assert {(v['id'],v['method']) for v in x}=={(pd.sid(r),k) for r,k in tasks}
    if rows[0]['pool']=='dev':
        prior={v['id']:v for v in lines(OLD/'dev.jsonl') if v['method']=='pressure0'}
        for v in x:
            b=prior[v['id']];assert v['digest']==b['digest']
            if v['method']=='disabled' or (v['method'] in ARMS and not v['actions'].get('changed')):
                assert v['plan_hash']==b['plan_hash']
    print('PASS',tag,len(x)*60,flush=True)
if __name__=='__main__':
    mode,n=sys.argv[1:3];n=int(n)
    if mode.startswith('pilot'):run(mode,pr.dev()[:8],['disabled','full'],n)
    elif mode=='dev':
        from fair_gate import check_lock
        check_lock()
        run(mode,pr.dev(),ARMS,n)
        check_lock()
    elif mode in ('main','replication'):
        from fair_gate import check_lock
        check_lock()
        run(mode,[v for v in pd.grid() if v['block']==mode],['full'],n)
        check_lock()
