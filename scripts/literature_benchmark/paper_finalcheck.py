"""Independent aggregate checks and reproducible local manifest. No patient-level outputs."""
from pathlib import Path
import csv,hashlib,statistics,json,sys,re,math
from collections import Counter,defaultdict
from urllib.parse import unquote
from paper_data import OUT,grid,sid,sha,read,write
from paper_lock import verify,HERE
import numpy as np
def require_equal(a,b):
    assert math.isclose(a,b,rel_tol=1e-9,abs_tol=1e-10),(a,b)
def quality():
    expected={sid(r):r for r in grid() if r['block']!='speed'}
    raw=list(csv.DictReader((OUT/'paired_scenarios.csv').open(encoding='utf-8-sig')))
    assert len(raw)==len({(x['id'],x['method']) for x in raw})==4320
    assert len({x['id'] for x in raw})==len(expected)==576
    population={x['id']:x for x in read(OUT/'population.json')['rows']}
    counts=Counter();arms=defaultdict(list);means=defaultdict(dict)
    for x in raw:
        r=expected[x['id']];assert r['block']==x['block'] and r['seed']==int(x['seed'])
        assert x['digest']==population[x['id']]['digest']
        assert not float(x['violations']) and not float(x['fallback_count'])
        rate=2400*int(x['moves'])/float(x['occupied_patient_h'])
        require_equal(float(x['moves_per_100_patient_days']),rate)
        require_equal(float(x['matching_rate']),1-float(x['mismatch_patient_h'])/float(x['occupied_patient_h']))
        counts[x['id']]+=1;arms[x['block'],x['method']].append(x)
        if x['method'] in ('risk_face_all','place300_dyn4','exact_default','clinical_locked_48','exact_penalty'):
            assert int(x['regret'])==int(x['audit_extra_units']) and int(x['protected_divergence_ticks'])==int(x['mismatch_over_cap'])==0
    assert all(counts[k]==(10 if r['block'] in ('main','replication') else 5) for k,r in expected.items())
    for (tag,name),xs in arms.items():
        q=read(OUT/(tag+'_summary.json'))['all']
        for z in ['weighted_wait_h_per_applicant','matching_rate','current_high_matching_rate','moves_per_100_patient_days','admission_rate']:
            vals=[float(x[z]) for x in xs if x[z]!='']
            require_equal(q['means'][name][z],statistics.mean(vals))
        assert q['details'][name]['moves']==sum(int(x['moves']) for x in xs)
        means[tag][name]=q['means'][name]['moves_per_100_patient_days']
    result={}
    for tag,n in [('main',48),('replication',24)]:
        a=arms[tag,'risk_face_all'];b=arms[tag,'place300_dyn4']
        assert sum(int(x['regret']) for x in a)==(2452 if tag=='main' else 1211)
        if tag=='main':assert sum(int(x['regret']) for x in a if int(x['seed'])<=7301012)==651
        def clustered(xs):
            y=defaultdict(list)
            for x in xs:y[int(x['seed'])].append(float(x['moves_per_100_patient_days']))
            assert len(y)==n and all(len(u)==4 for u in y.values())
            return np.array([statistics.mean(y[s]) for s in sorted(y)])
        old,new=clustered(a),clustered(b)
        draw=np.random.default_rng(7310001).integers(0,n,size=(20000,n))
        v=new[draw].sum(axis=1)/old[draw].sum(axis=1)
        q=read(OUT/(tag+'_summary.json'))['all']['comparisons']['risk_face_all']
        assert not q['joint'] and not q['at_least_5']
        m=q['metrics']['moves_per_100_patient_days']
        for key,val in zip(['estimate','lower','upper'],[new.sum()/old.sum(),*np.percentile(v,[2.5,97.5])]):
            require_equal(m[key],val)
        result[tag]=[float(100*(1-m[z])) for z in ('estimate','upper','lower')]
    checkrows={'ablate':1152,'extra':1056,'limits':192,'stochastic':240}
    for tag,n in checkrows.items():
        xs=[json.loads(v) for v in (OUT/(tag+'.jsonl')).read_bytes().splitlines()]
        assert len(xs)==len(set((r['id'],r['method']) for r in xs))==n
        assert all(x['metrics']['violations']==x['metrics']['fallback_count']==0 for x in xs)
    for f,n in [('strict',192),('roster',192),('robust',576),('deadline_verified',480)]:
        a=read(OUT/(f+'.json'));assert len(a)==n
        if f!='strict':assert all(x['metrics']['violations']==x['metrics']['fallback_count']==0 for x in a)
        else:assert all(len(x['arms'])==4 for x in a)
        if f=='deadline_verified':assert sum(len(x['late']) for x in a)==90
    return dict(trajectories=len(raw),base_ticks=60*len(raw),reductions=result)
