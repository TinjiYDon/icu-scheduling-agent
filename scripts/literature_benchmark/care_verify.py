"""Independent reconstruction from JSONL, without importing any scheduler or metric module."""
from collections import Counter,defaultdict
from pathlib import Path
from hashlib import sha256
import csv,json,math
import numpy as np
D=Path(__file__).resolve().parents[3]/'output'/'icu_care_v2'
P=D.parent/'icu_paper_run'
def load(p):return json.loads(p.read_bytes())
def lines(p):return [json.loads(s) for s in p.read_bytes().splitlines()]
def test():
    packet=load(D/'replay_lock.json');assert all(sha256((D.parents[1]/k).read_bytes()).hexdigest()==v for k,v in packet['hashes'].items())
    final={};ref='risk_face_all';prior='place300_dyn4';base='pressure0'
    for cohort,block,N in [('C16','main',192),('C17','replication',96)]:
        summary=load(D/(cohort+'.json'))
        rows=lines(D/(block+'.jsonl'));stats=Counter()
        assert len(rows)==N*(2 if N==192 else 3)
        for x in rows:
            m=x['metrics'];d=x['detail'];a=x['actions'];fresh=x['method']!=base
            assert not m['fallback_count'] and not m['violations'] and not m['inner_fallback']
            assert d.get('all_moves',0)==m['moves']==d.get('all_return',0)+d.get('all_lateral',0)
            assert d.get('high_moves',0)+d.get('low_moves',0)==d.get('ordinary_moves',0)+d.get('protected_moves',0)==m['moves']
            assert d['all_occupied']*2==m['occupied_patient_h'] and d['all_bad']*2==m['mismatch_patient_h']
            assert math.isclose(1-d['all_bad']/d['all_occupied'],m['matching_rate'])
            for g,n in [('high','current_high'),('low','current_lower'),('ordinary','unprotected'),('protected','protected')]:
                assert math.isclose(1-d.get(g+'_bad',0)/d[g+'_occupied'],m[n+'_matching_rate'])
                assert math.isclose(1200*d.get(g+'_moves',0)/d[g+'_occupied'],m[n+'_move_rate'])
            if fresh:
                assert a.get('promote',0)+a['none']==60 and a.get('queue_exceptions',0)==0
                assert a.get('promote',0)<=min(d['ordinary_occupied'],d['low_occupied'])//500
                assert a.get('redistribute',0)<=a.get('feasible',0)<=a.get('distinct',0)<=a.get('two_or_more',0)
                assert a['regret']<=d['all_occupied']//100 and a['score_loss']==m['loss']
                stats['candidate_ticks']+=60;stats['promotions']+=a.get('promote',0);stats['routes']+=a.get('redistribute',0)
        rows.extend(x for x in lines(P/(block+'.jsonl')) if x['method'] in (ref,prior))
        if N==192:rows.extend(x for x in lines(P/'ablate.jsonl') if x['method']==base)
        arms=defaultdict(dict)
        for x in rows:
            a=arms[x['method']];assert x['id'] not in a;a[x['id']]=x
        assert len(arms)==5 and all(len(a)==N for a in arms.values())
        for k,arm in arms.items():
            assert all(arms[base][i]['digest']==x['digest'] for i,x in arm.items())
            assert summary['summary'][k]['moves']==sum(x['metrics']['moves'] for x in arm.values())
        for target in packet['names']:
            for control in [base,prior,ref]+(['promote'] if target=='joint_route' else []):
                pair=summary['pairs'][target][control]
                for key,recs in pair['metrics'].items():
                    clusters=defaultdict(list)
                    for i,x in arms[target].items():
                        y=arms[control][i]
                        def val(obs):
                            m=obs['metrics']
                            if key=='moves_per_100_patient_days':return m['moves']*2400/m['occupied_patient_h']
                            return m[key]
                        clusters[x['seed']].append((val(x),val(y)))
                    assert all(len(v)==4 for v in clusters.values())
                    A=np.array([np.array(clusters[s]).sum(axis=0)*.25 for s in sorted(clusters)])
                    n=len(A);rng=np.random.default_rng(7310001)
                    counts=np.array([np.bincount(v,minlength=n) for v in rng.integers(n,size=(20000,n))])
                    sample=counts@A/n
                    ratio=key.endswith('_move_rate') or key=='moves_per_100_patient_days'
                    values=sample[:,0]/sample[:,1] if ratio else sample[:,0]-sample[:,1]
                    center=A[:,0].mean()/A[:,1].mean() if ratio else (A[:,0]-A[:,1]).mean()
                    assert np.allclose([center,*np.percentile(values,[2.5,97.5])],[recs[k] for k in ('estimate','lower','upper')],atol=1e-10,rtol=0)
                    stats['estimates_and_intervals']+=1
        assert len(list(csv.DictReader((D/(cohort+'_scenes.csv')).open(encoding='utf-8-sig'))))==N*10
        final[cohort]=dict(stats);print(cohort,dict(stats),flush=True)
    (D/'independent_check.json').write_text(json.dumps(final,indent=2),encoding='utf8')
if __name__=='__main__':test()
