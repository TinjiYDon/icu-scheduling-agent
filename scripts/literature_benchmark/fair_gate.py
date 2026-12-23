"""Locked go/no-go rule. Existing 16 point thresholds for development only."""
from datetime import datetime
from pathlib import Path
import sys
from fair_run import D,OLD,pr,pd,inspect,lines,ARMS
import paper_stats as ps

def fingerprints():
    here=Path(__file__).parent
    files=[here/(x+'.py') for x in ('fair_test','fair_gate','fair_window','fair_run','fair_checks')]
    files+=[D/k for k in ('00_实验约定.md','pilot.jsonl','prefix.json')]
    files+=[OLD/k for k in ('replay_lock.json','dev.jsonl','second.jsonl','main.jsonl','replication.jsonl')]
    return {p.resolve().relative_to(pd.ROOT).as_posix():pd.sha(p) for p in files}
def check_lock():
    inspect();v=pd.read(D/'lock.json')
    assert v['hashes']==fingerprints() and tuple(v['arms'])==ARMS and v['limits']==ps.limits
def lock():
    inspect();a=pd.read(D/'prefix.json')
    assert a['control_matches']==8 and a['counts']['changed'] and not (D/'dev.jsonl').exists()
    with (D/'lock.json').open('x',encoding='utf8') as f:
        import json
        json.dump(dict(at=datetime.now().astimezone().isoformat(),arms=ARMS,limits=ps.limits,hashes=fingerprints(),main='full'),f,indent=2)
    check_lock();print('LOCKED',flush=True)

def point_fail(y,x):
    bad=[]
    for k,t in ps.limits.items():
        assert all(v['metrics'][k] is not None for v in [*y.values(),*x.values()])
        yy,xx=ps.avg(y,k),ps.avg(x,k)
        if (yy>t*xx if t==1.05 else yy-xx>t if t>0 else yy-xx<t):bad.append(k)
    return bad
def gate(data):
    check_lock()
    arm=ps.group(data)
    full=arm['full'];p=arm['pressure0'];r=arm[pr.RISK];seeds=sorted({x['seed'] for x in p.values()})
    expected={pd.sid(x) for x in pr.dev()}
    assert len(seeds)==12 and all(set(arm[k])==expected for k in (*ARMS,pr.MAIN,pr.RISK,'pressure0'))
    assert all(x['digest']==p[i]['digest'] for a in arm.values() for i,x in a.items())
    def rate_reduction(seed):
        return 100*(1-ps.avg({i:x for i,x in full.items() if x['seed']!=seed},ps.RATE)/ps.avg({i:x for i,x in p.items() if x['seed']!=seed},ps.RATE))
    def lateral(a):return sum(x['detail'].get('all_lateral',0) for x in a.values())
    gains=[rate_reduction(s) for s in seeds]
    fails={k:point_fail(full,a) for k,a in [('pressure0',p),(pr.RISK,r)]}
    criteria=dict(reduction=rate_reduction(None)>=1,less_lateral=lateral(full)<lateral(p),
                  high=ps.avg(full,'current_high_matching_rate')>=ps.avg(p,'current_high_matching_rate'),
                  protected=ps.avg(full,'protected_matching_rate')>=ps.avg(p,'protected_matching_rate'),
                  leave_one_out=min(gains)>0,points=not any(fails.values()))
    return dict(admit=all(criteria.values()),criteria=criteria,point_failures=fails,loo=gains,reduction=rate_reduction(None),lateral=[lateral(p),lateral(full)])
if __name__=='__main__':
    if sys.argv[1]=='freeze':lock()
    else:check_lock()
