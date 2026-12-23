"""Freeze the two development finalists before replaying already-used C16/C17 pools."""
import datetime,json,sys
from pathlib import Path
from care_run import DEST,pd,verify
def files():
    paths=[Path(__file__).parent/p for p in ['care_model.py','care_diagnosis.py','care_test.py','care_flow.py',
         'care_flow_test.py','care_results.py','care_run.py','care_checks.py','care_lock.py']]
    paths += [DEST/p for p in ['dev.jsonl','second.jsonl','development.json','checks.json','筛选与验证约定.md','候选选择.md',
                               'diagnosis.json','pilot.jsonl','smoke2.jsonl']]
    paths += [pd.OUT/p for p in ['lock.json','C16.json','C17.json','main.jsonl','replication.jsonl','ablate.jsonl']]
    return {p.resolve().relative_to(pd.ROOT).as_posix():pd.sha(p) for p in paths}
def inspect():
    verify();a=pd.read(DEST/'replay_lock.json');assert files()==a['hashes']
    assert a['names'] and len(a['names'])<=2
    return a
def freeze(names):
    verify()
    assert 1<=len(names)<=2 and all(not (DEST/(p+'.jsonl')).exists() for p in ('main','replication'))
    d=pd.read(DEST/'development.json')
    assert len(d['summary'])==17 and all(v['n']==48 for v in d['summary'].values())
    assert all(n in d['summary'] for n in names)
    assert pd.read(DEST/'checks.json')['paired']==28
    with (DEST/'replay_lock.json').open('x',encoding='utf8') as f:
        json.dump(dict(time=datetime.datetime.now().astimezone().isoformat(),names=names,hashes=files(),
            type='Exploratory re-use of C16 and C17; same two-sided cluster intervals. No fresh cohort.',
            primary='risk_face_all',secondary=['pressure0','place300_dyn4']),f,indent=2)
    print('locked',inspect()['names'],flush=True)
def replay(block,n):
    from care_run import run
    names=inspect()['names'];assert block in ('main','replication')
    rows=[x for x in pd.grid() if x['block']==block]
    run(block,rows,names+(['pressure0'] if block=='replication' else []),n)
    inspect()
if __name__=='__main__':
    if sys.argv[1]=='freeze':freeze(sys.argv[2:])
    elif sys.argv[1]=='check':print(inspect()['names'])
    else:replay(sys.argv[1],int(sys.argv[2]))
