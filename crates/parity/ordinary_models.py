"""Ordinary nonlinear models with computed data, solved by both engines.

A stricter check must not cost an ordinary model its verdict. Every seed
builds a small economic program whose coefficients are shares, growth
factors and changes of units, so that they carry the usual rounding.
The run fails if a verdict of the reference is missing or contradicted.

    python crates/parity/ordinary_models.py --bin target/release/ogrun
"""

import argparse
import json
import random
import subprocess
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

COUNT = 100  # seeds of each kind
# Statuses that state something about the model. The others withhold it.
VERDICTS = {1, 2, 3, 4, 5, 8, 10, 16}
# "kind.seed": why the reference states too much there
REASONS = {}


class Data:
    """Computed data of one program: n goods, shares, costs and a unit."""

    def __init__(self, r):
        self.r = r
        self.n = r.randint(2, 6)
        self.unit = 10.0 ** r.randint(-2, 4)

    def values(self, low, high, digits=2):
        return ", ".join(
            f"i{k + 1} {self.r.uniform(low, high):.{digits}f}" for k in range(self.n)
        )

    def number(self, low, high):
        return f"{self.r.uniform(low, high):.3f}"

    def head(self):
        return f"""Set i /i1*i{self.n}/; Alias (i, j);
Scalar unit /{self.unit!r}/, growth; growth = (1 + {self.number(0, 9)}/100)**{self.r.randint(1, 9)};
Parameter raw(i) /{self.values(1, 90)}/, share(i), p(i) /{self.values(0.2, 9)}/, c(i);
share(i) = raw(i)/sum(j, raw(j)); c(i) = growth*p(i)/3;
"""


def nlp(d):
    r = d.r
    income = "Scalar income; income = growth*unit*sum(i, raw(i));\n"
    bounds = "x.lo(i) = 1e-3*unit; x.l(i) = unit; "
    shape = r.randrange(5)
    if shape == 0:  # demand of a household
        body = """Equations o, budget; o.. z =e= sum(i, share(i)*log(x(i)));
budget.. sum(i, c(i)*x(i)) =l= income;"""
        sense = "max"
    elif shape == 1:  # least cost of a composite good
        body = f"""Scalar rho; rho = 1 - 1/{d.number(0.3, 0.9)};
Equations o, make; o.. z =e= sum(i, c(i)*x(i));
make.. sum(i, share(i)*(x(i)/unit)**rho)**(1/rho) =g= growth;"""
        sense = "min"
    elif shape == 2:  # least cost of a product with constant shares
        body = """Equations o, make; o.. z =e= sum(i, c(i)*x(i));
make.. prod(i, (x(i)/unit)**share(i)) =g= growth;"""
        sense = "min"
    elif shape == 3:  # utility of a composite, defined in steps
        body = """Variable u; u.lo = 1e-4; u.l = 1;
Equations o, mix, budget; o.. z =e= 100*log(u) + 1e3;
mix.. u =e= sum(i, share(i)*sqrt(x(i)/unit)); budget.. sum(i, c(i)*x(i)) =e= income;"""
        sense = "max"
    else:  # table balancing by entropy
        body = f"""Equations o, total; o.. z =e= sum(i, x(i)*log(x(i)/(raw(i)*unit)) - x(i));
total.. sum(i, x(i)) =e= {d.number(0.7, 1.4)}*unit*sum(i, raw(i));"""
        sense = "min"
        bounds += "x.l(i) = raw(i)*unit; "
    return income, f"Positive Variables x(i); {bounds}\n{body}", sense


def qcp(d):
    shape = d.r.randrange(3)
    if shape == 0:  # least squares calibration
        body = f"""o.. z =e= sum(i, sqr(x(i) - raw(i)*unit)/raw(i));
e.. sum(i, x(i)) =e= growth*{d.number(0.6, 1.2)}*unit*sum(i, raw(i));"""
        sense = "min"
    elif shape == 1:  # surplus with linear demand
        body = """o.. z =e= sum(i, 3*c(i)*x(i) - 0.5*c(i)/(share(i)*unit)*sqr(x(i)) - p(i)*x(i));
e.. sum(i, x(i)) =l= 0.9*unit;"""
        sense = "max"
    else:  # portfolio
        body = """o.. z =e= sum(i, share(i)*sqr(x(i)/unit)) + 0.1*sqr(sum(i, p(i)*x(i))/unit) - sum(i, c(i)*x(i)/unit)/7;
e.. sum(i, x(i)) =e= unit;"""
        sense = "min"
    return "", f"Positive Variables x(i);\nEquations o, e; {body}", sense


