"""Offline replay checks, including non-terminal forecast witnesses and cache switch.
Changes are private to these processes, never used for the main timings.
"""
from paper_speed import *
import dual_policy as dp
import multistage_policy_v2 as v2
from certified_policy import DecisionCache
import inspect,textwrap,functools

def changed(fn,src,dst):
    g=fn.__globals__.copy()
    body=textwrap.dedent(inspect.getsource(fn))
    assert body.count(src)==1
    exec(compile(body.replace(src,dst),__file__,'exec'),g)
    return g[fn.__name__]
def compare(row):
    import paper_lock
    paper_lock.verify()
    online.init()
    s=scene(row,loadpool(row['pool']))
    batch,rollout=dp.forecast_batch,v2.rollout
    hits=[];expected=[]
    class Verify(DualPolicy):
        def __init__(self,*a,**kw):super().__init__(*a,verify_paths=True,**kw)
        def evaluate_paths(self,*a,**kw):
            d=[];r=[];h=a[-2].horizon
            def snapshot(ls,one):
                def call(rows,z,old,plan,pressure):
                    v=one(rows,z,old,plan,pressure)
                    ls.append((old,plan,v))
                    return v
                return call
            dp.forecast_batch=bind(batch,one_period=snapshot(d,dp.one_period))
            v2.rollout=bind(rollout,one_period=snapshot(r,v2.one_period))
            try:res=super().evaluate_paths(*a,**kw)
            finally:dp.forecast_batch=batch;v2.rollout=rollout
            assert len(d)%h==0 and len(d)//h==len(r)//(h+1)
            for i,(old,plan,val) in enumerate(d):
                j,k=divmod(i,h)
                a0,p0,v0=r[j*(h+1)+k+1]
                assert old==a0 and val==v0 and (k==h-1 or plan==p0)
            hits.append((len(d)//h,len(d)-len(d)//h))
            return res
    out=episode(s,None,0,arms={'verify':Verify})
    assert sum(q[0] for q in hits)==out['certificates']['verify'].get('forecast_paths',0)
    out['checks']=dict(evaluations=len(hits),path_metrics=sum(q[0] for q in hits),intermediate_beds=sum(q[1] for q in hits))
    write(OUT/'paths'/(sid(row)+'.json'),out)
    print(sid(row),out['checks'],flush=True)

def nocache():
    base=DecisionCache.improve
    no=changed(base,'if key in self.results:','if False:')
    batch=dp.forecast_batch
    noobs=changed(batch,'if key not in observations:','if True:')
    class NoReuse(DualPolicy):
        def decide(self,*a,**kw):
            DecisionCache.improve=no;dp.forecast_batch=noobs
            try:return super().decide(*a,**kw)
            finally:DecisionCache.improve=base;dp.forecast_batch=batch
    return dict(uncached=NoReuse,cached=DualPolicy)

def verify_aux():
    for row in [r for r in grid() if r['block']=='speed'][:12]:
        name=sid(row)
        ref=read(OUT/'speed'/(name+'_0.json'))
        for x in ([read(OUT/'paths'/(name+'.json'))] if row['seed']<=7304002 else [])+[read(OUT/k/(name+'_'+str(i)+'.json')) for k in ('cache','factor') for i in range(3)]:
            assert [q['identity'] for q in x['records']]==[q['identity'] for q in ref['records']]
            c=x['certificates'].get('uncached',{})
            assert not c.get('observation_reuse') and not c.get('solve_reuse')
    print('path, cache, factor all match the speed block')
if __name__=='__main__':
    rows=[r for r in grid() if r['block']=='speed']
    if sys.argv[1]=='verify':verify_aux()
    elif sys.argv[1]=='paths':
        with ProcessPoolExecutor(int(sys.argv[2])) as ex:list(ex.map(compare,rows[:8]))
    elif sys.argv[1]=='cache':
        n=int(sys.argv[2])
        with ProcessPoolExecutor(n) as ex:
            func=bind(batch,chosen_arms=nocache)
            # Use a top-level worker because Windows uses spawn.
            from paper_pathcheck import cache_task
            jobs=[ex.submit(cache_task,j,rows[j:12:n],n) for j in range(n)]
            for f in jobs:f.result()
def cache_task(j,rows,n):
    return bind(batch,chosen_arms=nocache)(j,rows,'cache',range(j*(32//n),(j+1)*(32//n)))
