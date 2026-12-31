"""Audit each success, even when execution fails after a solve.

The reference's SolveResult.is_optimal covers global and local optima
and a solved CNS. A solve in the list "wrong" is confirmed only here: the
reference left it open. That says nothing about the point, which can be
right. An interrupted integer incumbent is a weaker claim.
Keep that audit separate and never discard a preceding successful solve
when a later statement is unsupported.
"""

OPTIMA = {1, 2, 16}
FEASIBLE = OPTIMA | {8}
UNBOUNDED = {3, 18}
INFEASIBLE = {4, 5, 10, 19}


def audit(expected, observed):
    """Return one-based solve positions. None indicates unavailable evidence."""
    rust = observed.get("solves", ())
    if "failure" in expected or "solves" not in expected:
        return None
    if "failure" in observed or "solves" not in observed:
        return None
    python = expected["solves"]
    wrong, incumbents, stronger, negative = [], [], [], []
    for i, record in enumerate(rust):
        got = record["model_status"]
        if got not in FEASIBLE | UNBOUNDED | INFEASIBLE:
            continue
        ref = python[i] if i < len(python) else {}
        # An extra solve, including one reached on a different control-flow
        # path, has no corresponding confirmation from the reference.
        same = all(record.get(k) == ref.get(k) for k in ("model", "line", "type"))
        status = ref.get("model_status") if same else None
        if any(got in kind and status not in kind for kind in (UNBOUNDED, INFEASIBLE)):
            negative.append(i + 1)
        elif got in OPTIMA and status not in OPTIMA:
            wrong.append(i + 1)
        elif got == 8 and status not in FEASIBLE:
            incumbents.append(i + 1)
        elif got == 1 and status == 2:
            stronger.append(i + 1)
    return {
        "wrong": wrong,
        "incumbents": incumbents,
        "stronger": stronger,
        "negative": negative,
    }
