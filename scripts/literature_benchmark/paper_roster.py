"""Full 60-tick closed-loop continuation with strict identities on each arm's OWN state."""
from paper_strict import *
import paper_lock
from multistage_frontier import generate_candidates
def one(r):
    if 'C16' not in POOLS:POOLS['C16']=loadpool('C16')
    s=scene(r,POOLS['C16']);z=s['zones'];M=s['move_budget'];sel=read(OUT/'selection.json')
    out=[]
    for method in ('pressure','ours','vanc','hifo'):
        strict=PressureGuardedPolicy(GuardConfig(regret_bp=100,instant_cap_bp=250),pressure_for(s,DESIGN),'pressure_queue')
        po=policy_for('abl_fixed',s)
        ad=dict.fromkeys(s['initial'],0);arr=[];stats=Counter();moves=Counter();shifts=0;repeat_at_entry=0;max_hist=0
        def decide(rows,z,prev,M):
            nonlocal shifts,repeat_at_entry,max_hist
            t=len(arr);visible_features(rows,s['patients'],DESIGN,ad,prev,t);visible_los(rows,s['patients'])
            arr.append(sum(x['arrival']==t and x['pid'] not in prev for x in rows))
            plan=strict(rows,z,prev,M);f=check_assignment(rows,z,prev,M,plan)
            if method=='pressure':act=plan
            elif method=='vanc':
                path=paper_vanc.point(rows,z,prev,ad,t,arr,ref.MODEL,s['los_knots'])
                for i,p in path['patients'].items():
                    start=ad[i] if i in prev else max(t,p['arrival'])
                    p['service_steps']=min(p['service_steps'],path['horizon']-start)
                act,vs=vanc_fixed(rows,z,prev,ad,plan,path,t,sel['vanc']);stats[vs['status']]+=1
            elif method=='hifo':
                H=min(3,59-t)
                w=clinical_paths(rows,prev,ad,t,arr,H,4,(s['seed']*1000003+t*9176+479)%2**32,ref.MODEL,s['los_knots'],'clinical',beds=len(z)) if H else []
                act,hs=paper_hifo_fixed.decide(rows,z,prev,M,w,t,plan,move_cost=sel['hifo']);stats[hs['status']]+=1
            else:
                low=[x['score'] for x in rows if x['pid'] in plan and x['pid'] not in prev and max(x['score'],x['initial_score'])<4]
                def anchor(*args):
                    return dict(assignment=plan,R=f[5],D=f[4],H=strict.last_audit['forecast_cost'],regret=strict.last_audit['regret'],score_loss=0,n_low=len(low),path='strict',flex_audit=dict(low_cutoff=min(low,default=None)))
                def front(*args,**kwargs):
                    points,guard=generate_candidates(*args,**kwargs)
                    assert points[0]['assignment']==plan
                    return points[:1],guard
                po._clinical=bind(clinical_decide,cost_candidate=anchor,generate_candidates=front)
                act=po.decide(rows,z,prev,M,ad,t,arr)
            assert set(act)==set(plan) and check_assignment(rows,z,prev,M,act)[4:]==f[4:]
            shifts+=sum(z[b]!=z[plan[i]] for i,b in act.items())
            for p,b in prev.items():
                if act[p]!=b:
                    repeat_at_entry+=int(moves[p]>0)
                    moves[p]+=1;max_hist=max(max_hist,moves[p])
            ad.update({i:t for i in act.keys()-prev.keys()})
            return act
        result=simulate(s,decide,M,4);m=validate(s,result)
        assert len(arr)==60 and m['repeat_moves']==repeat_at_entry and m['moves']==sum(moves.values())
        out.append(dict(**r,id=sid(r),method=method,shift=shifts,max_moves=max_hist,personal_histogram=dict(Counter(moves[i] for i in ad)),status=dict(stats),metrics=m))
    write(OUT/'roster'/(sid(r)+'.json'),out)
    return out
def run_one(r):
    f=OUT/'roster'/(sid(r)+'.json')
    return read(f) if f.exists() else one(r)
if __name__=='__main__':
    import sys
    paper_lock.verify()
    with ProcessPoolExecutor(int(sys.argv[1]),initializer=init) as ex:
        records=sum(ex.map(run_one,grid()[:48]),[])
    assert len(records)==192
    write(OUT/'roster.json',records);print('full roster verified',len(records),flush=True)
