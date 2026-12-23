"""Only for speed, path and solver-equality replays; NEVER for quality/deadline arms.
Permit the same single-worker search to finish beyond its diagnostic timeout.
"""
import os,sys
from ortools.sat.python import cp_model
from pathlib import Path
from collections import Counter
original=cp_model.CpSolver.solve
records=Counter()
def finish(self,*args,**kwargs):
    source=Path(sys._getframe(1).f_code.co_filename).name
    if source=='paper_generic.py':
        return original(self,*args,**kwargs)
    t=self.parameters.max_time_in_seconds
    self.parameters.max_time_in_seconds=float('inf')
    try:
        status=original(self,*args,**kwargs)
        assert status in (cp_model.OPTIMAL,cp_model.INFEASIBLE),(source,status)
        if self.wall_time>t:
            records[source]+=1
            print('EXTENDED',os.getpid(),source,round(self.wall_time,2),self.status_name(status),flush=True)
        return status
    finally:self.parameters.max_time_in_seconds=t
cp_model.CpSolver.solve=finish

def repeat(r):
    from paper_data import OUT,sid,read
    from paper_generic import check
    f=OUT/'generic'/(sid(r)+'.json')
    return len(read(f)) if f.exists() else check(r)
if __name__=='__main__':
    from paper_data import grid
    from paper_run import init
    from concurrent.futures import ProcessPoolExecutor
    from paper_lock import verify
    verify();rows=[r for r in grid() if r['block']=='speed']
    with ProcessPoolExecutor(int(sys.argv[1]),initializer=init) as ex:
        print(list(ex.map(repeat,rows[:12])),flush=True)
        import paper_pathcheck
        list(ex.map(paper_pathcheck.compare,rows[:8]))
