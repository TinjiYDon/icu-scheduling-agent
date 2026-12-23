"""Online PAS models 1 and 2 and ICU information-matched deterministic forecast."""
import itertools, json, random, time
from collections import Counter
from pathlib import Path
import numpy as np
from scipy.optimize import milp, Bounds, LinearConstraint
from scipy.sparse import coo_matrix
import vancroonenburg as v
from clinical_los_policy import conditional_release
from multistage_forecast_v2 import arrival_mean
from multistage_literature import solve_anticipatory

OUT=Path(__file__).resolve().parents[3]/'output/icu_paper_run/vanc'
def instance():
    data=(OUT/'testdata8.txt').read_text()
    def section(a,b):
        return [s.split('|') for s in data.split(a+':')[1].split(b)[0].strip().splitlines() if s.strip()]
    def ints(s):return list(map(int,s.split()))
    depts={int(k.split()[0]):ints(' '.join(k.split()[2:])) for k,_ in section('DEPARTMENTS','ROOMPROPERTIES')}
    rooms={};people={};cost={}
    for k,cap,dep,gender,ss,props in section('ROOMS','BEDS'):
        r=int(k.split()[0]);s=ints(ss)
        rooms[r]=dict(gender=gender.strip(),capacity=int(cap),degrees=dict(zip(s[1::2],s[::2])),props=ints(props),age=depts[int(dep)])
    for k,dates,spec,pref,needed,wanted in section('PATIENTS','END.'):
        i,_,age,gender=k.split();i=int(i);age=int(age)
        a,d=ints(dates);n,sp,los=ints(spec);assert n==1 and los==d-a
        people[i]=dict(gender=gender,arrival=a,departure=d)
        for r,w in rooms.items():
            lo,hi=w['age']
            cost[i,r]=100*int(age<lo or (hi>0 and age>hi))+10*(w['degrees'].get(sp,3)-1)+8*max(0,w['capacity']-int(pref))+sum((50 if m else 20*z)*(1-h) for h,m,z in zip(w['props'],ints(needed),ints(wanted)))
    assert (len(people),len(rooms),sum(w['capacity'] for w in rooms.values()))==(895,148,441)
    return people,rooms,cost

def model(people,rooms,cost,t,old,allow=True,limit=40):
    # Current integral, future continuous, one expensive dummy for future registrations.
    start={i:max(t,p['arrival']) for i,p in people.items()}
    end={i:max(t+1,p['estimated_departure']) for i,p in people.items()}
    c=[];ints=[];upper=[];rr=[];cc=[];vv=[];lo=[];hi=[]
    def var(price,integer=True,ub=1):
        j=len(c);c.append(price);ints.append(integer);upper.append(ub);return j
    def con(terms,l,u):
        for j,w in terms:rr.append(len(lo));cc.append(j);vv.append(w)
        lo.append(l);hi.append(u)
    x={}
    for i,p in people.items():
        now=start[i]==t;length=end[i]-start[i]
        x[i]={r:var(cost[i,r]*length+110*int(i in old and old[i]!=r),now) for r,w in rooms.items()
              if (allow or i not in old or r==old[i]) and w['gender'] in ('D','N',p['gender'])}
        if not now:x[i][0]=var(length*10000,False)
        con([(j,1) for j in x[i].values()],1,1)
    active={h:frozenset(i for i in people if start[i]<=h<end[i]) for h in range(t,max(end.values()))}
    cliques={a for a in active.values() if not any(a<b for b in active.values())}
    for r,w in rooms.items():
        cap=w['capacity']
        for ids in cliques:con([(x[i][r],1) for i in ids if r in x[i]],0,cap)
        if w['gender']!='D':continue
        for ids,mult in Counter(active.values()).items():
            m,f=([(x[i][r],1) for i in ids if r in x[i] and people[i]['gender']==g] for g in ('M','F'))
            if not m or not f:continue
            a=var(50*mult,False,cap);y=var(0)
            con(m+[(a,-1)],0,np.inf);con(f+[(a,-1)],0,np.inf)
            con(m+[(a,-1),(y,-cap)],-np.inf,0);con(f+[(a,-1),(y,cap)],-np.inf,cap)
    mat=coo_matrix((vv,(rr,cc)),shape=(len(lo),len(c))).tocsc()
    result=milp(c,integrality=ints,bounds=Bounds(np.zeros(len(c)),upper),
                constraints=LinearConstraint(mat,lo,hi),options=dict(time_limit=limit,mip_rel_gap=0.0))
    if result.x is None:raise RuntimeError(str(result.message))
    z=result.x
    assert np.max(np.maximum(np.array(lo)-mat@z,mat@z-np.array(hi)))<1e-5
    assert max(abs(z[j]-round(z[j])) for j,b in enumerate(ints) if b)<1e-5
    chosen={i:r for i in x if start[i]==t for r,j in x[i].items() if z[j]>.5}
    value=sum(z[j]*(end[i]-start[i])*(cost[i,r] if r else 10000) for i in people for r,j in x[i].items())
    value+=110*sum(chosen[i]!=r for i,r in old.items())
    for ids in active.values():
        for r,w in rooms.items():
            if w['gender']=='D':value+=50*min(sum(z[x[i][r]] for i in ids if r in x[i] and people[i]['gender']==g) for g in ('M','F'))
    assert abs(value-result.fun)<1e-4
    return chosen,dict(cost=value/10,gap=result.mip_gap,optimal=result.success,dummy=sum(z[d[0]] for d in x.values() if 0 in d),cliques=len(cliques))
