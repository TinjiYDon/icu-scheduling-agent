"""Fixed-roster ward optimization with explicit expected subsequent transfers."""
from collections import Counter

from ortools.sat.python import cp_model

from balanced_roster_solver import _groups
from evaluation import check_assignment
from exact import _assign_beds
from first_placement_solver import _penalty, _shortage_terms
from clinical_los_policy import conditional_release


RISK_SCALE = 10000


def patient_class(row):
    return 2 if row["score"] >= 4 else int(row["initial_score"] >= 4)


def values(rows, zones, prev, plan, projection):
    by_id = {r["pid"]: r for r in rows}
    groups = _groups(by_id)
    moved = {p for p in prev if prev[p] != plan[p]}
    matched = {p for p, b in plan.items() if zones[b] == by_id[p]["zone"]}
    new = set(plan) - set(prev)
    risk = sum(projection["risk"][p][zones[b]] for p, b in plan.items())
    risk_by_group = {g + "_risk": sum(projection["risk"][p][zones[plan[p]]] for p in set(plan) & members)
                     for g, members in groups.items()}
    shortage = 0
    for j, weight in enumerate(projection["weights"]):
        occupied, pending, high = Counter(), Counter(), Counter()
        for p, b in plan.items():
            occupied[zones[b]] += projection["survival"][p][j]
        for p in by_id.keys() - plan.keys():
            g = by_id[p]["zone"]
            pending[g] += projection["queue_demand"][p][j]
            if p in groups["high"]:
                high[g] += projection["queue_demand"][p][j]
        for g, cap in projection["capacity"].items():
            net = occupied[g] - 1000 * cap
            shortage += weight * (3 * _penalty(net + high[g] + projection["arrival_high"][g][j])
                                  + _penalty(net + pending[g] + projection["arrival_total"][g][j]))
    return dict(R=len(moved), D=len(plan)-len(matched), risk=risk, shortage=shortage,
                first_matches=len(new & matched), **risk_by_group,
                **{g + "_matches": len(matched & members) for g, members in groups.items()},
                **{g + "_moves": len(moved & members) for g, members in groups.items()},
                **{g + "_first_matches": len(new & matched & members) for g, members in groups.items()})


