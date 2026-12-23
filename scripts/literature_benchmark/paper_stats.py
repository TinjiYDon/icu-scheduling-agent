"""Prespecified seed-cluster inference. No tick- or patient-level pseudoreplication."""
import sys,json,math,csv
from collections import defaultdict
from functools import lru_cache
import numpy as np
from scipy.stats import ttest_1samp
from paper_data import OUT,grid,read,write,sha,sid
from paper_run import MAIN,RISK,BASE,EXTERNAL,dev,tasks
RATE='moves_per_100_patient_days'
WAIT='weighted_wait_h_per_applicant'
GROUPS=['current_high','current_lower','protected','unprotected']
limits={WAIT:.1,'high_mean_wait_h':.1,'dynamic_high_wait_h_per_applicant':.05,'p90_wait_h':1.,'low_p90_wait_h':1.,
        'admission_rate':-.005,'matching_rate':-.005,'high_6h_rate':-.01,
        **{g+'_matching_rate':-.005 for g in GROUPS},**{g+'_move_rate':1.05 for g in GROUPS}}
fields=[RATE,*limits,'mean_wait_h','admission_matching_rate','pending_at_end','repeat_moves','total_decision_s','loss','moves','occupied_patient_h','inner_fallback','fallback_count','violations']
def load(tag):
    f=OUT/(tag+'.jsonl')
    data=[json.loads(l) for l in f.read_bytes().splitlines()]
    keys={(x['id'],x['method']) for x in data}
    assert len(keys)==len(data)
    if not tag.startswith('dev') and tag in ('main','load','layout','replication','ablate','extra'):
        assert keys=={(sid(r),m) for r,m in tasks(tag)}
    for x in data:
        m=x['metrics']
        assert m['violations']==m['fallback_count']==0
        assert abs(m[RATE]-2400*m['moves']/m['occupied_patient_h'])<1e-7
        assert sha(OUT/'traces'/(x['id']+'_'+x['method'].replace(':','_')+'.gz'))==x['trace']
    return sorted(data,key=lambda x:(x['id'],x['method']))
def group(data):
    out=defaultdict(dict)
    for x in data:
        assert x['id'] not in out[x['method']]
        out[x['method']][x['id']]=x
    return out
def avg(d,k):
    vals=[x['metrics'][k] for x in d.values() if x['metrics'][k] is not None]
    return float(np.mean(vals)) if vals else None
def select():
    data=[r for r in load('devv') if r['method']==RISK]+load('devv2')+load('devh2')+load('devb')
    arms=group(data);base=arms.pop(RISK)
    assert set(base)==set(map(sid,dev())) and len(arms)==17
    curve={};scores=defaultdict(list)
    for key,d in arms.items():
        assert set(base)==set(d) and all(d[i]['digest']==base[i]['digest'] for i in d)
        gaps={}
        for k,t in limits.items():
            y=avg(d,k);x=avg(base,k)
            gap=(y/x-t if t==1.05 else (y-x-t)*np.sign(t))
            if gap>0:gaps[k]=float(gap/abs(t))
        if key.startswith('abl_'):name='budget';value=list(map(int,key.split('_')[-2:]))
        else:name=key.split(':')[0];value=float(key.split(':')[1].split(',')[0])
        ranking=(len(gaps),sum(gaps.values()),avg(d,RATE),avg(d,WAIT),value)
        scores[name].append(ranking)
        curve[key]=dict(violations=gaps,rank=ranking,means={k:avg(d,k) for k in fields})
    result={n:min(x)[-1] for n,x in scores.items()}
    print(result,{k:min(v)[:4] for k,v in scores.items()})
    write(OUT/'selection.json',dict(**result,curve=curve,n=len(base),ref=RISK))
@lru_cache(None)
def boot(n):
    return np.random.default_rng(7310001).integers(0,n,(20000,n))
