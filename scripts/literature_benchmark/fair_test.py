import unittest
from collections import Counter
from fair_window import period,rank,blocks,alternatives,valid,mark
from care_test import row

class Cases(unittest.TestCase):
    def test_movement_history(self):
        r=[row('a','A',5),row('b','A',1),row('w','A',1)]
        r[-1]['wait_steps']=6
        z={0:'A',1:'B',2:'C'}
        d=Counter(a=4,b=6);m=Counter(b=1)
        t=period(r,z,{'a':1,'b':0+2},{'a':0,'b':1},d,m)
        self.assertEqual((t['R'],t['back'],t['cross'],t['repeat']),(2,1,1,1))
        self.assertEqual((t['Mhigh'],t['Mordinary'],t['Dordinary'],t['tail'],t['F']),(1,1,1,1,7))
        self.assertEqual((m['a'],m['b'],d['a'],d['b']),(1,2,4,7))
    def test_price(self):
        a=Counter(R=2,cross=1);b=Counter(R=2,back=2)
        self.assertLess(rank(b,'full'),rank(a,'full'))
        self.assertEqual(rank(a,'one_price'),rank(b,'one_price'))
        self.assertLess(rank(Counter(R=1,cross=1,repeat=1),'full'),rank(b,'full'))
    def test_guards(self):
        ref=Counter(R=4,Mhigh=4,Mprot=4)
        for key in ('Mordinary','Mlow','Mhigh','Mprot','F','Fprot','tail','wait','wait_h','wait_initial','D','Dhigh','Dprot','Dlow','Dordinary'):
            alt=ref.copy();alt[key]+=1;alt['R']-=1
            self.assertTrue(blocks(alt,ref,'full'),key)
        self.assertFalse(blocks(Counter(R=3,Mordinary=1),ref,'no_fair'))
        self.assertFalse(blocks(Counter(R=3,F=3),ref,'no_debt'))
        self.assertFalse(blocks(ref,ref,'full'))
    def test_real_empty_slot(self):
        rows=[row('x','A',3),row('i','A',4)]
        z={0:'A',1:'B',2:'C'};p={'i':0};base={'i':0,'x':1}
        opts=alternatives(rows,z,p,base,Counter(),Counter(),{'A':1,'B':50,'C':10})
        self.assertIn({'i':0,'x':2},[a for _,a in opts])
    def test_return(self):
        rows=[row('x','A',3),row('y','A',3)]
        z={0:'A',1:'B',2:'B'};prev={'x':1,'y':2};base={'x':0,'y':2}
        opts=alternatives(rows,z,prev,base,Counter(y=6),Counter(),{})
        self.assertIn(('return',{'x':1,'y':0}),opts)
        rows[0]['initial_score']=4
        self.assertFalse(valid(rows,z,prev,base,{'x':1,'y':0}))
        self.assertFalse(any(k=='return' for k,_ in alternatives(rows,z,prev,base,Counter(y=6),Counter(),{})))
    def test_mark(self):
        rows=[row('x','A',5),row('y','A',3)]
        self.assertEqual(mark(rows,{0:'A',1:'B'},{'x':1},{'x':0,'y':1})['Mprot'],1)
        self.assertFalse(valid(rows,{0:'A',1:'B'},{'x':1},{'x':0,'y':1},{'x':1,'y':0}))
if __name__=='__main__':unittest.main()