def solve_transfer_risk(rows, zones, prev, anchor, M, projection, knots, admitted, tick,
                        deferrals, *, use_risk, credit=0, first_credit=0, max_deferrals=3):
    """Preserve the roster and group safeguards; defer only an anchor return.

    A paired deferral must be offset by an extra first match in the same ward
    and mutually exclusive severity class, with at least the deferred score.
    The optional ordinary credit covers one short-stay unpaired deferral.
    Every objective coefficient derives from information visible at tick.
    """
    check_assignment(rows, zones, prev, M, anchor)
    by_id = {r["pid"]: r for r in rows}
    groups = _groups(by_id)
    pref = {p: r["zone"] for p, r in by_id.items()}
    old = {p: zones[b] for p, b in prev.items()}
    base = {p: zones[b] for p, b in anchor.items()}
    new = set(anchor) - set(prev)
    classes = {p: patient_class(by_id[p]) for p in by_id}
    ref = values(rows, zones, prev, anchor, projection)
    keys = sorted({(pref[p], classes[p]) for p in new})
    eligible = set()
    returns = set()
    short = set()
    for p in prev:
        if old[p] == pref[p] or base[p] == old[p] or deferrals.get(p, 0) >= max_deferrals:
            continue
        if base[p] != pref[p]:
            eligible.add(p)
            continue
        alternatives = [q for q in new if pref[q] == pref[p] and classes[q] == classes[p]
                        and base[q] != pref[q] and by_id[q]["score"] >= by_id[p]["score"]]
        release = float(conditional_release(knots, by_id[p]["clinical_cdf"], tick-admitted[p], [6])[0])
        if (credit and classes[p] == 0 and release >= .5
                and projection["risk"][p][old[p]] <= RISK_SCALE//2):
            short.add(p)
        if alternatives or p in short:
            eligible.add(p)
            returns.add(p)
    if not eligible and (not new or ref["D"] == 0):
        return dict(assignment=anchor, reference=ref, result=ref, deferred=[], unpaired=[],
                    first_credit_used=0, status="FIXED", eligible=0)

    locks = {p: base[p] for p in prev if p not in eligible}
    locks.update({p: base[p] for p in new & groups["protected"] if base[p] == pref[p]})
    patients = sorted(set(anchor) - locks.keys())
    caps = Counter(zones.values())
    caps.subtract(locks.values())
    wards = sorted(caps)
    if not patients or sum(v > 0 for v in caps.values()) <= 1:
        return dict(assignment=anchor, reference=ref, result=ref, deferred=[], unpaired=[],
                    first_credit_used=0, status="FIXED", eligible=len(eligible))

    model = cp_model.CpModel()
    x = {(p, g): model.new_bool_var("") if caps[g] and (p in new or g in (old[p], base[p])) else 0
         for p in patients for g in wards}
    for p in patients:
        model.add(sum(x[p, g] for g in wards) == 1)
    for g in wards:
        model.add(sum(x[p, g] for p in patients) <= caps[g])
    match = {p: int(locks[p] == pref[p]) if p in locks else x[p, pref[p]] for p in anchor}
    moves = {p: int(locks[p] != old[p]) if p in locks else 1-x[p, old[p]] for p in prev}
    deferred = {p: x[p, old[p]] for p in eligible}
    unpaired = {p: model.new_bool_var("") for p in sorted(short)}
    for p, variable in unpaired.items():
        model.add(variable <= deferred[p])
    first_loss=model.new_bool_var("") if first_credit else 0
    extra = sum(unpaired.values())+first_loss
    model.add(extra <= credit)
    if first_credit:
        model.add(sum(match[p] for p in new & groups["ordinary"])
                  <= ref["ordinary_first_matches"]-1+(len(new)+1)*(1-first_loss))
    for ward, category in sorted(set(keys) | {(pref[p], classes[p]) for p in returns}):
        ward_returns = [p for p in returns if pref[p] == ward and classes[p] == category]
        if not ward_returns:
            continue
        incoming = [p for p in new if pref[p] == ward and classes[p] == category]
        for threshold in sorted({by_id[p]["score"] for p in ward_returns}):
            candidates = [p for p in incoming if by_id[p]["score"] >= threshold]
            saved = [p for p in ward_returns if by_id[p]["score"] >= threshold]
            model.add(sum(deferred[p]-unpaired.get(p, 0) for p in saved)
                      <= sum(match[p] - int(base[p] == ward) for p in candidates))
    if first_credit:
        for p in new & groups["ordinary"]:
            if base[p]!=pref[p]:continue
            release=float(conditional_release(knots,by_id[p]["clinical_cdf"],0,[6])[0])
            for g in wards:
                if g!=pref[p] and (release<.5 or projection["risk"][p][g]>RISK_SCALE//2):
                    model.add(x.get((p,g),0)+first_loss<=1)
    for g, members in groups.items():
        model.add(sum(moves[p] for p in prev.keys() & members) <= ref[g+"_moves"])
        allowance = extra if g in ("ordinary", "lower") else 0
        model.add(sum(match[p] for p in anchor.keys() & members) >= ref[g+"_matches"]-allowance)
        model.add(sum(match[p] for p in new & members) >= ref[g+"_first_matches"]
                  -(first_loss if g in ("ordinary","lower") else 0))
    r = sum(moves.values())
    d = len(anchor)-sum(match.values())
    model.add(d <= ref["D"]+extra)
    model.add(r <= ref["R"]-extra)
    risk = sum(projection["risk"][p][g]*v for (p, g), v in x.items())
    risk += sum(projection["risk"][p][g] for p, g in locks.items())
    first = sum(match[p] for p in new)
    first_high = sum(match[p] for p in new & groups["high"])
    shortage, upper = _shortage_terms(model, projection, pref, by_id.keys()-prev.keys(), groups["high"],
                                      locks, {p: 1 for p in anchor}, x, wards, patients)
    unit = len(anchor)+1
    if use_risk:
        primary = RISK_SCALE*r + risk + 1500*extra
    else:
        primary = r
    secondary = (((r*unit+d)*unit-first_high)*unit-first)
    # Optimize expected movement, then observed quality and prospective capacity.
    # Keep separate objective stages to avoid overflowing with mixed radices.
    stages = (primary, secondary, shortage, extra) if use_risk else (primary, secondary, shortage)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_time_in_seconds = 5
    for i, expr in enumerate(stages):
        model.minimize(expr)
        status = solver.solve(model)
        if status in (cp_model.UNKNOWN, cp_model.FEASIBLE):
            return dict(assignment=anchor, reference=ref, result=ref, deferred=[], unpaired=[],
                        first_credit_used=0, status="UNRESOLVED", eligible=len(eligible))
        if status != cp_model.OPTIMAL:
            raise AssertionError(f"Transfer-risk anchor is feasible but solver returned {solver.status_name(status)}")
        if i+1 < len(stages):
            model.add(expr == solver.value(expr))
    targets = {p: g for (p, g), v in x.items() if solver.value(v)}
    plan = _assign_beds({**locks, **targets}, zones, prev)
    held = sorted(p for p in eligible if plan[p] == prev[p])
    spent = sorted(p for p, v in unpaired.items() if solver.value(v))
    first_spent=solver.value(first_loss)
    spent_total=len(spent)+first_spent
    val = values(rows, zones, prev, plan, projection)
    check_assignment(rows, zones, prev, M, plan)
    if set(plan) != set(anchor) or set(spent)-set(held) or spent_total > credit:
        raise AssertionError("Transfer risk result lost roster or credit feasibility")
    if use_risk:
        objective = lambda v, e: (RISK_SCALE*v["R"]+v["risk"]+1500*e, v["R"], v["D"],
                                  -v["high_first_matches"], -v["first_matches"], v["shortage"], e)
    else:
        objective = lambda v, e: (v["R"], v["D"], -v["high_first_matches"], -v["first_matches"], v["shortage"])
    if objective(val, spent_total) > objective(ref, 0):
        raise AssertionError("Transfer risk result worsened the exact objective")
    if objective(val, spent_total) == objective(ref, 0):
        plan, val, held, spent, first_spent, spent_total = anchor, ref, [], [], 0, 0
    if (val["D"] > ref["D"]+spent_total or val["R"] > ref["R"]-spent_total
            or any(val[g+"_moves"] > ref[g+"_moves"] or val[g+"_first_matches"] < ref[g+"_first_matches"]-(first_spent if g in ("ordinary","lower") else 0)
                   or val[g+"_matches"] < ref[g+"_matches"]-(spent_total if g in ("ordinary", "lower") else 0)
                   for g in groups)):
        raise AssertionError("Transfer risk result exceeded group limits")
    return dict(assignment=plan, reference=ref, result=val, deferred=held, unpaired=spent,
                first_credit_used=first_spent, status="OPTIMAL", eligible=len(eligible))
