"""Cover the rest of the original stochastic comparison, using exactly paper_run.stoch."""
import paper_stats as ps
from paper_run import *
import paper_lock
def supplement():
    want=[r for r in grid() if r['block'] in ('main','replication') and not (r['block']=='main' and r['seed']<=7301012)]
    return [(r,'stoch') for r in want]
if __name__=='__main__':
    import sys
    paper_lock.verify()
    if sys.argv[1]!='stats':run('stochastic',supplement(),int(sys.argv[1]))
    else:
        raw=ps.load('stochastic')+[x for x in ps.load('extra') if x['method']=='stoch']
        assert len(raw)==288
        totals={}
        for tag in ('main','replication'):
            data=ps.load(tag)+[x for x in raw if x['block']==tag]
            arms=ps.group(data)
            y=arms['stoch']
            assert len(y)==len(arms[MAIN])
            status=Counter()
            for x in y.values():status.update(x['metrics']['statuses'])
            pairs={m:ps.pair(arms[MAIN],arms[m]) for m in ['stoch','vanc','oreilly']}
            cur=0.
            for i,(p,m) in enumerate(sorted((t['metrics'][ps.RATE]['p'],m) for m,t in pairs.items())):
                cur=max(cur,min(1.,(3-i)*p));pairs[m]['holm']=cur
            totals[tag]=dict(comparisons=pairs,means={k:ps.avg(y,k) for k in ps.fields},status=dict(status),
                gap=ps.avg(y,'mean_gap'),fallback=sum(q['metrics']['inner_fallback'] for q in y.values()),count=len(y))
        write(OUT/'stochastic_summary.json',totals)
        print('stochastic',len(raw),'verified')
