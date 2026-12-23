"""Check full batch including JSON write and round trip on a development episode."""
from paper_affinity import *
from paper_run import dev
def test():
    r=dev()[1]
    cpus=list(range(4))
    ctx={'episode':monitored}
    def check(dest,x):
        write(OUT/'batch_smoke'/dest.name,x)
        obj=read(OUT/'batch_smoke'/dest.name)
        assert obj['cores']==cpus and len(obj['records'])==60
    ctx['write']=check
    bind(ps.batch,**ctx)(0,[r],'speed',cpus)
if __name__=='__main__':
    with ProcessPoolExecutor(1) as e:e.submit(test).result()
