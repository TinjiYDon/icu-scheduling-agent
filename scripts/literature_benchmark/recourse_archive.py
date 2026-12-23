"""Read authenticated, previously evaluated scenarios for model development."""
from collections import Counter
from hashlib import file_digest
import json
import mmap
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[3] / "output"
OUT = ROOT / "icu_coupled_recourse"
ARCHIVE = ROOT / "icu_transfer_risk_refinement" / "extension"
BASE = "place300_dyn4"


def sha(path):
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def load(path):
    return json.loads(path.read_bytes())


def archived(stage="confirmation", methods=(BASE,)):
    path = ARCHIVE / (stage + ".json")
    audit = load(ARCHIVE / (stage + "_validation.json"))
    if audit["status"] != "passed" or audit["result_sha256"] != sha(path):
        raise ValueError("unverified historical archive")
    with path.open("rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        start = mm.find(b'],"runs":[') + len(b'],"runs":[')
        records = json.loads(mm[:start-len(b',"runs":[')] + b'}')["scenarios"]
        ranges = [m.start() for m in re.finditer(br'\{"method":"[^"]+","metrics":', mm, 0)] 
        if len(ranges) != audit["trajectories"] or ranges[0] != start:
            raise ValueError("unexpected archive layout")
        ranges.append(mm.rfind(b'],"manifest":')+1)
        wanted = {}
        for a, b in zip(ranges, ranges[1:]):
            name = mm[a+11:mm.find(b'"', a+11)].decode()
            if name in methods:
                r = json.loads(mm[a:b-1])
                wanted[r["scenario"], name] = r
    for r in records:
        s = r["scenario"]
        s["zones"] = {int(b): g for b, g in s["zones"].items()}
        yield r["id"], s, {n: wanted[r["id"], n] for n in methods}


def decomposition(s, trace):
    zones = s["zones"]
    prev = s["initial"]
    patients = s["patients"]
    wrong = lambda p, b: zones[b] != patients[p]["zone"]
    c = Counter(initial=sum(wrong(p,b) for p,b in prev.items()))
    for step in trace:
        t, a = step["t"], step["assignment"]
        c["depart_wrong"] += sum(wrong(p, prev[p]) for p in step["departures"])
        c["new_wrong"] += sum(wrong(p, a[p]) for p in step["new"])
        for p in a.keys() & prev.keys():
            if a[p] == prev[p]:
                continue
            if not wrong(p,prev[p]) or zones[prev[p]] == zones[a[p]]:
                raise ValueError("matched incumbent moved or intra-ward change")
            k = "lateral" if wrong(p,a[p]) else "return"
            c[k] += 1
            c[k + "_high"] += int(patients[p]["scores"][min(6,t-patients[p]["arrival"])]>=4)
        c["end"] = sum(wrong(p,b) for p,b in a.items())
        if c["end"] + c["lateral"] + c["return"] != c["initial"] + c["new_wrong"] + c["lateral"] - c["depart_wrong"]:
            raise ValueError("inventory identity failed")
        prev = a
    return c


if __name__ == "__main__":
    for stage in ("confirmation","capacity_sensitivity"):
        counters = {}
        for sid,s,r in archived(stage):
            counts = counters.setdefault(s["level"], Counter())
            counts.update(decomposition(s,r[BASE]["trace"]))
        print(stage,counters)

