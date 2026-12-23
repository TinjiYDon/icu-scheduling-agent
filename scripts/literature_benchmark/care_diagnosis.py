"""Descriptive decomposition of frozen C16 replays. No clinical data exported."""
from collections import Counter,defaultdict
import json,gzip
from paper_data import OUT,grid,scene,sid,loadpool,write
from paper_run import MAIN,RISK
from paper_stats import load
from evaluation import score_at,scenario_digest
from paper_lock import verify
DEST=OUT.parent/'icu_care_v2'
def decompose(s,plans):
    p=s['patients'];z=s['zones'];last=s['initial'];ad=dict.fromkeys(last,0)
    moves=Counter();age=Counter();tot=Counter()
    for t,a in enumerate(plans):
        prev={i:b for i,b in last.items() if t<ad[i]+p[i]['service_steps']}
        assert prev.keys()<=a.keys() and len(a)==len(set(a.values()))
        for i,b in a.items():
            h=score_at(p[i],t)>=4;new=i not in prev;mis=z[b]!=p[i]['zone']
            if new:ad[i]=t
            moved=not new and prev[i]!=b
            kind=None
            if moved:
                before=z[prev[i]]!=p[i]['zone']
                kind='return' if before and not mis else 'lateral' if before else 'loss' if mis else 'within'
            for g in ['all','high' if h else 'low','protected' if h or p[i]['scores'][0]>=4 else 'ordinary']:
                tot[g+'_occupied']+=1
                if new:tot[g+'_entries']+=1;tot[g+'_entry_bad']+=mis
                if mis:
                    tot[g+'_bad']+=1
                    source='initial' if p[i]['incumbent'] else 'first' if new else 'later'
                    tot[g+'_bad_'+source]+=1
                    tot[g+'_bad_after12h']+=int(age[i]>=6)
                if moved:
                    tot[g+'_'+kind]+=1;tot[g+'_moves']+=1
                    tot[g+'_repeat']+=int(moves[i]>0)
            if mis:age[i]+=1
            moves[i]+=int(moved)
        last=a
    return tot
def main():
    verify();data=loadpool('C16')
    raw=load('main')+load('ablate')
    table={(x['id'],x['method']):x for x in raw}
    totals=defaultdict(Counter);rows=[]
    for r in grid():
        if r['block']!='main':continue
        s=scene(r,data);key=sid(r)
        for name in (MAIN,RISK,'pressure0','abl_fixed','no_future','exact_default'):
            obj=table[key,name];m=obj['metrics']
            assert obj['digest']==scenario_digest(s)
            plans=[q['a'] for q in json.loads(gzip.decompress((OUT/'traces'/(key+'_'+name+'.gz')).read_bytes()))]
            assert len(plans)==60
            c=decompose(s,plans)
            assert c['all_moves']==m['moves'] and c['high_moves']==m['current_high_moves'] and c['all_repeat']==m['repeat_moves']
            assert c['all_bad']*2==m['mismatch_patient_h'] and c['high_occupied']==m['current_high_occupied']
            totals[name]+=c;rows.append(dict(id=key,method=name,**c))
    write(DEST/'diagnosis.json',dict(totals=totals,rows=rows))
    for name,c in totals.items():
        print(name,{k:c[k] for k in ['all_moves','all_return','all_lateral','all_loss','all_repeat','high_moves','high_return','high_lateral','high_bad','high_bad_initial','high_bad_first','high_bad_later','high_entries','high_bad_after12h','high_occupied','low_moves']},flush=True)
if __name__=='__main__':main()
