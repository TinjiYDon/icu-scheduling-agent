"""Matched aggregation using frozen study estimands and cluster intervals."""
import json,sys,csv,gzip
from collections import Counter
import paper_stats as ps
import paper_data as pd
from paper_run import MAIN,RISK,dev
from care_diagnosis import DEST,decompose
from paper_lock import verify
def read(tag):
    return [json.loads(x) for x in (DEST/(tag+'.jsonl')).read_bytes().splitlines()]
def summary(tag,labels):
    verify()
    rows=sum((read(k) for k in labels),[])
    block=rows[0]['block']
    assert {x['block'] for x in rows}=={block}
    expected=dev() if block=='dev' else [r for r in pd.grid() if r['block']==block]
    if block!='dev':
        from care_lock import inspect
        selected=set(inspect()['names'])
        if block=='replication':selected.add('pressure0')
        assert {x['method'] for x in rows}==selected
        names=[MAIN,RISK,'exact_default','hifo','vanc','adp','oreilly']
        rows.extend(x for x in ps.load(block) if x['method'] in names)
        if block=='main':
            rows.extend(x for x in ps.load('ablate') if x['method']=='pressure0')
            det={(x['method'],x['id']):x for x in pd.read(DEST/'diagnosis.json')['rows']}
            for x in rows:
                if (x['method'],x['id']) in det:
                    x['detail']={k:v for k,v in det[x['method'],x['id']].items() if k not in ('method','id')}
        elif block=='replication':
            pool=pd.loadpool('C17')
            for x in rows:
                if x['method'] not in (MAIN,RISK):continue
                s=pd.scene(x,pool)
                f=pd.OUT/'traces'/(x['id']+'_'+x['method']+'.gz')
                assert pd.sha(f)==x['trace']
                d=decompose(s,[q['a'] for q in json.loads(gzip.decompress(f.read_bytes()))])
                assert x['metrics']['moves']==d['all_moves'] and x['metrics']['current_high_moves']==d['high_moves']
                x['detail']=d
    arms=ps.group(rows);refs=['pressure0',MAIN,RISK]
    summary={};pairs={}
    for name,d in sorted(arms.items()):
        assert set(d)==set(map(pd.sid,expected)),(name,len(d))
        assert all(x['digest']==arms[RISK][i]['digest'] for i,x in d.items())
        assert all(x['metrics']['violations']==x['metrics']['fallback_count']==0 for x in d.values())
        mean={k:ps.avg(d,k) for k in ps.fields}
        detail=Counter();actions=Counter()
        for x in d.values():detail.update(x.get('detail',{}));actions.update(x.get('actions',{}))
        summary[name]=dict(mean=mean,detail=dict(detail),actions=dict(actions),
            moves=sum(x['metrics']['moves'] for x in d.values()),n=len(d),
            ties=sum(x.get('plan_hash','a')==arms['pressure0'][i].get('plan_hash','b') for i,x in d.items()) if block=='dev' else None)
        if name in ('exact_default','hifo','vanc','adp','oreilly'):continue
        print(name,' '.join(f'{mean[k]:.5f}' for k in [ps.RATE,ps.WAIT,'current_high_matching_rate','current_high_move_rate','current_lower_move_rate','low_p90_wait_h']),
              '|',*(detail[k] for k in ['all_moves','all_return','all_lateral','high_return','high_lateral']),
              '|',*(actions[k] for k in ['promote','reserve','bridge','queue_exceptions','removed1','double1','redistribute']),summary[name]['ties'],flush=True)
        if name not in (RISK,MAIN):
            pairs[name]={key:ps.pair(d,arms[key]) for key in refs if name!=key}
            if 'promote' in arms and name not in ('promote','pressure0'):
                pairs[name]['promote']=ps.pair(d,arms['promote'])
            if block!='dev':
                for level in ['high','surge']:
                    subset=lambda data:{i:x for i,x in data.items() if x['level']==level}
                    pairs[name][level]=ps.pair(subset(d),subset(arms[RISK]))
                for key in ('exact_default','hifo','adp','vanc','oreilly'):
                    pairs[name][key]=ps.pair(d,arms[key])
    pd.write(DEST/(tag+'.json'),dict(summary=summary,pairs=pairs))
    with (DEST/(tag+'_scenes.csv')).open('w',newline='',encoding='utf-8-sig') as f:
        w=csv.writer(f);w.writerow(['scenario','seed','method','digest',*ps.fields])
        for x in sorted(rows,key=lambda r:(r['id'],r['method'])):
            w.writerow([x['id'],x['seed'],x['method'],x['digest'],*[x['metrics'][k] for k in ps.fields]])
if __name__=='__main__':summary(sys.argv[1],sys.argv[2:])
