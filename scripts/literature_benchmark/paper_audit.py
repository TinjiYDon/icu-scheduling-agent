"""Rebuild the recorded trajectories from admission/departure clocks, no solver calls."""
from paper_data import *
from paper_run import BASE,MAIN
from paper_stats import load
from evaluation import evaluate_trace,state_rows,check_assignment,score_at
from analyze_equity_groups import group_metrics
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from run_stability_benchmark import pressure_for
from multistage_policy import visible_features
from pressure_exact import PressureGuardedPolicy
from stability_model import GuardConfig
import gzip
DATA={}
def audit(raw):
    r=raw[0]
    if r['pool'] not in DATA:DATA[r['pool']]=loadpool(r['pool'])
    s=scene(r,DATA[r['pool']]);z=s['zones'];patients=s['patients']
    assert len({row['digest'] for row in raw}|{scenario_digest(s)})==1
    out=[]
    for row in raw:
        name=row['method']
        f=OUT/'traces'/(row['id']+'_'+name+'.gz')
        runs=json.loads(gzip.decompress(f.read_bytes()))
        ad={i:0 for i in s['initial']};a=s['initial'];tr=[];observed=Counter();moved=Counter();bad=set();first={}
        strict=PressureGuardedPolicy(GuardConfig(regret_bp=100,instant_cap_bp=250),pressure_for(s,DESIGN),'pressure_queue')
        for t,v in enumerate(runs):
            departed=[i for i in a if ad[i]+patients[i]['service_steps']<=t]
            prev={i:b for i,b in a.items() if i not in departed}
            rows=state_rows(s,t,prev,ad)
            a=v['a'];new=a.keys()-prev.keys()
            obj=check_assignment(rows,z,prev,s['move_budget'],a)
            assert list(obj)==list(v['f'])
            visible_features(rows,patients,DESIGN,ad,prev,t)
            ref=strict(rows,z,prev,s['move_budget'])
            g=strict.last_audit
            pending={x['pid'] for x in rows if x['pid'] not in prev}
            protected={i for i in pending if max(patients[i]['scores'][0],score_at(patients[i],t))>=4}
            delta=len((ref.keys()^a.keys())&protected)
            observed['protected_divergence_ticks']+=int(delta>0)
            observed['protected_identity_changes']+=delta
            observed['mismatch_over_cap']+=int(obj[4]>g['mismatch_upper'])
            observed['extra_units']+=max(0,obj[4]-g['minimum_mismatch'])
            if name in BASE:
                strict.total_regret=observed['extra_units']
                assert not delta and obj[4]<=g['mismatch_upper'] and strict.total_regret<=g['cumulative_limit']
                loss=(g['priority_optimum']-obj[1])//100
                observed['loss']+=loss;observed['ordinary']+=len(new-protected)
                assert 0<=loss<=1 and observed['loss']<=observed['ordinary']//4
                if any(score_at(patients[i],t)>=4 for i in pending-new):assert not loss
                for i in pending-new-protected:
                    if t-patients[i]['arrival']>=6:
                        assert all(score_at(patients[i],t)<=score_at(patients[j],t) for j in new)
            else:
                # For non-budgeted methods, count exceedances against shadow pressure policy ledger.
                assert obj[1]==g['priority_optimum']
            for p in new:
                if z[a[p]]!=patients[p]['zone']:bad.add(p)
            for p,b in prev.items():
                if a[p]!=b:
                    moved[p]+=1
                    if p in bad:first.setdefault(p,t-ad[p])
            ad.update({i:t for i in new})
            tr.append(dict(t=t,assignment=a,new=sorted(new),departures=departed,runtime_seconds=v['s'],fallback=None,f=obj))
        m=evaluate_trace(s,tr,s['move_budget'],4);m.update(group_metrics(s,tr))
        for k in ['moves','mismatch_patient_h','occupied_patient_h','admitted_count','pending_at_end','weighted_wait_h_per_applicant','matching_rate','current_high_matching_rate','unprotected_move_rate']:
            assert m[k]==row['metrics'][k] or abs(m[k]-row['metrics'][k])<1e-9
        for h in (6,12):
            ids=[p for p in bad if ad[p]+h<60]
            observed[f'follow_{h}']=len(ids)
            observed[f'moved_{h}']=sum(first.get(p,100)>0 and first.get(p,100)<=h for p in ids)
        obs=[p for p,u in patients.items() if not u['incumbent'] and u['arrival']<=54]
        observed['restricted_12h_sum']=sum(2*min(6,ad.get(p,60)-patients[p]['arrival']) for p in obs)
        observed['restricted_12h_n']=len(obs)
        observed['records']=len(tr);observed['appointments']=len(ad)
        out.append(dict(id=row['id'],method=name,**observed))
    return out
if __name__=='__main__':
    from collections import defaultdict
    for tag in sys.argv[2:]:
        groups=defaultdict(list)
        for x in load(tag):groups[x['id']].append(x)
        with ProcessPoolExecutor(int(sys.argv[1])) as p:
            out=sum(p.map(audit,groups.values()),[])
        write(OUT/(tag+'_audit.json'),out)
        print(tag,len(out),sum(x['records'] for x in out),'verified',flush=True)

