"""Sensitivity experiments. Fixed policies, no parameter selection from outcomes."""
from paper_run import *
import run_stability_benchmark as stability
from certified_policy import bind
from scipy.stats import ttest_1samp
from clinical_los_policy import conditional_release
from paper_stats import group,pair,avg,RATE,WAIT
def sensitivity(r):
    if 'C16' not in POOLS:POOLS['C16']=loadpool('C16')
    data=POOLS['C16'];items=[]
    for variant in ('demand08','demand12','duration','static','slow','fast'):
        def get():
            s=scene(r,data)
            if variant.startswith('demand'):
                scale=.8 if variant=='demand08' else 1.2
                gen=bind(stability.make_scenario,LOADS={k:v*scale for k,v in stability.LOADS.items()})
                s=gen(data['pool'],DESIGN,seed=r['seed'],beds=r['beds'],layout=r['layout'],level=r['level'])
                s['los_knots']=data['knots'];c={p['profile_id']:p for p in data['pool']}
                for p in s['patients'].values():
                    for k in ('clinical_cdf','score_cdf'):p[k]=c[p['profile_id']][k]
            if variant=='static':
                for p in s['patients'].values():p['scores']=[p['scores'][0]]*len(p['scores'])
            if variant in ('slow','fast'):
                for p in s['patients'].values():
                    knots=np.asarray(s['los_knots'])
                    p['clinical_cdf']=np.interp(knots/(.8 if variant=='fast' else 1.2),knots,p['clinical_cdf']).tolist()
                    p['clinical_cdf'][-1]=1.
            return s
        for name in (MAIN,RISK):
            s=get();d=scenario_digest(s)
            if variant!='duration':result=trajectory(name,s)
            else:
                import run_churn_refinement as churn
                import paper_run as pr
                old=churn.simulate;used=Counter()
                def engine(scenario,policy,M,high_threshold):
                    def forward(rows,zones,prev,M):
                        a=policy(rows,zones,prev,M)
                        for i,b in prev.items():
                            if a[i]!=b and used[i]<3:
                                used[i]+=1
                                scenario['patients'][i]['service_steps']+=1
                        return a
                    return old(scenario,forward,M,high_threshold)
                try:
                    pr.simulate=churn.simulate=engine
                    result=pr.trajectory(name,s)
                finally:pr.simulate=churn.simulate=old
                assert sum(used.values())>0 or result['metrics']['moves']==0
            m=validate(s,result)
            items.append(dict(**r,method=name,variant=variant,id=sid(r),digest=d,metrics=m))
    return items
def brier(pool):
    data=loadpool(pool);k=data['knots']
    res={}
    for h in (3,6,12,24):
        truth=np.array([max(1,np.ceil(p['residual_hours']/2))<=h for p in data['pool']])
        for mode in ['clinical','score']:
            probs=np.array([np.interp(h,k,p[mode+'_cdf']) for p in data['pool']])
            bins=np.minimum(9,(probs*10).astype(int))
            cal=[dict(n=int((bins==j).sum()),p=probs[bins==j].mean(),actual=truth[bins==j].mean()) for j in range(10) if (bins==j).any()]
            res[f'{mode}_{2*h}h']=dict(brier=float(np.mean((truth-probs)**2)),calibration=cal)
    return res
if __name__=='__main__':
    if sys.argv[1]=='time':
        sel=read(OUT/'selection.json')
        args=[(r,f'{name}:{sel[name]},{limit}') for r in grid()[:48] for name in ['vanc','hifo'] for limit in (.2,10)]
        run('limits',args,int(sys.argv[2]))
    else:
        with ProcessPoolExecutor(int(sys.argv[1]),initializer=init) as ex:
            raw=[]
            for j,rows in enumerate(ex.map(sensitivity,grid()[:48])):
                raw.extend(rows);print(j+1,flush=True)
        write(OUT/'robust.json',raw)
        result={}
        for v in sorted(set(x['variant'] for x in raw)):
            g=group([x for x in raw if x['variant']==v])
            result[v]=pair(g[MAIN],g[RISK])
        write(OUT/'robust_summary.json',result)
        write(OUT/'brier.json',{k:brier(k) for k in ['C16','C17']})

