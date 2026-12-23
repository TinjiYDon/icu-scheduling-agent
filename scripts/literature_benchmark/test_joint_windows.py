"""Tiny, hand-checkable cases. No access to the medical datasets is needed."""
import unittest
from joint_window_model import solve,ARMS
from run_joint_windows import materialize
from joint_window_policy import opportunities,recall


def request(i,ward,*,incumbent=False,arrival=0,score=1,duration=4):
    return dict(rank=i,zone=ward,scores=[score],incumbent=incumbent,arrival=arrival,
                service_steps=duration,estimate=2)


def case(exchange=True,score=1,arrival=0):
    patients={"p":request(1,"A",score=score),"q":request(2,"B",arrival=arrival)}
    start={}
    if exchange:
        patients["v"]=request(0,"A",incumbent=True,duration=1)
        start["v"]=1
    s=dict(horizon=3,zones={1:"A",2:"B"},initial=start,patients=patients,move_budget=1)
    trace=materialize(s,[dict(p=2,**start),dict(p=1,q=2),dict(p=1,q=2)])
    return s,trace


class TestJoint(unittest.TestCase):
    def test_remove_one_move_between_two_nonpreferred_wards(self):
        patients={"p":request(1,"A"),"q":request(2,"B",arrival=1),
                  "v":request(0,"A",incumbent=True,duration=2)}
        s=dict(horizon=3,zones={1:"A",2:"B",3:"C"},initial={"v":1},patients=patients,move_budget=1)
        trace=materialize(s,[dict(v=1,p=2),dict(v=1,p=3,q=2),dict(p=1,q=2)])
        r=solve(s,trace,ARMS["fixed"],fair=True)
        self.assertEqual((r["moves"],r["extra"]),(1,0))
        self.assertEqual([v["p"] for v in r["assignments"]],[3,3,1])

    def test_exchange(self):
        s,trace=case()
        for name,cfg in ARMS.items():
            result=solve(s,trace,cfg,fair=True)
            self.assertEqual(result["cost"],result["cost_bound"])
            self.assertEqual(result["moves"],int(name!="joint_first"))
            if name=="joint_first":
                self.assertEqual(result["exchanges"],[("p","q")])
                self.assertEqual(result["assignments"][0],dict(v=1,q=2))

    def test_better_first_ward(self):
        s,trace=case(exchange=False,arrival=1)
        for name,cfg in ARMS.items():
            result=solve(s,trace,cfg,fair=True)
            self.assertEqual(result["moves"],int(not cfg.first_gain))
            self.assertEqual(result["exchanges"],[])

    def test_ineligible(self):
        for params in (dict(score=2),dict(score=4),dict(arrival=1)):
            s,trace=case(**params)
            r=solve(s,trace,ARMS["joint_first"],fair=True)
            self.assertEqual((r["pairs"],r["moves"]),(0,1))

    def test_local_action_and_recall(self):
        z={1:"A",2:"B"}
        def row(p,ward,grade,age=1):
            return dict(pid=p,zone=ward,score=grade,initial_score=grade,wait_steps=age,waiting_cost=0)
        rows=[row("p","A",1),row("q","B",1),row("v","A",4)]
        before={"v":1}
        ref={"v":1,"p":2}
        options=list(opportunities(rows,z,before,ref,set()))
        self.assertEqual([c.plan for c in options],[dict(v=1,q=2)])
        rows[1]["initial_score"]=4
        self.assertFalse(list(opportunities(rows,z,before,ref,set())))
        by={r["pid"]:r for r in rows+[row("k","A",1)]}
        plan={"q":2,"k":1}
        self.assertEqual(recall(by,z,{"q":2},plan,"p"),({"q":2,"p":1},"k"))
        by["k"]["wait_steps"]=6
        self.assertEqual(recall(by,z,{"q":2},plan,"p"),(plan,None))


if __name__=="__main__":
    unittest.main()