def timing():
    allrows=[r for r in grid() if r['block']=='speed']
    teams={'speed':['original','previous','single','parallel'],'factor':['neither','price','leaf','full'],'cache':['uncached','cached']}
    population={x['id']:x for x in read(OUT/'population.json')['rows']}
    ref={};out={}
    for block,keys in teams.items():
        take=allrows if block=='speed' else allrows[:12]
        vals=defaultdict(list)
        info=read(OUT/(block+'_summary.json'))
        for r in take:
            name=sid(r);q=[]
            for i in range(3):
                a=read(OUT/block/f'{name}_{i}.json')
                assert a['row']==r and a['rep']==i and a['digest']==population[name]['digest']
                assert [v['t'] for v in a['records']]==list(range(60))
                ids=tuple(v['identity'] for v in a['records'])
                assert ref.setdefault(name,ids)==ids
                totals=[math.fsum(v['wall'][key] for v in a['records']) for key in keys]
                for k,s in zip(keys,totals):require_equal(s,a['times'][k])
                assert all(s>0 for s in totals)
                q.append(totals)
            vals[r['seed']].append(np.median(q,axis=0))
        arr=np.array([np.sum(vals[z],axis=0) for z in sorted(vals)])
        sums=arr.sum(axis=0)
        for i,key in enumerate(keys):require_equal(sums[i],info[key] if block=='cache' else info['times'][key])
        bx=np.random.default_rng(7310001).integers(0,len(arr),size=(20000,len(arr)))
        total=arr[bx].sum(axis=1)
        for j,key in enumerate(keys[1:],1):
            x=info if block=='cache' else info['speed'][key]
            require_equal(sums[0]/sums[j],x['ratio'])
            for i,c in enumerate(np.percentile(total[:,0]/total[:,j],[2.5,97.5])):require_equal(c,x['ci'][i])
        out[block]=dict(rounds=3*len(take),ticks=180*len(take),sums=dict(zip(keys,sums)))
    assert len(list(csv.DictReader((OUT/'speed_pairs.csv').open(encoding='utf-8-sig'))))==144
    return out
def links():
    docs=[*OUT.glob('*.md'),*[OUT/f/'README.md' for f in ('adp','vanc','hifo')]]
    found=0
    for p in docs:
        body=p.read_text(encoding='utf8')
        for link in re.findall(r'\]\(([^)]*)\)',body):
            if link.startswith(('https://','http://','#')):continue
            target=p.parent/unquote(link.split('#')[0])
            assert target.exists(),(p.name,link)
            found+=1
    return len(docs),found
if __name__=='__main__':
    verify();q=quality();print('quality OK',q,flush=True)
    if 'quality' not in sys.argv:
        t=timing();print('timing OK',t,flush=True)
        l=links();print('links OK',l,flush=True)
        from bs4 import BeautifulSoup
        import base64
        brief=OUT/'ICU综合实验结果速览.html'
        ref=BeautifulSoup(brief.read_text(encoding='utf8'),'html.parser')
        assert len(ref.select('tbody tr'))==22 and len(ref.select('img'))==2
        for img,source in zip(ref.select('img'),('primary.png','speed.png')):
            assert base64.b64decode(img['src'].partition(',')[2])==(OUT/source).read_bytes()
        files=[*OUT.glob('*.md'),*OUT.glob('*_summary.json'),*OUT.glob('*.csv'),OUT/'primary.png',OUT/'speed.png',OUT/'lock.json',brief,*HERE.glob('paper_*.py')]
        for folder in ('adp','hifo','vanc'):files.append(OUT/folder/'README.md')
        write(OUT/'final_verification.json',dict(quality=q,timing=t,local_links=l,hashes={f.relative_to(OUT.parents[1]).as_posix():sha(f) for f in files}))

