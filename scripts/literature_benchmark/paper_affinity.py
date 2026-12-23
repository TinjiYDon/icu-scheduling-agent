"""Windows ctypes signature correction, optional process sampling outside locked episode.
The locked arm functions, data, stopwatch and aggregation stay unchanged.
"""
import ctypes as c,os,time,sys
from concurrent.futures import ProcessPoolExecutor,as_completed
if os.name=='nt':
    k=c.windll.kernel32
    k.GetCurrentProcess.restype=c.c_void_p
    k.SetProcessAffinityMask.argtypes=(c.c_void_p,c.c_size_t)
    k.OpenProcess.restype=c.c_void_p
    k.CloseHandle.argtypes=(c.c_void_p,)
import paper_certify
import paper_speed as ps
from paper_data import read,write,grid,OUT,sid
from certified_policy import bind
def sample(pid):
    class Memory(c.Structure):
        _fields_=[('size',c.c_ulong),('faults',c.c_ulong)]+[(f'field{i}',c.c_size_t) for i in range(8)]
    mem=Memory();mem.size=c.sizeof(mem)
    handles=[c.c_uint64() for _ in range(4)]
    h=c.c_void_p(k.OpenProcess(0x410,0,pid))
    assert h.value
    try:
        assert k.GetProcessTimes(h,*(c.byref(x) for x in handles))
        assert c.windll.psapi.GetProcessMemoryInfo(h,c.byref(mem),mem.size)
        return sum(x.value for x in handles[2:])/1e7,mem.field0,mem.field1
    finally:k.CloseHandle(h)
def monitored(s,pool,*args):
    pids=[os.getpid()]+(list(pool.executor._processes) if pool else [])
    assert len(pids)==(5 if pool else 1)
    before=[sample(i) for i in pids]
    x=ps.episode(s,pool,*args)
    after=[sample(i) for i in pids]
    x['resources']={'cpu_s':[b[0]-a[0] for a,b in zip(before,after)],'peak_working_set_bytes':[b[1] for b in after]}
    return x
def block(j,n,rows,mode):
    args={'episode':monitored}
    if mode=='cache':
        from paper_pathcheck import nocache
        args['chosen_arms']=nocache
    cpus=list(range(j*(32//n),(j+1)*(32//n)))
    if mode in ('factor','cache'):
        # The locked batch warms the parallel pool only. Give the two
        # serial-only diagnostics the same untimed development lead-in.
        import paper_run
        from paper_data import loadpool,scene
        assert k.SetProcessAffinityMask(k.GetCurrentProcess(),c.c_size_t(sum(1<<i for i in cpus)))
        ps.online.init()
        warm=scene(paper_run.dev()[1],loadpool('dev'))
        ps.episode(warm,None,0,nocache() if mode=='cache' else ps.chosen_arms())
    return bind(ps.batch,**args)(j,rows,mode,cpus)
def main(mode,n):
    # Main blocks each include a parent and four forecasting processes.
    # Keep the Windows footprint under 30 active processes for this batch.
    if mode=='speed' and n>6:n=6
    assert read(OUT/'cohorts.json')['C16']['complete']>=1155
    rows=[r for r in grid() if r['block']=='speed' and (mode=='speed' or r['seed']<=7304003)]
    if n:
        with ProcessPoolExecutor(n) as ex:
            # Interleave layouts and sizes across masks. Assignment uses only
            # bed count and layout, never observed results or runtime.
            order=sorted(rows,key=lambda r:(-r['beds'],r['layout'],r['seed']))
            buckets=[[] for _ in range(n)]
            for i,r in enumerate(order):
                b,j=divmod(i,n)
                buckets[j if b%2==0 else n-1-j].append(r)
            jobs=[ex.submit(block,j,n,buckets[j],mode) for j in range(n)]
            for f in as_completed(jobs):f.result()
    if mode!='cache':ps.summarize(mode,rows)
    else:
        from paper_stats import boot
        import numpy as np
        a=[]
        for r in rows:
            samples=[read(OUT/mode/(sid(r)+'_'+str(i)+'.json')) for i in range(3)]
            assert all(s['row']==r and len(s['records'])==60 for s in samples)
            assert len({tuple(y['identity'] for y in s['records']) for s in samples})==1
            a.append([np.median([s['times'][k] for s in samples]) for k in ('uncached','cached')])
        a=np.array(a).reshape(3,4,2).sum(axis=1)
        v=a[boot(3)].sum(axis=1);x,y=a.sum(axis=0)
        out=dict(uncached=x,cached=y,ratio=x/y,ci=np.quantile(v[:,0]/v[:,1],[.025,.975]).tolist())
        print(out);write(OUT/'cache_summary.json',out)
if __name__=='__main__':
    if sys.argv[1]=='test':print(sample(os.getpid()))
    else:main(sys.argv[1],int(sys.argv[2]))
