"""Independent scalar and seed-cluster verification, using only stored records."""
from pathlib import Path
import numpy as np
import hashlib,json,sys,math
from collections import defaultdict
BASE=Path(__file__).resolve().parents[3]
D=BASE/'output'/'icu_fair_window';OLD=D.parent/'icu_care_v2';P=D.parent/'icu_paper_run'
def read(p):return json.loads(p.read_bytes())
def rows(p):return [json.loads(s) for s in p.read_bytes().splitlines()]
def check(tag):
    packet=read(D/'lock.json')
    assert all(hashlib.sha256((BASE/k).read_bytes()).hexdigest()==v for k,v in packet['hashes'].items())
    x=rows(D/(tag+'.jsonl'));d=read(D/(tag+'.json'))
    orig=rows(OLD/(tag+'.jsonl'))
    if tag=='dev':orig+=rows(OLD/'second.jsonl')
    else:
        orig+=rows(P/(tag+'.jsonl'))
        if tag=='main':orig+=[a for a in rows(P/'ablate.jsonl') if a['method']=='pressure0']
    methods=d['summary'].keys()
    table=defaultdict(dict)
    for r in x+orig:
        name=r['method'];i=r['id']
        if name in methods:
            assert i not in table[name];table[name][i]=r
    n={'main':192,'replication':96,'dev':48}[tag]
    assert len(x)==(len(packet['arms']) if tag=='dev' else 2)*n
    assert all(len(t)==n for t in table.values())
    for a in x:
        m=a['metrics'];b=a['detail'];e=a['actions']
        assert m['moves']==b.get('all_return',0)+b.get('all_lateral',0)
        assert b.get('all_repeat',0)==m['repeat_moves'] and 2*b['all_occupied']==m['occupied_patient_h']
        assert math.isclose(m['matching_rate'],1-b.get('all_bad',0)/b['all_occupied'])
        for g,h in [('high','current_high'),('low','current_lower'),('protected','protected'),('ordinary','unprotected')]:
            assert math.isclose(m[h+'_matching_rate'],1-b.get(g+'_bad',0)/b[g+'_occupied'])
            assert math.isclose(m[h+'_move_rate'],1200*b.get(g+'_moves',0)/b[g+'_occupied'])
        assert not m['violations'] and not m['fallback_count'] and not e['queue_exceptions']
        assert e.get('confirmed',0)==e.get('changed',0)+e.get('rejected',0)
        assert e.get('changed',0)==sum(v for k,v in e.items() if k.startswith('action_'))
        assert e['regret']<=b['all_occupied']//100 and e['score_loss']<=e['ordinary']//4
        if a['method']=='full':
            assert all(v>=0 for k,v in e.items() if k.startswith('gain_') and k not in ('gain_back','gain_cross','gain_repeat'))
    for name,arm in table.items():
        assert set(arm)==set(table['full'])
        assert all(table['full'][i]['digest']==r['digest'] for i,r in arm.items())
        assert d['summary'][name]['moves']==sum(r['metrics']['moves'] for r in arm.values())
    m_count=0
    nseed=n//4
    rng=np.random.default_rng(7310001)
    freq=np.array([np.bincount(rr,minlength=nseed) for rr in rng.integers(0,nseed,(20000,nseed))])
    for target in (packet['arms'] if tag=='dev' else ['full','short']):
        for ref,info in d['pairs'][target].items():
            load=None;control=ref
            if ref not in table:
                load,control=ref.split('_',1)
                assert load in ('high','surge') and control in table
            for k,value in info['metrics'].items():
                byseed=defaultdict(list)
                for i,a in table[target].items():
                    if load and a['level']!=load:continue
                    def get(x):
                        m=x['metrics']
                        return 2400*m['moves']/m['occupied_patient_h'] if k=='moves_per_100_patient_days' else m[k]
                    byseed[a['seed']].append([get(a),get(table[control][i])])
                size=2 if load else 4
                assert len(byseed)==nseed and all(len(arr)==size for arr in byseed.values())
                data=np.array([np.array(byseed[j]).sum(axis=0)/size for j in sorted(byseed)])
                draws=freq@data/nseed
                ratio=(k.endswith('_move_rate') or k=='moves_per_100_patient_days') and min(draws[:,1])>0
                effect=lambda xy:xy[0]/xy[1] if ratio else xy[0]-xy[1]
                estimate=effect(data.mean(axis=0));samples=effect(draws.T)
                assert np.allclose([estimate,*np.percentile(samples,[2.5,97.5])],[value[j] for j in ('estimate','lower','upper')],rtol=0,atol=1e-9),(k,target,ref)
                l,u=np.percentile(samples,[2.5,97.5])
                if k=='moves_per_100_patient_days':passed=bool(ratio and u<1)
                else:
                    lim=packet['limits'][k]
                    if lim==1.05 and not ratio:passed=np.percentile(draws[:,0]-lim*draws[:,1],97.5)<=0
                    else:passed=u<=lim if lim>0 else l>=lim
                assert bool(passed)==value['passed'],(tag,target,ref,k)
                m_count+=1
    return dict(arms=len(table),new_runs=len(x),new_ticks=60*len(x),paired_checks=m_count)
def check_switch():
    d=read(D/'diagnosis.json');s=read(D/'dev.json')['summary']
    a=d['events'];assert len(a)==s['full']['actions']['changed']
    for k,field in [('R','all_moves'),('back','all_return'),('cross','all_lateral'),('repeat','all_repeat'),('Mhigh','high_moves'),('Mordinary','ordinary_moves'),('D','all_bad'),('Dhigh','high_bad')]:
        assert sum(e['to_end'][k] for e in a)==s['full']['detail'][field]-s['pressure0']['detail'][field]
        if 'gain_'+k in s['full']['actions']:assert sum(e['prediction6'].get(k,0) for e in a)==-s['full']['actions']['gain_'+k]
    return len(a)
if __name__=='__main__':
    summary={}
    for tag in sys.argv[1:]:
        summary[tag]=check_switch() if tag=='switch' else check(tag)
        print(tag,summary[tag],flush=True)
    (D/'verification.json').write_text(json.dumps(summary,indent=2),encoding='utf8')
