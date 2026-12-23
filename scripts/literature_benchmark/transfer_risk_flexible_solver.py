"""Score-stratified fixed-roster transfer-risk refinement for development."""
from collections import Counter

from ortools.sat.python import cp_model

from balanced_roster_solver import _groups
from clinical_los_policy import conditional_release
from evaluation import check_assignment
from exact import _assign_beds
from first_placement_solver import _shortage_terms
from transfer_risk_solver import RISK_SCALE, patient_class, values


def solve_transfer_risk(rows, zones, prev, anchor, M, projection, knots, admitted, tick,
                        deferrals, *, use_risk, credit=0, first_credit=0, max_deferrals=3,
                        release_threshold=.2, risk_threshold=.35):
    """Exchange first matches at equal-or-higher scores within ward and severity class.

    Ordinary credit is indivisible: it covers either one otherwise-unpaired
    incumbent return or one actual net loss of ordinary first placement.
    """
    if credit not in (0, 1) or first_credit not in (0, 1) or first_credit > credit:
        raise ValueError("At most one ordinary placement credit is available")
    if not 0 <= release_threshold <= 1 or not 0 <= risk_threshold <= 1:
        raise ValueError("Invalid release or risk probability threshold")

    check_assignment(rows, zones, prev, M, anchor)
    by_id = {row["pid"]: row for row in rows}
    groups = _groups(by_id)
    pref = {p: row["zone"] for p, row in by_id.items()}
    old = {p: zones[b] for p, b in prev.items()}
    base = {p: zones[b] for p, b in anchor.items()}
    classes = {p: patient_class(row) for p, row in by_id.items()}
    new = set(anchor) - set(prev)
    ref = values(rows, zones, prev, anchor, projection)
    originally_matched = {p for p in prev if old[p] == pref[p]}
    if any(anchor[p] != prev[p] for p in originally_matched):
        raise ValueError("Anchor must preserve previously matched incumbent beds")

    def fixed(status, eligible):
        return dict(assignment=anchor, reference=ref, result=ref, deferred=[], unpaired=[],
                    first_credit_used=0, status=status, eligible=eligible)

    risk_limit = RISK_SCALE * risk_threshold

    def short_stay(patient, ward):
        age = tick - admitted[patient] if patient in prev else 0
        release = float(conditional_release(
            knots, by_id[patient]["clinical_cdf"], age, [6])[0])
        return release >= release_threshold and projection["risk"][patient][ward] <= risk_limit

    eligible = {p for p in prev if old[p] != pref[p] and base[p] != old[p]
                and deferrals.get(p, 0) < max_deferrals}
    if not eligible and all(base[p] == pref[p] for p in new):
        return fixed("FIXED", 0)
    returns = {p for p in eligible if base[p] == pref[p]}
    short = {p for p in returns if credit and classes[p] == 0 and short_stay(p, old[p])}
    locks = {p: base[p] for p in prev if p not in eligible}
    patients = sorted(set(anchor) - locks.keys())
    caps = Counter(zones.values())
    caps.subtract(locks.values())
    wards = sorted(caps)
    if not patients or sum(cap > 0 for cap in caps.values()) <= 1:
        return fixed("FIXED", len(eligible))

    model = cp_model.CpModel()
    x = {(p, ward): model.new_bool_var("") if caps[ward] and
         (p in new or ward in (old[p], base[p])) else 0
         for p in patients for ward in wards}
    for p in patients:
        model.add(sum(x[p, ward] for ward in wards) == 1)
    for ward in wards:
        model.add(sum(x[p, ward] for p in patients) <= caps[ward])
    match = {p: int(locks[p] == pref[p]) if p in locks else x.get((p, pref[p]), 0)
             for p in anchor}
    moves = {p: int(locks[p] != old[p]) if p in locks else 1-x[p, old[p]]
             for p in prev}
    deferred = {p: x[p, old[p]] for p in eligible}

    # A credit for a deferred return must actually keep that incumbent in place.
    unpaired = {p: model.new_bool_var("") for p in sorted(short)}
    for p, variable in unpaired.items():
        model.add(variable <= deferred[p])

    # Attribute a first-placement credit to one identifiable, short-stay
    # ordinary newcomer. Its assigned destination must also satisfy the risk cap.
    loss_tokens = {}
    if first_credit:
        for p in sorted(new & groups["ordinary"]):
            if base[p] != pref[p]:
                continue
            destinations = [ward for ward in wards if ward != pref[p] and not isinstance(x[p, ward], int)
                            and short_stay(p, ward)]
            if not destinations:
                continue
            token = model.new_bool_var("")
            loss_tokens[p] = token
            model.add(token <= sum(x[p, ward] for ward in destinations))
    first_loss = sum(loss_tokens.values())
    extra = sum(unpaired.values()) + first_loss
    model.add(extra <= credit)
    ordinary_first = sum(match[p] for p in new & groups["ordinary"])
    model.add(ordinary_first >= ref["ordinary_first_matches"] - first_loss)
    model.add(ordinary_first <= ref["ordinary_first_matches"] - first_loss
              + len(new) * (1-first_loss))

    # Cumulative score cuts enforce a distinct equal-or-higher replacement
    # for each deferred return as well as for each displaced prior first match.
    # A loss token belongs to a single patient, ward and class across all cuts.
    keys = sorted({(pref[p], classes[p]) for p in new | returns})
    for ward, category in keys:
        incoming = [p for p in new if pref[p] == ward and classes[p] == category]
        ward_returns = [p for p in returns if pref[p] == ward and classes[p] == category]
        thresholds = sorted({by_id[p]["score"] for p in incoming + ward_returns})
        for threshold in thresholds:
            candidates = [p for p in incoming if by_id[p]["score"] >= threshold]
            saved = [p for p in ward_returns if by_id[p]["score"] >= threshold]
            gained = sum(match[p] - int(base[p] == ward) for p in candidates)
            paired = sum(deferred[p]-unpaired.get(p, 0) for p in saved)
            model.add(paired <= gained + sum(loss_tokens.get(p, 0) for p in candidates))

    for group, members in groups.items():
        model.add(sum(moves[p] for p in prev.keys() & members) <= ref[group+"_moves"])
        allowance = extra if group in ("ordinary", "lower") else 0
        model.add(sum(match[p] for p in anchor.keys() & members) >= ref[group+"_matches"]-allowance)
        model.add(sum(match[p] for p in new & members) >= ref[group+"_first_matches"]
                  -(first_loss if group in ("ordinary", "lower") else 0))

    r = sum(moves.values())
    d = len(anchor)-sum(match.values())
    model.add(d <= ref["D"]+extra)
    model.add(r <= ref["R"]-extra)
    risk = sum(projection["risk"][p][g]*v for (p, g), v in x.items())
    risk += sum(projection["risk"][p][g] for p, g in locks.items())
    first = sum(match[p] for p in new)
    first_high = sum(match[p] for p in new & groups["high"])
    shortage, _ = _shortage_terms(model, projection, pref, by_id.keys()-prev.keys(), groups["high"],
                                      locks, {p: 1 for p in anchor}, x, wards, patients)
    unit = len(anchor)+1
    if use_risk:
        primary = RISK_SCALE*r + risk + 1500*extra
    else:
        primary = r
    secondary = (((r*unit+d)*unit-first_high)*unit-first)
    # Optimize expected movement, then observed quality and prospective capacity.
    # Keep separate objective stages to avoid overflowing with mixed radices.
    stages = (primary, secondary, shortage, extra)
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
    targets = {p: ward for (p, ward), variable in x.items() if solver.value(variable)}
    plan = _assign_beds({**locks, **targets}, zones, prev)
    held = sorted(p for p in eligible if plan[p] == prev[p])
    spent = sorted(p for p, variable in unpaired.items() if solver.value(variable))
    displaced = [p for p, token in loss_tokens.items() if solver.value(token)]
    first_spent = len(displaced)
    spent_total = len(spent) + first_spent
    val = values(rows, zones, prev, plan, projection)
    check_assignment(rows, zones, prev, M, plan)
    if (set(plan) != set(anchor) or any(plan[p] != prev[p] for p in originally_matched)
            or any(plan[p] != prev[p] for p in prev if anchor[p] == prev[p])
            or set(spent)-set(held) or spent_total > credit):
        raise AssertionError("Transfer risk result violated roster, bed locks or credit")
    if first_spent and (val["ordinary_first_matches"] != ref["ordinary_first_matches"]-1
                        or any(zones[plan[p]] == pref[p] or not short_stay(p, zones[plan[p]])
                               for p in displaced)):
        raise AssertionError("First credit was not used for an eligible actual net first loss")
    if (val["D"] > ref["D"]+spent_total or val["R"] > ref["R"]-spent_total
            or any(val[g+"_moves"] > ref[g+"_moves"]
                   or val[g+"_first_matches"] < ref[g+"_first_matches"]-(first_spent if g in ("ordinary", "lower") else 0)
                   or val[g+"_matches"] < ref[g+"_matches"]-(spent_total if g in ("ordinary", "lower") else 0)
                   for g in groups)):
        raise AssertionError("Transfer risk result exceeded group limits")

    # Recompute the score-prefix safeguards from the actual lifted allocation.
    for ward, category in keys:
        incoming = [p for p in new if pref[p] == ward and classes[p] == category]
        ward_returns = [p for p in returns if pref[p] == ward and classes[p] == category]
        for threshold in {by_id[p]["score"] for p in incoming + ward_returns}:
            candidates = [p for p in incoming if by_id[p]["score"] >= threshold]
            gained = sum(int(zones[plan[p]] == ward) - int(base[p] == ward) for p in candidates)
            paired = sum(p in held and p not in spent for p in ward_returns
                         if by_id[p]["score"] >= threshold)
            if paired > gained + sum(p in displaced for p in candidates):
                raise AssertionError("Transfer risk result violated a ward/class score cutoff")

    def objective(result, used):
        secondary = (result["R"], result["D"], -result["high_first_matches"],
                     -result["first_matches"], result["shortage"])
        if use_risk:
            return (RISK_SCALE*result["R"]+result["risk"]+1500*used, *secondary, used)
        return (*secondary, used)

    if objective(val, spent_total) > objective(ref, 0):
        raise AssertionError("Transfer risk result worsened the exact objective")
    if objective(val, spent_total) == objective(ref, 0):
        return fixed("OPTIMAL", len(eligible))
    return dict(assignment=plan, reference=ref, result=val, deferred=held, unpaired=spent,
                first_credit_used=first_spent, status="OPTIMAL", eligible=len(eligible))
