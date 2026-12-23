"""Same-scenario comparisons from stored and fresh trajectories."""
import sys,csv
from collections import Counter
from fair_gate import check_lock,gate,ps
from fair_run import D,OLD,pr,pd,lines,ARMS
P='pressure0';V=pr.MAIN;R=pr.RISK
def aggregate(tag):
    check_lock();dev=tag=='dev'
    current=lines(D/(tag+'.jsonl'));data=current.copy()
    if dev:
        data.extend(v for v in lines(OLD/'dev.jsonl') if v['method'] in (P,V,R,'promote'))
        data.extend(v for v in lines(OLD/'second.jsonl') if v['method']=='joint_route')
        answer=gate(data)
        small={x['id']:x for x in lines(D/'pilot.jsonl') if x['method']=='full'}
        assert all(x['plan_hash']==small[x['id']]['plan_hash'] for x in current if x['method']=='full' and x['id'] in small)
        pd.write(D/'gate.json',answer)
        print('gate',answer,flush=True)
        targets=list(ARMS);refs=[P,V,R,'joint_route']
    else:
        assert tag in ('main','replication')
        b=ps.load(tag);data.extend(x for x in b if x['method'] in (V,R,'exact_default','hifo','vanc','adp','oreilly'))
        data.extend(x for x in lines(OLD/(tag+'.jsonl')) if x['method'] in (P,'promote','joint_route'))
        if tag=='main':data.extend(x for x in ps.load('ablate') if x['method']==P)
        lookup=pd.read(OLD/('C16.json' if tag=='main' else 'C17.json'))['summary']
        targets=['full','short'];refs=[P,V,R,'joint_route','exact_default','vanc','hifo','adp','oreilly','promote']
        assert len(current)==(384 if tag=='main' else 192)
    by=ps.group(data);expected={pd.sid(r) for r in (pr.dev() if dev else pd.grid()) if r['block']==tag}
    assert all(set(a)==expected for a in by.values())
    summary={};pairs={}
    for name,arm in by.items():
        assert all(v['digest']==by[P][i]['digest'] for i,v in arm.items())
        assert all(not v['metrics']['violations'] and not v['metrics']['fallback_count'] for v in arm.values())
        a=Counter();d=Counter()
        for x in arm.values():a.update(x.get('actions',{}));d.update(x.get('detail',{}))
        if not dev and name not in targets and not d:d.update(lookup[name]['detail'])
        mean={k:ps.avg(arm,k) for k in ps.fields};moves=sum(v['metrics']['moves'] for v in arm.values())
        if d:assert d['all_moves']==d['all_lateral']+d['all_return']==moves
        control=by[P]
        delta=Counter('lower' if x['metrics']['moves']<control[i]['metrics']['moves'] else 'higher' if x['metrics']['moves']>control[i]['metrics']['moves'] else 'equal' for i,x in arm.items())
        summary[name]=dict(metrics=mean,detail=d,actions=a,n=len(arm),moves=moves,direction=delta,
                           touched=sum(x.get('actions',{}).get('changed',0)>0 for x in arm.values()))
    for k in targets:
        pairs[k]={r:ps.pair(by[k],by[r]) for r in refs}
        if k=='full':
            for load in ('high','surge'):
                subset=lambda d:{i:x for i,x in d.items() if x['level']==load}
                for r in [P,R]:pairs[k][load+'_'+r]=ps.pair(subset(by[k]),subset(by[r]))
        else:pairs[k]['full']=ps.pair(by[k],by['full'])
    pd.write(D/(tag+'.json'),dict(summary=summary,pairs=pairs))
    with (D/(tag+'_scenes.csv')).open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f);w.writerow(['scenario','seed','method','digest',*ps.fields,'back','lateral','changed'])
        for x in sorted(data,key=lambda r:(r['id'],r['method'])):
            w.writerow([x['id'],x['seed'],x['method'],x['digest'],*[x['metrics'][k] for k in ps.fields],
                        x.get('detail',{}).get('all_return'),x.get('detail',{}).get('all_lateral'),x.get('actions',{}).get('changed',0)])
    for k in [P,R,V,*targets]:
        s=summary[k];print(tag,k,s['moves'],round(s['metrics'][ps.RATE],5),s['detail'].get('all_lateral'),s['actions'].get('changed',0),flush=True)
if __name__=='__main__':aggregate(sys.argv[1])
