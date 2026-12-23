"""Same-state first-action attribution. Each fork is followed by the same pressure rule."""
from paper_run import *
from certified_policy import bind
from pressure_exact import PressureGuardedPolicy
from stability_model import GuardConfig
from dual_policy import clinical_decide
from paper_vanc_window import solve_window,Window
import paper_hifo_fixed
from copy import deepcopy
def vanc_fixed(rows,z,prev,a,refplan,path,t,price):
    f=check_assignment(rows,z,prev,len(z),refplan)
    required=set(refplan)-prev.keys()
    class Plan(Window):
        def root(self,groups,k,req,elig,fallback):
            # Split tied groups by admission membership before calling this.
            root,moves=super().root(groups,k,required,required,{p:z[b] for p,b in refplan.items()})
            self.model.add(sum(value for key,(by_g,_) in root.items() for g,value in by_g.items() if g!=key[1])<=f[4])
            return root,moves
    import multistage_literature as lit
    def cohorts(*args):
        x=lit._cohorts(*args);out={}
        for key,group in x.items():
            for flag in [0,1]:
                ids=[i for i in group if int(i in refplan)==flag]
                if ids:out[key+(flag,)]=ids
        # Scores have an unused end slot for splitting pooled cohorts.
        return {(o,g,((sig[0][0],sig[0][1]+(flag,)),)):ids for (o,g,sig,flag),ids in out.items()}
    return bind(solve_window,_Plan=Plan,_cohorts=cohorts)(rows,z,prev,f[5],[path],tick=t,admitted=a,mode='vanc',move_cost=int(price),time_limit=2)
def branch(s,t,ad,action,baseline):
    a=ad.copy();a.update({p:t for p in action if p not in a})
    p=deepcopy(baseline);moves=miss=0
    for h in range(t+1,t+7):
        old={i:b for i,b in action.items() if a[i]+s['patients'][i]['service_steps']>h}
        rows=state_rows(s,h,old,a);visible_features(rows,s['patients'],DESIGN,a,old,h)
        action=p(rows,s['zones'],old,s['move_budget'])
        f=check_assignment(rows,s['zones'],old,s['move_budget'],action)
        moves+=f[5];miss+=f[4]
        a.update({i:h for i in action.keys()-old.keys()})
    return [moves,miss]
def compare(r):
    if 'C16' not in POOLS:POOLS['C16']=loadpool('C16')
    s=scene(r,POOLS['C16']);z=s['zones'];M=s['move_budget'];sel=read(OUT/'selection.json')
    baseline=PressureGuardedPolicy(GuardConfig(regret_bp=100,instant_cap_bp=250),pressure_for(s,DESIGN),'pressure_queue')
    policy=policy_for('abl_fixed',s)
    ad=dict.fromkeys(s['initial'],0);plan=s['initial'];arr=[];out=[]
    for t in range(43):
        prev={i:b for i,b in plan.items() if ad[i]+s['patients'][i]['service_steps']>t}
        rows=state_rows(s,t,prev,ad);visible_features(rows,s['patients'],DESIGN,ad,prev,t);visible_los(rows,s['patients'])
        arr.append(sum(x['arrival']==t and x['pid'] not in prev for x in rows))
        plan=baseline(rows,z,prev,M);f=check_assignment(rows,z,prev,M,plan)
        if t in (6,18,30,42):
            path=paper_vanc.point(rows,z,prev,ad,t,arr,ref.MODEL,s['los_knots'])
            worlds=clinical_paths(rows,prev,ad,t,arr,3,4,(s['seed']*1000003+t*9176+479)%2**32,ref.MODEL,s['los_knots'],'clinical',beds=len(z))
            v,vs=vanc_fixed(rows,z,prev,ad,plan,path,t,sel['vanc'])
            h,hs=paper_hifo_fixed.decide(rows,z,prev,M,worlds,t,plan,move_cost=sel['hifo'])
            low=[x['score'] for x in rows if x['pid'] in plan and x['pid'] not in prev and max(x['score'],x['initial_score'])<4]
            def anchor(*args):
                return dict(assignment=plan,R=f[5],D=f[4],H=baseline.last_audit['forecast_cost'],regret=baseline.last_audit['regret'],score_loss=0,n_low=len(low),path='strict',flex_audit=dict(low_cutoff=min(low,default=None)))
            from multistage_frontier import generate_candidates
            def front(*args,**kwargs):
                points,guard=generate_candidates(*args,**kwargs)
                assert points[0]['assignment']==plan
                return points[:1],guard
            cand=deepcopy(policy);cand._clinical=bind(clinical_decide,cost_candidate=anchor,generate_candidates=front)
            mine=cand.decide(rows,z,prev,M,ad,t,arr)
            result={}
            for k,act in [('pressure',plan),('vanc',v),('hifo',h),('ours',mine)]:
                assert set(act)==set(plan) and check_assignment(rows,z,prev,M,act)[4:]==f[4:]
                result[k]=[sum(z[b]!=z[plan[i]] for i,b in act.items()),*branch(s,t,ad,act,baseline)]
            out.append(dict(id=sid(r),tick=t,arms=result,vanc_status=vs['status'],hifo_status=hs['status']))
        policy.move_counts.update(i for i,b in prev.items() if plan[i]!=b)
        policy.total_occupied=baseline.total_occupied;policy.total_regret=baseline.total_regret
        policy.total_low_admitted+=sum(x['pid'] in plan and x['pid'] not in prev and max(x['score'],x['initial_score'])<4 for x in rows)
        ad.update({i:t for i in plan.keys()-prev.keys()})
    return out
if __name__=='__main__':
    with ProcessPoolExecutor(int(sys.argv[1]),initializer=init) as ex:
        records=sum(ex.map(compare,[r for r in grid() if r['block']=='main'][:48]),[])
    write(OUT/'strict.json',records)
    print(len(records),{k:np.sum([x['arms'][k] for x in records],axis=0).tolist() for k in records[0]['arms']})

