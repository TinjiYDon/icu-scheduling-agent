"""Uncompressed patient x ward CP-SAT checks for actual improve/placement problems."""
from paper_run import *
from paper_data import *
from ortools.sat.python import cp_model
import waiting_model,balanced_proactive_solver as final
from dual_waiting import improve
from certified_policy import bind
from dual_policy import clinical_decide
from exact import _assign_beds

def compare(rows,z,prev,ref,cost,ordinary,cutoff,cap,age,pressure,forecast,rmax,dmax,expected,case=None,leaf=False):
    start=time.perf_counter()
    m=cp_model.CpModel();wards=Counter(z.values())
    I=set(prev);pending=set(rows)-I;U=set(ordinary);K=ref.keys()&U;P=ref.keys()-U-I
    x={(i,g):m.new_bool_var('') for i in rows for g in wards}
    y={i:sum(x[i,g] for g in wards) for i in rows}
    for i in rows:
        if i in U:
            m.add(y[i]<=1)
            if rows[i]['score']<cutoff-int(cap>0):m.add(y[i]==0)
        else:m.add(y[i]==int(i in ref))
        if i in I and z[prev[i]]==rows[i]['zone']:m.add(x[i,z[prev[i]]]==1)
        for g in wards:m.add_hint(x[i,g],int(i in ref and z[ref[i]]==g))
    for g in wards:m.add(sum(x[i,g] for i in rows)<=wards[g])
    m.add(sum(y[i] for i in U)==len(K))
    for i in U:
        if rows[i]['wait_steps']>=age:
            m.add(sum(y[j] for j in pending if rows[j]['score']<rows[i]['score'])<=len(ref)*y[i])
    match={i:x.get((i,r['zone']),0) for i,r in rows.items()}
    moves={i:1-x[i,z[b]] for i,b in prev.items()}
    R=sum(moves.values());D=len(ref)-sum(match.values())
    m.add(R<=rmax);m.add(D<=dmax)
    price=sum(cost[i]*y[i] for i in pending);limit=sum(cost[i] for i in ref.keys()-I)
    total=sum(rows[i]['score']*y[i] for i in pending)
    loss=sum(rows[i]['score'] for i in ref.keys()-I)-total
    if case is None:
        m.add(price<limit);m.add(loss>=0);m.add(loss<=cap)
        H=sum((max(1,rows[i]['remaining_est_steps'])*(100+pressure.get(g,0)) if forecast else 0)*a for (i,g),a in x.items() if g!=rows[i]['zone'])
        objectives=[price,loss,R,D]+([] if leaf else [H])
    else:
        knots,ad,t,counts,dest=case;groups=final._groups(rows);prot=groups['protected']
        b,u,release,_=final._costs(rows,rows.keys(),z,prev,ref,knots,ad,t,counts,groups['high'])
        m.add(price<=limit+300);m.add(loss<=0)
        for i in ref.keys()&prot:
            if z[ref[i]]==rows[i]['zone']:m.add(match[i]==1)
        matches={}
        for g,ids in groups.items():
            m.add(sum(moves[i] for i in I&ids)<=sum(prev[i]!=ref[i] for i in I&ids))
            matches[g]=sum(match[i] for i in ids)
            m.add(matches[g]>=sum(z[ref[i]]==rows[i]['zone'] for i in ref.keys()&ids))
        F=sum((b[i]*(100+pressure.get(g,0))+final._pressure_cost(i,g,prot,release,dest))*a for (i,g),a in x.items() if rows[i]['zone']!=g)+sum(u[i]*moves[i] for i in I)
        objectives=[R,D,-matches['high'],-matches['protected'],F,price,-total]
    solver=cp_model.CpSolver();solver.parameters.num_search_workers=1
    solver.parameters.random_seed=0
    for j,expr in enumerate(objectives):
        solver.parameters.max_time_in_seconds=max(0.,60-time.perf_counter()+start)
        m.minimize(expr);status=solver.solve(m)
        if status==cp_model.INFEASIBLE:
            assert case is None and j==0 and ref==expected
            return dict(proved=True,stage=0,no_improvement=True,seconds=time.perf_counter()-start)
        if status!=cp_model.OPTIMAL:
            assert status in (cp_model.UNKNOWN,cp_model.FEASIBLE)
            return dict(proved=False,stage=j,status=solver.status_name(status),bound=solver.best_objective_bound,seconds=time.perf_counter()-start)
        m.add(expr==solver.value(expr))
    g={i:g for (i,g),a in x.items() if solver.value(a)}
    score=[solver.value(q) for q in objectives]
    if case is None:
        observed=[sum(cost[i] for i in expected.keys()-I),sum(rows[i]['score'] for i in ref.keys()-I)-sum(rows[i]['score'] for i in expected.keys()-I),sum(expected[i]!=prev[i] for i in I),sum(z[a]!=rows[i]['zone'] for i,a in expected.items())]
        if not leaf:observed.append(sum(max(1,rows[i]['remaining_est_steps'])*(100+pressure.get(z[a],0)) for i,a in expected.items() if z[a]!=rows[i]['zone']) if forecast else 0)
    else:
        observed=list(final.proactive_values(list(rows.values()),z,prev,expected,ref,pressure,knots,ad,t,counts,high_dest_pressure=dest)['objective'])
    assert observed==score,(observed,score)
    return dict(proved=True,stage=j+1,different_beds=_assign_beds(g,z,prev)!=expected,seconds=time.perf_counter()-start)

