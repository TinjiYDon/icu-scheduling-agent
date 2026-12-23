"""Three-ward counterexamples and exact exchange guards."""
import unittest
from collections import Counter
from itertools import permutations
from care_model import Config,choose,CARE
from pressure_exact import PressureGuardedPolicy
from stability_model import GuardConfig
from waiting_model_test import patient
from evaluation import check_assignment
def row(i,ward,score=1,stay=.98):
    return dict(patient(i,ward,score,0),clinical_cdf=[0.,1.-stay,1.-stay,1.-stay,1.-stay,1.])
def case():
    rows=[row('p','C',5),row('c','C',1),row('q','A',2),row('w','A',1)]
    return dict(rows=rows,z={0:'A',1:'B',2:'C'},prev={'p':0,'c':2},base={'p':1,'c':2,'q':0},
        ad={'p':0,'c':0},t=0,M=2,knots=[0,1,3,6,12,60],debt=Counter(),moves=Counter(),occ=Counter(lower=500,ordinary=500),
        charges=Counter(),guard=dict(locked_mismatch=2,minimum_mismatch=1,allowance=0,cumulative_limit=5),
        spent=0,cfg=Config(bridge='raw'))
class Cases(unittest.TestCase):
    def test_boundaries(self):
        a=case();x,b=choose(**a)
        self.assertEqual(x,{'p':0,'q':1,'c':2});self.assertEqual(b['kind'],'bridge')
        for change in [dict(cfg=Config()),dict(cfg=Config(bridge='strict')),dict(occ=Counter(ordinary=499,lower=500)),
                dict(occ=Counter(ordinary=500,lower=499)),dict(charges=Counter(ordinary=1)),dict(spent=5),
                dict(guard=dict(a['guard'],locked_mismatch=1)),dict(cfg=Config(bridge='safe'))]:
            self.assertEqual(choose(**(a|change))[0],a['base'])
        a['rows'][2]['initial_score']=5
        self.assertEqual(choose(**a)[0],a['base'])
    def test_repair(self):
        a=case();x,_=choose(**a)
        p=PressureGuardedPolicy(GuardConfig(regret_bp=100,instant_cap_bp=250),dict(A=1,B=1,C=1),'pressure_queue')
        y=p(a['rows'],a['z'],x,a['M'])
        self.assertEqual(sum(b!=y[i] for i,b in x.items()),2)
        z=p(a['rows'],a['z'],a['base'],a['M'])
        self.assertEqual(z,a['base'])
    def test_real_bed(self):
        a=case();a['z'][3]='A';a['prev']['p']=3
        a['rows'].append(row('m','A',5));a['base']['m']=3
        x,b=choose(**a)
        self.assertEqual(x['p'],3);self.assertEqual(x['m'],0)
        self.assertEqual(check_assignment(a['rows'],a['z'],a['prev'],a['M'],x)[5],0)
    def test_guard_and_release(self):
        a=case();a['cfg']=Config(bridge='safe');a['rows'][0]['clinical_cdf']=[0.,.95,.96,.99,1.,1.]
        self.assertEqual(choose(**a)[1]['kind'],'bridge')
        self.assertEqual(choose(**(a|{'t':59}))[1]['kind'],'none')
        a['rows'][0]['zone']='B'
        self.assertEqual(choose(**a)[0],a['base'])
    def test_history_and_promotion(self):
        a=case();a.update(prev={'p':1},ad={'p':0},base={'p':1,'q':0,'j':2},rows=[row('p','A',5,.4),row('q','A',2,.99),row('j','A',1,.1)],cfg=Config(reserve=True))
        self.assertEqual(choose(**a)[0],a['base'])
        a['debt']['p']=6
        self.assertEqual(choose(**a)[0]['j'],0)
        a['rows'][-1]['score']=6;a['cfg']=Config(promote=True)
        self.assertEqual(choose(**a)[1]['kind'],'none')  # too short to offset displaced exposure
        a['rows'][-1]=row('j','A',6,.98)
        self.assertEqual(choose(**a)[1]['kind'],'promote')
        a['charges']['ordinary']=1
        self.assertEqual(choose(**a)[0],a['base'])
if __name__=='__main__':unittest.main()