def mcp(d):
    shape = d.r.randrange(3)
    s = d.number(0.3, 1.8)
    if shape == 0:  # supply and demand for each good
        body = f"""Positive Variables x(i), q(i); q.l(i) = p(i); q.lo(i) = 1e-3;
Equations profit(i), market(i);
profit(i).. c(i) + x(i)/(raw(i)*unit) =g= q(i);
market(i).. x(i) =g= raw(i)*unit*growth*(p(i)/q(i))**{s};
Model m /profit.x, market.q/;"""
    elif shape == 1:  # goods, one factor and an income
        body = f"""Positive Variables x(i), q(i), w, y; q.lo(i) = 1e-3; w.lo = 1e-3; q.l(i) = 1; w.l = 1; y.l = unit; x.l(i) = share(i)*unit;
Equations profit(i), market(i), labour, income;
profit(i).. c(i)*w**{d.number(0.5, 1)} =g= q(i);
market(i).. x(i)*q(i) =e= share(i)*y; income.. y =e= w*unit + growth;
labour.. unit =g= sum(i, c(i)*x(i));
q.fx('i1') = growth;
Model m /profit.x, market.q, labour.w, income.y/;"""
    else:  # shipping between places at least cost
        body = """Positive Variables t(i,j), s(i), q(j); q.l(j) = 1;
Parameter far(i,j); far(i,j) = c(i)*abs(ord(i) - ord(j))/7;
Equations ship(i,j), stock(i), need(j);
ship(i,j).. s(i) + far(i,j) =g= q(j);
stock(i).. raw(i)*unit*1.1 =g= sum(j, t(i,j));
need(j).. sum(i, t(i,j)) =g= raw(j)*unit*(1.3 - 0.1*q(j)/(1 + growth));
Model m /ship.t, stock.s, need.q/;"""
    return "", body, None


def minlp(d):
    r = d.r
    level = r.choice(["", "", "m.optca = 0; m.optcr = 0;"])
    fixed = "0.4*c(i)*share(i)*b(i)"
    if r.random() < 0.5:  # plants with rising cost
        body = f"""Positive Variables x(i); Equations o, need, open(i);
o.. z =e= sum(i, {fixed} + c(i)*x(i)/unit + p(i)*sqr(x(i)/unit)/3);
need.. sum(i, x(i)) =g= growth*unit*{d.number(0.3, 0.7)};
open(i).. x(i) =l= unit*b(i);"""
    else:  # projects around a target, columns without bounds
        body = f"""Variables x(i); Equations o, need;
o.. z =e= sum(i, {fixed} + p(i)*sqr(x(i)/unit - share(i)));
need.. sum(i, x(i)) =g= growth*unit*{d.number(0.5, 2)} - unit*sum(i, share(i)*b(i));"""
    return "", f"Binary Variables b(i); {body}", "min", level


KINDS = {"nlp": nlp, "qcp": qcp, "mcp": mcp, "minlp": minlp}


def source(kind, seed):
    d = Data(random.Random(f"{kind}.{seed}"))
    head = d.head()
    data, body, sense, *options = KINDS[kind](d)
    if sense is None:
        return f"{head}{data}{body}\nSolve m using mcp;\n"
    options = "".join(options)
    return (
        f"{head}{data}Variable z; {body}\n"
        f"Model m /all/; {options}\nSolve m using {kind} {sense} z;\n"
    )


def cases():
    for kind in KINDS:
        for seed in range(COUNT):
            yield f"{kind}.{seed}", {"source": source(kind, seed)}, None


def reference(program):
    import reference_pin

    opengams = reference_pin.selected().load()
    result = opengams.run_gams(program).solves[-1].result
    return int(result.model_status), result.objective_value, result.message


def candidate(binary, program):
    out = subprocess.run(
        [binary, "--json"],
        input=json.dumps({"source": program}),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    out = json.loads(out.stdout)
    if not out["solves"]:
        return None, None, out.get("error") or out.get("unsupported")
    solve = out["solves"][-1]
    return solve["model_status"], solve["objective"], solve["solver"]


def lost(ref, out):
    """Why the candidate misses a verdict of the reference, or None."""
    if ref[0] not in VERDICTS or ref[0] == 8 and out[0] == 1:
        return None
    if out[0] != ref[0]:
        return f"status {out[0]} instead of {ref[0]}"
    a, b = (0.0 if v == "EPS" else v for v in (ref[1], out[1]))
    known = ref[0] in (1, 2) and None not in (a, b)
    if known and abs(a - b) > 1e-5 * max(1, abs(a)):
        return f"objective {b} instead of {a}"
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--count", type=int, default=COUNT)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--show", metavar="KIND.SEED", help="print one program")
    args = parser.parse_args()
    if args.show:
        kind, seed = args.show.split(".")
        print(source(kind, int(seed)))
        return 0
    names = [(k, s) for k in KINDS for s in range(args.count)]
    programs = [source(*name) for name in names]
    with ProcessPoolExecutor(args.jobs) as pool:
        first = list(pool.map(reference, programs, chunksize=10))
    with ThreadPoolExecutor(args.jobs) as pool:
        second = list(pool.map(lambda p: candidate(args.bin, p), programs))
    failures = 0
    for (kind, seed), ref, out in zip(names, first, second):
        name = f"{kind}.{seed}"
        reason = lost(ref, out)
        if reason:
            failures += name not in REASONS
            print(name, reason, REASONS.get(name, "LOST"), out[2], "|", ref[2])
    for kind in KINDS:
        pairs = Counter(
            (a[0], b[0]) for n, a, b in zip(names, first, second) if n[0] == kind
        )
        counts = ", ".join(f"{a}/{b}: {n}" for (a, b), n in pairs.most_common())
        print(f"{kind}: reference/candidate {counts}")
    print("lost verdicts:", failures)
    return failures > 0


if __name__ == "__main__":
    sys.exit(main())