def check(r):
    data=loadpool(r['pool']);s=scene(r,data);z=s['zones'];M=s['move_budget']
    pol=policy_for(MAIN,s);out=[]
    orig=pol._final
    def finalcheck(rows,z,prev,clinical,risk,M,pr,knots,ad,t,counts,**kw):
        t0=time.perf_counter()
        result=orig(rows,z,prev,clinical,risk,M,pr,knots,ad,t,counts,**kw)
        spent=time.perf_counter()-t0
        if t%5==0:
            idx={r['pid']:r for r in rows}
            ordinary=idx.keys()-prev.keys()-final._groups(idx)['protected']
            cutoff=kw['cutoff'] or 0
            moves=sum(prev[i]!=risk[i] for i in prev);miss=sum(z[b]!=idx[i]['zone'] for i,b in risk.items())
            v=compare(idx,z,prev,risk,{i:r['waiting_cost'] for i,r in idx.items()},ordinary,cutoff,1,6,pr,True,moves,miss,result['assignment'],(knots,ad,t,counts,kw['high_dest_pressure']))
            out.append(dict(t=t,kind='placement',structured=spent,**v))
        return result
    pol._decide=bind(pol._decide,solve_proactive=finalcheck)
    ad=dict.fromkeys(s['initial'],0);arr=[];plan=s['initial']
    def hook(*args,terminal,counts):
        t0=time.perf_counter();result=improve(*args,terminal=terminal,counts=counts);spent=time.perf_counter()-t0
        kind='leaf' if terminal else 'wait'
        if t%5==0 and kind not in done and (not terminal or args[7]>0):
            done.add(kind)
            v=compare(*args[:-1],result,leaf=terminal)
            out.append(dict(t=t,kind=kind,structured=spent,**v))
        return result
    import dual_policy as dp
    saved=dp.improve;dp.improve=hook
    try:
        for t in range(60):
            done=set();old={i:b for i,b in plan.items() if ad[i]+s['patients'][i]['service_steps']>t}
            rows=state_rows(s,t,old,ad);visible_features(rows,s['patients'],DESIGN,ad,old,t);visible_los(rows,s['patients'])
            arr.append(sum(x['arrival']==t and x['pid'] not in old for x in rows))
            plan=pol.decide(rows,z,old,M,ad,t,arr);check_assignment(rows,z,old,M,plan)
            ad.update({i:t for i in plan.keys()-old.keys()})
    finally:dp.improve=saved
    write(OUT/'generic'/(sid(r)+'.json'),out)
    return len(out)
if __name__=='__main__':
    with ProcessPoolExecutor(int(sys.argv[1]),initializer=init) as ex:
        print(list(ex.map(check,[x for x in grid() if x['block']=='speed'][:12])),flush=True)

