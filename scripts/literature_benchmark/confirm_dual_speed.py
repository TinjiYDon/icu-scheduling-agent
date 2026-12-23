"""Fresh event seeds, 320 beds only. Original versus one-process dual solver."""
import csv
import json
from benchmark_dual_speed import OUT
from certified_policy import bind
from dual_policy import DualPolicy
import benchmark_certified_speed as b


def main():
    b.online.init()
    folder = OUT/"confirmation"
    folder.mkdir(exist_ok=False,parents=True)
    meta = json.loads((OUT/"rolling"/"summary.json").read_text(encoding="utf-8"))
    for name,h in meta["files"].items():
        if b.sha(b.HERE/(name+".py"))!=h:
            raise AssertionError("Changed source "+name)
    execute = bind(b.episode,CertifiedPolicy=DualPolicy)
    execute("warm",b.stress(40,10,"equal"),steps=6)
    result = dict(source=b.sha(b.HERE/"confirm_dual_speed.py"),cases={})
    rows = []
    for j,layout in enumerate(("equal","proportional")):
        seed = 24007732+j
        sid = f"new-320-{seed}"
        s = b.stress(320,seed,layout)
        record = execute(sid,s,reverse=j)
        rows.extend(record)
        result["cases"][sid] = dict(seed=seed,layout=layout,sha256=b.scenario_digest(s),**b.report(record))
        print(sid,b.report(record),flush=True)
        with (folder/"paired.csv").open("w",encoding="utf-8",newline="") as stream:
            fields = list(dict.fromkeys(k for r in rows for k in r))
            writer = csv.DictWriter(stream,fieldnames=fields,restval=0)
            writer.writeheader()
            writer.writerows(rows)
        result["aggregate"] = b.report(rows)
        (folder/"summary.json").write_text(json.dumps(result,indent=2),encoding="utf-8")


if __name__=="__main__":
    main()

