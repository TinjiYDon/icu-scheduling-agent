"""Smoke test private replay wiring on development data."""
from paper_affinity import *
import paper_run as pr,paper_pathcheck as pc
def verify():
    ps.online.init()
    r=pr.dev()[1];s=ps.scene(r,ps.loadpool('dev'))
    k.SetProcessAffinityMask(k.GetCurrentProcess(),c.c_size_t(15))
    with ps.ForecastPool(ps.DESIGN,ps.online.WAIT,4) as pool:
        list(ps.bench.run('warm',s,pool,0,6))
        a=monitored(s,pool,1)
    b=monitored(s,None,0,pc.nocache())
    d=monitored(s,None,0,ps.chosen_arms())
    assert all([v['identity'] for v in a['records']]==[v['identity'] for v in o['records']] for o in [b,d])
    print('warm, CPU, cache and factors smoke verified',a['resources'],flush=True)
    pc.compare(r)
if __name__=='__main__':
    with ProcessPoolExecutor(1) as e:e.submit(verify).result()
