"""Evaluate the two alternative credit formulas at the very same before-states."""
import gzip,math
from paper_run import *
from paper_data import *
from pressure_exact import GuardedPolicy
from stability_model import GuardConfig
from multistage_forecast_v2 import arrival_mean
import paper_lock
def trace(r,n):
    if 'C16' not in POOLS:POOLS['C16']=loadpool('C16')
    s=scene(r,POOLS['C16']);z=s['zones'];M=s['move_budget'];sel=read(OUT/'selection.json')
    strict=GuardedPolicy(GuardConfig(static_allowance=0),pressure_for(s,DESIGN))
    runs=json.loads(gzip.decompress((OUT/'traces'/(sid(r)+'_'+n+'.gz')).read_bytes()))
    a=s['initial'];ad={p:0 for p in a};arr=[];occ=extra=0;obs=Counter()
    for t,v in enumerate(runs):
        prev={i:b for i,b in a.items() if ad[i]+s['patients'][i]['service_steps']>t}
        rows=state_rows(s,t,prev,ad)
        visible_features(rows,s['patients'],DESIGN,ad,prev,t);visible_los(rows,s['patients'])
        arr.append(sum(i['arrival']==t and i['pid'] not in prev for i in rows))
        expected=arrival_mean(arr,len(z),min(6,59-t),ref.MODEL)
        strict(rows,z,prev,M);g=strict.last_audit;d=g['minimum_mismatch'];d0=g['locked_mismatch']
        a=v['a'];f=check_assignment(rows,z,prev,M,a)
        occ+=len(a);q=len(rows)-len(a)
        rem=occ//100-extra;budget=min(rem,math.ceil(.025*len(a)))
        x,y=sel['budget']
        opened=min(d0,d+budget)
        reverse=min(opened,max(d,math.floor((x*q+y*expected)/100)))
        default=min(opened,d if q>0 else d0)
        assert d<=reverse<=opened
        cap={MAIN:default,'abl_reverse':reverse,'abl_open':opened,'abl_zero':d}[n]
        assert f[4]<=cap,(n,t,f[4],cap)
        extra+=max(0,f[4]-d);ad.update({i:t for i in a.keys()-prev.keys()})
        obs.update(ticks=1,opened=opened-d,reverse=reverse-d,default=default-d,changed=int(opened!=reverse),spent=max(0,f[4]-d),
            credit_zero=int(extra==occ//100 and occ>=100),queue=int(q>0),limit_positive=int(occ>=100),reduced_vs_default=int(reverse<default),increased_vs_default=int(reverse>default))
    return dict(id=sid(r),method=n,counts=dict(obs))
def one(r):
    return [trace(r,n) for n in [MAIN,'abl_open','abl_reverse','abl_zero']]
if __name__=='__main__':
    paper_lock.verify()
    with ProcessPoolExecutor(5,initializer=init) as ex:raw=sum(ex.map(one,grid()[:48]),[])
    totals={n:dict(sum((Counter(x['counts']) for x in raw if x['method']==n),Counter())) for n in set(x['method'] for x in raw)}
    write(OUT/'budget_effect.json',dict(rows=raw,totals=totals));print(totals)
