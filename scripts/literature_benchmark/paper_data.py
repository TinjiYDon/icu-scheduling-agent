"""Single disjoint C16/C17 extraction, authenticated forecasts, common events."""
import csv,hashlib,json,zipfile,sys
from pathlib import Path
from collections import Counter
import numpy as np
import prepare_competition_cohort as last
import clinical_los_model as losmodel
from run_joint_online import DESIGN
from run_stability_benchmark import make_scenario
from evaluation import scenario_digest
ROOT=Path(__file__).resolve().parents[3]
OUT=ROOT/'output/icu_paper_run'
PLAN=ROOT/'output/icu_paper_design'
def read(p):return json.loads(p.read_bytes())
def sha(p):
    with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def js(x):
    if isinstance(x,np.generic):return x.item()
    if isinstance(x,set):return sorted(x)
    raise TypeError(type(x))
def write(p,x):
    p.parent.mkdir(parents=True,exist_ok=True)
    tmp=p.with_suffix(p.suffix+'.part')
    tmp.write_text(json.dumps(x,default=js,ensure_ascii=False,allow_nan=False),encoding='utf8')
    tmp.replace(p)
def grid():
    with (PLAN/'scenario_grid.csv').open(encoding='utf-8-sig') as f:
        return [dict(block=x['block'],pool=x['pool'],seed=int(x['seed']),beds=int(x['beds']),level=x['target_level'],layout=x['layout']) for x in csv.DictReader(f)]
def sid(r):return '{block}_{seed}_{beds}_{level}_{layout}'.format(**r)
def predict(name,profiles):
    model=losmodel.load_bundle()
    features=[dict(zone=p['zone'],scores=p['scores'][:1],features=p['features']) for p in profiles]
    k,a=model.predict_curves(features,mode='clinical');l,b=model.predict_curves(features,mode='score')
    assert np.array_equal(k,l)
    for x in [a,b]:
        assert x.shape==(len(profiles),len(k)) and np.isfinite(x).all() and (x[:,0]==0).all() and (x[:,-1]==1).all() and np.min(np.diff(x,axis=1))>=-1e-12
    pool=[dict(profile_id=p['profile_id'],zone=p['zone'],scores=p['scores'],residual_hours=p['residual_hours'],clinical_cdf=u.tolist(),score_cdf=v.tolist()) for p,u,v in zip(profiles,a.round(10),b.round(10))]
    write(OUT/(name+'.json'),dict(pool=pool,knots=k.tolist()))
def extract():
    los=last.los
    a,prior,payload=last.verify_sealed()
    exc,exclusion=los.base.excluded_subjects()
    assert a['exclusions']==exclusion and len(exc)==202 and a['candidate_rank_end']==44500
    with zipfile.ZipFile(los.base.ARCHIVE) as z:
        sources={k:los.base.member(z,'/'+v['member'].split('/',1)[1]) for k,v in a['source_members'].items()}
        assert {k:los.base.source_metadata(v) for k,v in sources.items()}==a['source_members']
        cnt=Counter()
        stays=los.base.choose_stays(z,sources['icustays'],exc,50500,cnt)
        assert len(stays)==50500 and sorted(stays)==list(stays) and not set(stays)&exc
        assert all(cnt[k]==v for k,v in a['selection_counts'].items() if k!='candidate_distinct_subjects')
        ids=list(stays);selected={u:stays[u] for u in ids[41500:]}
        demo=los.read_demographics(z,sources['patients'],sources['admissions'],selected)
        events,labs,ls=los.scan_measurements(z,sources['labevents'],selected)
        _,vit,vs=los.scan_measurements(z,sources['chartevents'],selected,vital=True)
    audit=dict(previous=prior,excluded=len(exc),frame=dict(cnt),lab_scan=ls,vital_scan=vs)
    used=set(ids[:41500])|exc
    for j,name in enumerate(['C15','C16','C17']):
        off=41500+3000*j
        sel={u:stays[u] for u in ids[off:off+3000]}
        assert not used&set(sel)
        profiles,subjects,st,cov=last.churn.reconstruct(sel,events,demo,labs,vit,exc,last.PREFIX if not j else name+'P',payload['metadata']['feature_keys'])
        assert not used&subjects and len(profiles)==len(subjects)
        if not j:assert profiles==payload['profiles']
        used.update(sel)
        if j:
            assert len(profiles)>=289
            predict(name,profiles)
            audit[name]=dict(ranks=[off+1,off+3000],complete=len(profiles),stats=st,overlap=0,checksum=sha(OUT/(name+'.json')))
        print(name,len(profiles),'verified',flush=True)
    audit.update(rebuilt_C15=True,verified=True)
    write(OUT/'cohorts.json',audit)
def loadpool(name):
    p=OUT/(name+'.json')
    if name=='C14':
        assert read(OUT/'cohorts.json')['C16']['complete']<1155
    elif name!='dev':
        assert sha(p)==read(OUT/'cohorts.json')[name]['checksum']
    return read(p)
def scene(r,data):
    pool=data['pool'];rows={p['profile_id']:p for p in pool}
    s=make_scenario(pool,DESIGN,seed=r['seed'],beds=r['beds'],level=r['level'],layout=r['layout'])
    s['los_knots']=data['knots']
    for v in s['patients'].values():
        p=rows[v['profile_id']]
        for k in ('clinical_cdf','score_cdf'):v[k]=p[k]
    assert len(set(p['profile_id'] for p in s['patients'].values()))==len(s['patients'])
    return s
if __name__=='__main__':
    if sys.argv[1]=='dev':
        predict('dev',read(ROOT/'output/icu_los_research/dev_profiles.json')['profiles'])
        print('development data verified')
    if sys.argv[1]=='extract':
        from paper_lock import verify
        verify()
        assert not (OUT/'cohorts.json').exists()
        extract()

