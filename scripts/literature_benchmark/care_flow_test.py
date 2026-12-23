"""Oracle tests for fixed-slot routing."""
from itertools import permutations
from random import Random
import unittest
from care_flow import route,price,market
class Tests(unittest.TestCase):
    def test_order(self):
        z={'s':'B','l':'A'}
        F={i:'C' for i in z}
        def costs(home):
            return {(i,g):price([surv],[press],[home if i=='l' else 0],1)
                    for i,surv in [('s',.1),('l',.9)] for g,press in [('A',.8),('B',.2)]}
        p=costs(0)
        x,c=route(z,{},F,p)
        self.assertEqual(x,{'s':'A','l':'B'});self.assertEqual(c['saved'],480000)
        self.assertEqual(route(z,{},F,costs(.99))[0],z)
        self.assertEqual(route(z,{'l':'B'},F,p)[0],z)
        self.assertEqual(route(z,{},F,dict.fromkeys(p,7))[0],z)
    def test_brute(self):
        rng=Random(5301)
        for k in range(200):
            n=2+k%6;z={i:rng.choice('ABCD') for i in range(n)}
            diff=lambda i:rng.choice('ABCD'.replace(z[i],''))
            f={i:diff(i) for i in z};old={i:diff(i) for i in z if rng.random()<.55}
            C={(i,g):rng.randrange(5) for i in z for g in set(z.values())}
            options={a for a in permutations(z.values()) if all(a[i] not in (f[i],old.get(i)) for i in z)}
            val=lambda a:(sum(C[i,a[i]] for i in z),sum(a[i]!=z[i] for i in z))
            y,c=route(z,old,f,C)
            self.assertIn(tuple(y[i] for i in z),options)
            self.assertEqual(val(y),min(map(val,options)))
            self.assertEqual(c['feasible'],int(len(options)>1))
    def test_market(self):
        load,back=market(0,0,0);self.assertEqual((load,back),(0.,0.))
        self.assertGreater(market(2,0,1)[0],market(2,0,3)[0])
        self.assertLess(market(2,1,1)[1],market(2,1,4)[1])
if __name__=='__main__':unittest.main()
