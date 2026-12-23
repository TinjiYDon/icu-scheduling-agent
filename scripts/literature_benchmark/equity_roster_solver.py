"""Exact fixed-roster assignment with group guards against a same-state anchor.

The clinical anchor is itself the feasibility witness. Ward interchangeability
is required: a stay in the original ward always keeps the original bed.
The inequalities compare actions in this state, not trajectories that have
already diverged. All predictions are the frozen clinical release curves.
"""
from collections import Counter

from ortools.sat.python import cp_model

from churn_roster_solver import _costs
from evaluation import check_assignment
from exact import _assign_beds, _check_input


def _validate(high_penalty, lex_high, lower_match_slack=0, high_move_slack=0):
    if any(type(n) is not int or n < 0 for n in (high_penalty, lower_match_slack, high_move_slack)):
        raise ValueError("Penalties and slacks must be nonnegative integers")
    if type(lex_high) is not bool:
        raise ValueError("Expected a Boolean for lex_high")


def _groups(rows, roster):
    high = {p for p in roster if rows[p]["score"] >= 4}
    protected = high | {p for p in roster if rows[p].get("initial_score", 0) >= 4}
    return high, protected


def _values(assignment, zones, prev, pref, high, protected, burden, disruption,
            pressure, high_penalty, lex_high):
    matched = {p for p, b in assignment.items() if zones[b] == pref[p]}
    moved = {p for p, b in prev.items() if assignment[p] != b}
    exposure = sum(burden[p] * (100 + pressure.get(zones[b], 0))
                   for p, b in assignment.items() if p not in matched)
    exposure += sum(disruption[p] for p in moved)
    h, u = len(high & moved), len(protected & moved)
    objective = (h, u, exposure) if lex_high else (exposure + high_penalty*h,)
    return dict(R=len(moved), D=len(assignment)-len(matched), exposure=exposure,
                objective=objective, high_moves=h, protected_moves=u,
                high_matches=len(high & matched), protected_matches=len(protected & matched),
                ordinary_matches=len(matched-protected), ordinary_moves=len(moved-protected),
                lower_matches=len(matched-high), lower_moves=len(moved-high))


def equity_values(rows, zones, prev, assignment, pressure, knots, admitted, tick, move_counts,
                  *, high_penalty=0, lex_high=False):
    """Physical counts and objective. Lower = current <4, ordinary = both <4."""
    _validate(high_penalty, lex_high)
    by_id = {r["pid"]: r for r in rows}
    pref = {p: by_id[p]["zone"] for p in assignment}
    high, protected = _groups(by_id, assignment)
    burden, disruption = _costs(by_id, assignment, prev, knots, admitted, tick, move_counts)
    return _values(assignment, zones, prev, pref, high, protected, burden, disruption,
                   pressure, high_penalty, lex_high)