def pair(y,x,match=True):
    assert set(y)==set(x)
    if match:assert all(y[i]['digest']==x[i]['digest'] for i in x)
    result={};bad=[]
    for k in [RATE,*limits]:
        b=defaultdict(list)
        for i in x:
            v=(x[i]['metrics'][k],y[i]['metrics'][k])
            if None not in v:b[x[i]['seed']].append(v)
        if len(b)<2:
            bad.append(k);continue
        a=np.array([np.mean(b[j],axis=0) for j in sorted(b)])
        miss=len(x)-sum(map(len,b.values()))
        er=boot(len(b));xb,yb=a[er].mean(axis=1).T
        r=k==RATE or limits.get(k)==1.05
        p,q=a.mean(axis=0);ratio=r and p>0 and min(xb)>0
        values=yb/xb if ratio else yb-xb
        l,h=np.quantile(values,[.025,.975])
        target=limits.get(k,1.)
        if r and not ratio:
            noninferior=np.quantile(yb-target*xb,.975)<=0 and k!=RATE
        else:noninferior=(h<1 if k==RATE else h<=target if target>0 else l>=target)
        passed=bool(noninferior and miss==0)
        if not passed:bad.append(k)
        result[k]=dict(ref=p,model=q,unit='ratio' if ratio else 'diff',estimate=q/p if ratio else q-p,
                         lower=l,upper=h,passed=passed,missing=miss,n=len(b))
        if k==RATE:
            delta=a[:,1]-a[:,0]
            result[k]['p']=float(ttest_1samp(delta,0).pvalue) if np.std(delta)>0 else float(not delta[0])
            result[k]['reduction_95pct']=[(1-h)*100,(1-l)*100] if ratio else None
    return dict(metrics=result,failed=bad,joint=not bad,at_least_5=not bad and bool(result[RATE]['upper']<=.95))
def summary(tag):
    data=load(tag)
    if tag in ('extra','ablate'):
        ids={x['id'] for x in data};data.extend(x for x in load('main') if x['id'] in ids and x['method']==MAIN)
    tables={}
    for level in ('all','high','surge'):
        subset=[x for x in data if level=='all' or x['level']==level]
        if not subset:continue
        arms=group(subset)
        means={m:{k:avg(d,k) for k in fields} for m,d in arms.items()}
        details={}
        for m,d in arms.items():
            values=list(d.values())
            from collections import Counter
            status=Counter()
            for x in values:status.update(x['metrics']['statuses'])
            details[m]=dict(episodes=len(d),status=dict(status),moves=sum(x['metrics']['moves'] for x in values),
                days=sum(x['metrics']['occupied_patient_h'] for x in values)/24,
                gap=avg(d,'mean_gap'),inner=sum(x['metrics']['inner_fallback'] for x in values))
        pairs={m:pair(arms[MAIN],d,m not in ['static24','release08','release12']) for m,d in arms.items() if m!=MAIN}
        if tag in ('main','replication') and level=='all':
            cur=0.
            for i,(p,m) in enumerate(sorted((pairs[m]['metrics'][RATE]['p'],m) for m in ('vanc','hifo','oreilly'))):
                cur=max(cur,min(1.,(3-i)*p));pairs[m]['holm']=cur
        tables[level]=dict(means=means,details=details,comparisons=pairs)
    write(OUT/(tag+'_summary.json'),tables)
    with (OUT/(tag+'_summary.csv')).open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f);w.writerow(['scope','method','episodes',*fields,'total_moves','inner_fallbacks'])
        for l,t in tables.items():
            for m,v in t['means'].items():
                info=t['details'][m];w.writerow([l,m,info['episodes'],*[v[k] for k in fields],info['moves'],info['inner']])
    print(tag,len(data),'verified',flush=True)
    if tag in ('main','replication'):
        print([(m,*(round(v[k],4) for k in [RATE,WAIT,'matching_rate','current_high_matching_rate','low_p90_wait_h'])) for m,v in tables['all']['means'].items()])
        print(tables['all']['comparisons'][RISK]['failed'])
if __name__=='__main__':
    for arg in sys.argv[1:]:
        if arg=='select':select()
        else:summary(arg)