def test():
    pats,rooms,cost=v.published_excerpt(11,0)
    for i in range(12):
        p={k:a for k,a in pats.items() if a['arrival']<=i<a['departure']}
        if p:assert abs(model(p,rooms,cost,i,{})[1]['cost']-v.reactive(p,rooms,i,{},cost)[1]/10)<1e-6
    p={i:dict(arrival=int(i>0),estimated_departure=2,gender='M') for i in range(3)}
    r={1:dict(capacity=1,gender='N'),2:dict(capacity=1,gender='N')}
    w={(i,g):10*int(g!=1) for i in p for g in r}
    y,h=model(p,r,w,0,{})
    assert y=={0:1} and abs(h['dummy']-1)<1e-6 and abs(h['cost']-1001)<1e-6
    return v.check_hand_case()
def public(arg):
    anticip,allow,seed,acc,em=arg
    people,rooms,cost=instance();rng=random.Random(seed)
    for i,p in people.items():
        a=p['arrival'];p['estimated_departure']=max(a+1,p['departure']+rng.randint(-acc,acc))
        p['registered']=a if rng.random()<em else rng.randint(a-21,a-1)
    old={};stats=[]
    for t in range(max(p['departure'] for p in people.values())):
        selected={i:p for i,p in people.items() if (p['registered'] if anticip else p['arrival'])<=t<p['departure']}
        if not selected:continue
        old={i:r for i,r in old.items() if i in selected}
        now={i:dict(gender=p['gender'],estimated_departure=t+1) for i,p in selected.items() if p['arrival']<=t}
        plan,row=model(selected,rooms,cost,t,old,allow)
        row.update(day=t,realized=v.reactive_cost(now,rooms,t,old,cost,plan,allow)/10,moves=sum(plan[i]!=r for i,r in old.items()),active=len(now))
        stats.append(row);old=plan
    assert sum(x['active'] for x in stats)==sum(p['departure']-p['arrival'] for p in people.values())
    out=dict(params=arg,days=stats,cost=sum(s['realized'] for s in stats),moves=sum(s['moves'] for s in stats),proved=sum(int(s['optimal']) for s in stats))
    (OUT/('public_'+'_'.join(map(str,arg))+'.json')).write_text(json.dumps(out,default=float))
    print(arg,out['cost'],out['moves'],out['proved'],flush=True)

def point(rows,zones,prev,ad,t,arrivals,forecast,knots):
    H=min(3,59-t);people={};ranks=[]
    for r in rows:
        p=r['pid'];spent=t-ad[p] if p in prev else 0
        rem=1-conditional_release(knots,r['clinical_cdf'],spent,np.arange(max(1,knots[-1]-spent)))
        duration=spent+max(1,round(float(rem.sum())))
        people[p]=dict(pid=p,zone=r['zone'],arrival=r['arrival'],service_steps=duration,scores=list(r['scores_seen']),rank=r['rank'])
        ranks.append(r['rank'])
    counts=Counter(forecast._zones);n=sum(counts.values())
    if not hasattr(forecast,'_vmeans'):
        forecast._vmeans={g:(round(float(np.mean([s[0] for z,s in zip(forecast._zones,forecast._scores) if z==g]))),
                             round(float(np.mean([u for z,u in zip(forecast._zones,forecast._durations) if z==g])))) for g in counts}
    last=0
    for h in range(1,H+1):
        total=round(arrival_mean(arrivals,len(zones),h,forecast));want={g:(total-last)*m/n for g,m in counts.items()}
        nums={g:int(u) for g,u in want.items()}
        for g in sorted(nums,key=lambda z:(nums[z]-want[z],z))[:total-last-sum(nums.values())]:nums[g]+=1
        for g,num in sorted(nums.items()):
            s,d=forecast._vmeans[g]
            for _ in range(num):
                last+=1;p=f'F{last}'
                people[p]=dict(pid=p,rank=max(ranks,default=0)+last,zone=g,arrival=t+h,service_steps=d,scores=[s])
    return dict(patients=people,initial=dict(prev),root_tick=t,horizon=t+H+1,admitted={p:ad[p] for p in prev},step_hours=2)
if __name__=='__main__':
    from concurrent.futures import ProcessPoolExecutor
    (OUT/'checks.json').write_text(json.dumps(test()))
    print('small checks passed',flush=True)
    with ProcessPoolExecutor(4) as ex:list(ex.map(public,[(x,y,11,2,.5) for x in [False,True] for y in [False,True]]))

