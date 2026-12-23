"""Additional adversarial timing for genuinely binding move constraints."""
from statistics import median
from time import perf_counter

from exact import evaluate
from pressure_exact import PressureGuardedPolicy as Grouped
from pressure_model import PressureGuardedPolicy as Reference
from run_pressure_confirmation import OUT, save
from stability_model import GuardConfig


def main():
    cases = []
    for n in (40,80,120,160):
        for waiting in (False,True):
            zones = {i:"A" if i%2==0 else "B" for i in range(n)}
            previous = {str(i):i for i in range(n)}
            rows = [dict(pid=str(i),rank=i,zone="B" if i%2==0 else "A",score=i%13,
                         W=1000+100*(i%13),remaining_est_steps=1+(i//2)%9) for i in range(n)]
            if waiting:
                rows.append(dict(pid="waiting",rank=n,zone="A",score=0,W=1000,remaining_est_steps=1))
            pressure = {"A":50,"B":300}
            max_moves = n//10
            config = GuardConfig(regret_bp=100)
            trials = []
            for rep in range(3):
                order = [("reference",Reference),("grouped",Grouped)]
                if rep%2:
                    order.reverse()
                trial = {}
                for name,cls in order:
                    policy = cls(config,pressure,"pressure_queue")
                    policy.total_occupied = 1000
                    start = perf_counter()
                    assignment = policy(rows,zones,previous,max_moves)
                    elapsed = perf_counter()-start
                    f = evaluate(rows,zones,assignment,previous)
                    trial[name] = dict(seconds=elapsed,objective=[f[i] for i in (0,1,4,5)],audit=policy.last_audit,
                                       path=getattr(policy,"last_stats",{}).get("path"))
                assert trial["reference"]["objective"]==trial["grouped"]["objective"] and trial["reference"]["audit"]==trial["grouped"]["audit"]
                assert "bounded" in trial["grouped"]["path"] and trial["grouped"]["audit"]["minimum_mismatch"]==n-max_moves
                trials.append(trial)
            a=1000*median(t["reference"]["seconds"] for t in trials)
            b=1000*median(t["grouped"]["seconds"] for t in trials)
            cases.append(dict(beds=n,visible_queue=waiting,max_moves=max_moves,path=trials[0]["grouped"]["path"],
                              original_ms=a,grouped_ms=b,speedup=a/b,results=trials))
    save(OUT/"exact_binding_timing.json",dict(status="passed",cases=cases,repetitions=3,
                                            scope="Synthetic all-incumbents mismatched in equally sized two zones; unrestricted optimum exceeds movement budget, with and without waiting. Current frozen pressure queue configuration."))
    for c in cases:
        print(c["beds"],c["visible_queue"],c["path"],round(c["original_ms"],3),round(c["grouped_ms"],3),round(c["speedup"],2))


if __name__=="__main__":
    main()