def solve_equity_roster(rows, zones, prev, default, M, pressure, knots, admitted, tick,
                        move_counts, *, match_mode="exact", move_mode="cap", high_penalty=0,
                        lex_high=False, lower_match_slack=0, high_move_slack=0):
    """Minimize H+penalty*current-high moves or lex(current moves, union moves, H).

    Always preserve the clinical roster, physical R,D, previously matched
    incumbents' beds and individual protected matches from the anchor. For
    current-high and the union with initially high, 'exact' fixes match counts,
    'bounded' permits up to lower_match_slack extra matches, 'free' does not
    cap them. Move mode 'cap' adds high_move_slack to both anchor move counts,
    while 'free' leaves only total R fixed. The caller owns any cross-period
    slack ledger. On objective equality return the unmodified anchor.
    """
    _validate(high_penalty, lex_high, lower_match_slack, high_move_slack)
    if match_mode not in ("exact", "bounded", "free") or move_mode not in ("cap", "free"):
        raise ValueError("Unknown group matching or movement mode")
    if isinstance(default.get("assignment"), dict):
        default = default["assignment"]
    _check_input(rows, zones, prev, M)
    check_assignment(rows, zones, prev, M, default)
    by_id = {r["pid"]: r for r in rows}
    pref = {p: by_id[p]["zone"] for p in default}
    old = {p: zones[b] for p, b in prev.items()}
    baseline = {p: zones[b] for p, b in default.items()}
    if any((old[p] == pref[p] or old[p] == baseline[p]) and default[p] != b
           for p, b in prev.items()):
        raise ValueError("Anchor moves a matched incumbent or swaps beds within a ward")
    high, protected = _groups(by_id, default)
    burden, disruption = _costs(by_id, default, prev, knots, admitted, tick, move_counts)
    if any(type(pressure.get(g, 0)) is not int or pressure.get(g, 0) < 0 for g in zones.values()):
        raise ValueError("Ward pressures must be nonnegative integers")

    def values(plan):
        return _values(plan, zones, prev, pref, high, protected, burden, disruption,
                       pressure, high_penalty, lex_high)

    anchor = values(default)
    match_limit = dict(exact=0, bounded=lower_match_slack, free=len(default))[match_mode]
    move_extra = high_move_slack if move_mode == "cap" else len(prev)
    high_cap = anchor["high_moves"] + move_extra
    union_cap = anchor["protected_moves"] + move_extra
    locked = {p: pref[p] for p in default if old.get(p) == pref[p]
              or (p in protected and baseline[p] == pref[p])}
    forced = {p for p in locked if p in old and old[p] != locked[p]}
    # If all remaining transfers in a group are forbidden, fix its incumbents.
    for p in prev.keys() - locked.keys():
        if (len(forced) == anchor["R"] or (p in high and len(forced & high) == high_cap)
                or (p in protected and len(forced & protected) == union_cap)):
            locked[p] = old[p]
    caps = Counter(zones.values())
    caps.subtract(locked.values())
    wards = sorted(g for g, n in caps.items() if n > 0)
    patients = sorted(default.keys()-locked.keys())
    # Given individual protection, fixing the union match count also fixes
    # the precise identities matched in each of its two component strata.
    options = {p: [g for g in wards if match_limit or p not in protected or g != pref[p]]
               for p in patients}
    if any(baseline[p] not in options[p] for p in patients) or any(n < 0 for n in caps.values()):
        raise AssertionError("Domain reduction excluded the anchor")
    if all(len(options[p]) == 1 for p in patients):
        return dict(**anchor, assignment=dict(default), solver="fixed", status="OPTIMAL", anchor=anchor)

    model = cp_model.CpModel()
    x = {(p, g): model.new_bool_var("") for p in patients for g in options[p]}
    for p in patients:
        model.add_exactly_one(x[p, g] for g in options[p])
    for g in wards:
        model.add(sum(x[p, g] for p in patients if (p, g) in x) <= caps[g])
    moves = {e: v for e, v in x.items() if e[0] in old and e[1] != old[e[0]]}
    missing = {e: v for e, v in x.items() if e[1] != pref[e[0]]}
    model.add(sum(moves.values()) == anchor["R"] - len(forced))
    model.add(sum(missing.values()) == anchor["D"] - sum(g != pref[p] for p, g in locked.items()))
    if move_mode == "cap":
        for group, cap in ((high, high_cap), (protected, union_cap)):
            model.add(sum(v for (p, g), v in moves.items() if p in group) <= cap-len(forced & group))
    if match_mode == "bounded" and match_limit:
        # Each additional protected match is a gain; none can be lost.
        # Hence this union bound also bounds the current-high gain.
        model.add(sum(v for (p, g), v in x.items() if p in protected and g == pref[p])
                  <= match_limit)
    exposure = {(p, g): (burden[p]*(100+pressure.get(g, 0)) if (p, g) in missing else 0)
                + (disruption[p] if (p, g) in moves else 0) for p, g in x}
    if lex_high:
        unit = 1 + sum(max(exposure[p, g] for g in options[p]) for p in patients)
        high_weight, union_weight = (anchor["R"]+1)*unit, unit
    else:
        high_weight, union_weight = high_penalty, 0
    costs = {e: h + (high_weight if e in moves and e[0] in high else 0)
             + (union_weight if e in moves and e[0] in protected else 0)
             for e, h in exposure.items()}
    if sum(costs.values()) >= 1 << 60:
        raise OverflowError("Equity roster objective too large")
    for (p, g), var in x.items():
        model.add_hint(var, int(baseline[p] == g))
    model.minimize(sum(costs[e]*v for e, v in x.items()))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.linearization_level = 2
    solver.parameters.max_time_in_seconds = 10
    status = solver.solve(model)
    if status != cp_model.OPTIMAL:
        raise RuntimeError(f"Uncertified equity assignment: {solver.status_name(status)}")
    selected = {p: g for (p, g), v in x.items() if solver.value(v)}
    plan = _assign_beds({**locked, **selected}, zones, prev)
    f = check_assignment(rows, zones, prev, M, plan)
    actual = values(plan)
    if (plan.keys() != default.keys() or (f[5], f[4]) != (anchor["R"], anchor["D"])
            or any(zones[plan[p]] != g for p, g in locked.items())
            or any(zones[plan[p]] == old[p] and plan[p] != prev[p] for p in prev)
            or actual["high_moves"] > high_cap or actual["protected_moves"] > union_cap
            or any(not 0 <= actual[k]-anchor[k] <= match_limit
                   for k in ("high_matches", "protected_matches"))
            or actual["objective"] > anchor["objective"]):
        raise AssertionError("Physical assignment violates the anchor certificate")
    if actual["objective"] == anchor["objective"]:
        plan, actual = dict(default), anchor
    return dict(**actual, assignment=plan, solver="equity_cp_sat", status="OPTIMAL", anchor=anchor)
