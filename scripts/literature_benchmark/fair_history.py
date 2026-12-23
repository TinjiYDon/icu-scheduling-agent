"""Exploration only, post-selection of the 6h ablation is disclosed. No new patients."""
from fair_gate import check_lock
from fair_run import D,pd,run,lines
import sys
if __name__=='__main__':
    check_lock();assert not pd.read(D/'gate.json')['admit']
    tag=sys.argv[1];assert tag in ('main','replication')
    rows=[r for r in pd.grid() if r['block']==tag]
    run(tag,rows,['full','short'],int(sys.argv[2]))
    check_lock()
