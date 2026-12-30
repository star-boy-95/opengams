"""Ordinary models with computed data must not lose a verdict of the reference.

The proofs of the engine withhold a verdict that rounding could change.
Nothing cancels in these programs. A comparison is between clearly different
values, between values that are equal as written, such as 0.01 + 0.02 = 0.03
or sin(0) = 0, or between sides of ordinary arithmetic, such as a sum of
shares and 1. Floats decide the last kind, as in GAMS.
The engine must therefore state a verdict for each of them, and the same one
as the reference where that has one.

    python crates/parity/ordinary_linear.py --bin target/release/ogrun
"""

import argparse
import json
import math
import random
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COUNT = 400
VERDICTS = {1, 2, 3, 4, 5, 8, 10}


def cents(rng, low, high):
    return rng.randint(round(low * 100), round(high * 100)) / 100


def values(rng, n, low, high, zeros=0.0):
    """Data of a parameter over i1*in. An omitted record is zero."""
    items = [
        f"i{k} {cents(rng, low, high)}"
        for k in range(1, n + 1)
        if rng.random() >= zeros
    ]
    return "/" + ", ".join(items or [f"i1 {cents(rng, low, high)}"]) + "/"


def factor(rng, i="i", j="j"):
    """A positive computed coefficient between about 0.1 and 10."""
    return rng.choice(
        (
            f"sqrt(ord({i}) + ord({j}))",
            f"exp(-0.05*abs(ord({i}) - ord({j})))",
            f"log(2 + ord({i})*ord({j}))",
            f"(ord({i}) + ord({j}))**0.3",
            f"(1 + 0.05)**(-ord({i}))",
            f"rPower(1 + ord({j}), 0.25)",
            f"ord({i})/(ord({i}) + ord({j}))",
            f"(1.5 + sin(ord({i}) + ord({j})))",
            f"power(1.03, ord({j}))",
        )
    )


def arithmetic(rng):
    """A condition on shares, growth or a balance, often a tie but for rounding."""
    op = rng.choice(("=", "<>", ">=", "<=", ">", "<"))
    k = rng.randint(2, 9)
    left, right = rng.choice(
        (
            ("sum(j, s(j))", "1"),
            ("sum(j, c(j)/total)", "1"),
            ("1", " + ".join(["1/3"] * 3)),
            (f"1/{k + 5} + {k}/{k + 5} + 4/{k + 5}", "1"),
            (f"sum(j, {k}*s(j))", f"{k}"),
            ("sum(j, s(j)*total)", "total"),
            ("s(i)*total", "c(i)"),
            ("v(i)", f"v(i-1)*(1 + {rng.choice(('rate', 0.03))})"),
            ("v(i)/(1 + rate)", "v(i-1)"),
            ("v(i)/v('i1')", "prod(j$(ord(j) < ord(i)), 1 + rate)"),
            ("v(i)", f"100*(1 + rate) + {k}/7"),
            ("a(i) + b(i)", "flow(i)"),
            ("a(i)", "flow(i) - b(i)/2 - b(i)/2 + c(i)"),
            ("sum(j, a(j)) + sum(j, b(j))", "sum(j, flow(j))"),
        )
    )
    return f"{left} {op} {right}"


def condition(rng):
    """A condition over i on the parameters a (often zero), b and c."""
    cut = cents(rng, 0.1, 0.9)
    left, right = cents(rng, 0.01, 0.9), cents(rng, 0.01, 0.9)
    total = round(left + right, 2)
    # The decimals of a program are rounded when read. Only write a tie that
    # floats decide in the same way.
    ties = [
        f"{left} + {right} {op} {total}"
        for op, exact in ((">", False), (">=", True), ("=", True), ("<", False))
        if eval(f"{left}+{right}{'==' if op == '=' else op}{total}") == exact
    ]
    simple = [
        "sin(a(i)) > 0",
        "tan(a(i)) > 0",
        "arctan(a(i)) > 0",
        "arcsin(a(i)) >= 0",
        "sin(a(i)) = 0",
        "tanh(a(i)) <> 0",
        "cos(a(i)) < 1",
        "errorf(a(i)) > 0.5",
        "exp(a(i)) > 1",
        "exp(a(i)) - 1",
        "log(1 + a(i)) > 0",
        "sqrt(a(i)) > 0",
        "sqrt(sqr(b(i))) >= 0.01",
        "sqrt(0.09) = 0.3",
        "sqr(a(i)) > 0",
        "(1 + b(i))**0 = 1",
        "b(i)*a(i) > 0",
        "a(i)/b(i) > 0",
        "a(i)",
        "1$(a(i) + 1 > 1)",
        f"b(i) + 0.005 > {cut}",
        f"b(i)/2 + 0.001 <= {cut}",
        f"b(i)*c(i) + 0.00001 > {cut}",
        f"exp(-b(i)) > {cut} + 0.00137",
        "sum(j, a(j)) > 0",
        "ord(i)/card(i) > 0.5",
        "ord(i)/2 = trunc(ord(i)/2)",
        "mod(ord(i), 2) = 0",
        *ties,
    ]
    a, b, d = rng.sample(simple, 3)
    return rng.choice(
        (
            a,
            a,
            a,
            f"not ({a})",
            f"({a}) and ({b})",
            f"({a}) or ({b})",
            f"({a}) xor ({b})",
            f"c(i) > 0 or {a}",
            f"c(i) < 0 and {a}",
            f"({a}) and c(i) < 0",
            f"(({a}) or ({b})) and not ({d})",
        )
    )


def conditions(rng, condition=condition, data=""):
    """Rows and terms selected by a computed condition."""
    n = rng.randint(3, 9)
    first, second = condition(rng), condition(rng)
    limit = rng.choice(
        (
            f"lim(i)$({first}).. x(i) =l= 1 + b(i);",
            f"lim(i).. x(i)$({first}) + y(i) =l= 2;",
            f"lim(i).. x(i) =l= 3 - ifthen({first}, 1, b(i));",
            f"lim(i)$({first}).. sum(j$(ord(j) <= ord(i)), x(j)) =l= ord(i);",
        )
    )
    whole = rng.random() < 0.3
    return f"""Set i /i1*i{n}/; Alias(i,j);
Parameters a(i) {values(rng, n, 0.05, 0.95, 0.4)}, b(i) {values(rng, n, 0.05, 0.95)},
  c(i) {values(rng, n, 0.5, 3)};
{data}{"Integer" if whole else "Positive"} Variables x(i), y(i); Variable z;
x.up(i) = 5; y.up(i) = 4;
Equations obj, lim(i), cap;
obj.. z =e= sum(i, c(i)*x(i) + b(i)*y(i)) + sum(i$({second}), 0.5*x(i));
{limit}
cap.. sum(i, x(i) + 0.5*y(i)) =l= {rng.randint(n, 4 * n)};
Model m /all/; Solve m using {"mip" if whole else "lp"} max z;"""


def shares(rng, condition=arithmetic):
    """The same rows and terms for shares, growth rates and balances."""
    rate = rng.randint(1, 90) / 1000
    return conditions(
        rng,
        condition,
        f"""Parameters s(i), v(i), flow(i); Scalars total, rate /{rate}/;
total = sum(i, c(i)); s(i) = c(i)/total; flow(i) = a(i) + b(i);
v(i) = 100*(1 + rate)**(ord(i) - 1);
""",
    )


def coupled(rng):
    """A square system with a dominant diagonal, dense or banded."""
    n = rng.randint(4, 45)
    dense = rng.random() < 0.5
    near = "j" if dense else "j$(abs(ord(i) - ord(j)) <= 2)"
    kind = rng.choice(("Variables", "Positive Variables"))
    sense = rng.choice(("=e=", "=g=")) if kind == "Variables" else "=g="
    # Keep the prices positive, or a free variable would be unbounded.
    diagonal = 10 * n if dense else 60
    return f"""Set i /i1*i{n}/; Alias(i,j); {kind} x(i); Variable z;
Equations obj, eq(i);
obj.. z =e= sum(i, {factor(rng, "i", "i")}*x(i));
eq(i).. {diagonal}*x(i) + sum({near}, 0.1*{factor(rng)}*x(j)) {sense} ord(i);
Model m /all/; Solve m using lp min z;"""


def transport(rng):
    n, m = rng.randint(2, 6), rng.randint(2, 8)
    cost = f"0.09*sqrt(sqr(ord(i) - 1.5) + sqr(ord(j) + 0.3))*{factor(rng)}"
    inline = rng.random() < 0.5
    fixed = rng.random() < 0.4
    supply = [cents(rng, 40, 90) for _ in range(n)]
    total = 0.7 * sum(supply)
    demand = [round(total / m * rng.uniform(0.6, 1), 2) for _ in range(m)]
    data = ", ".join(f"i{k} {v}" for k, v in enumerate(supply, 1))
    needs = ", ".join(f"j{k} {v}" for k, v in enumerate(demand, 1))
    text = f"""Sets i /i1*i{n}/, j /j1*j{m}/;
Parameters s(i) /{data}/, d(j) /{needs}/, c(i,j); c(i,j) = {cost};
Positive Variable x(i,j); Variable z; {"Binary Variable u(i,j);" if fixed else ""}
Equations obj, sup(i), dem(j){", link(i,j)" if fixed else ""};
obj.. z =e= sum((i,j), {cost if inline else "c(i,j)"}*x(i,j)){" + sum((i,j), sqrt(ord(i) + 1)*u(i,j))" if fixed else ""};
sup(i).. sum(j, x(i,j)) =l= s(i);
dem(j).. sum(i, x(i,j){"*exp(-0.01*ord(i))" if inline else ""}) =g= d(j);
"""
    if fixed:
        text += "link(i,j).. x(i,j) =l= min(s(i), d(j)*1.2)*u(i,j);\n"
    return text + f"Model m /all/; Solve m using {'mip' if fixed else 'lp'} min z;"


def planning(rng):
    """Discounted production over time, with stocks and lot sizes."""
    n = rng.randint(4, 12)
    lots = rng.random() < 0.5
    rate = rng.randint(2, 9)
    return f"""Set t /t1*t{n}/;
Parameter d(t), disc(t); d(t) = {rng.randint(5, 20)} + 3*sin(ord(t)); disc(t) = (1 + 0.0{rate})**(-ord(t));
Positive Variables q(t), s(t); Variable cost; {"Binary Variable u(t);" if lots else ""}
Equations obj, bal(t), cap(t);
obj.. cost =e= sum(t, (1 + 0.0{rate})**(-ord(t))*({rng.randint(2, 6)}*q(t) + 0.{rng.randint(1, 9)}*s(t)){" + 9*disc(t)*u(t)" if lots else ""});
bal(t).. s(t) =e= s(t-1)*exp(-0.0{rng.randint(1, 9)}) + q(t) - d(t);
cap(t).. q(t) =l= {rng.randint(30, 45)}{"*u(t)" if lots else ""};
Model m /all/; Solve m using {"mip" if lots else "lp"} min cost;"""


def prices(rng):
    """Leontief prices, free variables and a priced bundle."""
    n = rng.randint(3, 25)
    share = f"{factor(rng)}/({12 * n})"
    return f"""Set i /i1*i{n}/; Alias(i,j); Variables p(i), index;
Parameter a(i,j), w(i); a(i,j) = {share}; w(i) = exp(-0.1*ord(i));
Equations unit(j), def;
unit(j).. p(j) =g= sum(i, {rng.choice(("a(i,j)", share))}*p(i)) + log(1 + ord(j));
def.. index =e= sum(i, {rng.choice(("w(i)", "exp(-0.1*ord(i))"))}*p(i))/sum(i, w(i));
Model m /all/; Solve m using lp min index;"""


def regression(rng):
    """Least absolute deviations with free coefficients."""
    n = rng.randint(5, 18)
    return f"""Set i /i1*i{n}/; Parameter y(i) {values(rng, n, 1, 9)};
Positive Variables up(i), dn(i); Variables a, b, z; Equations fit(i), obj;
fit(i).. a + b*{rng.choice(("log(ord(i))", "sqrt(ord(i))", "exp(-0.1*ord(i))"))} + up(i) - dn(i) =e= y(i);
obj.. z =e= sum(i, up(i) + dn(i));
Model m /all/; Solve m using lp min z;"""


def choice(rng):
    """A knapsack or covering problem with computed weights."""
    n = rng.randint(4, 14)
    cover = rng.random() < 0.5
    weight, value = factor(rng, "i", "i"), factor(rng, "i", "i")
    whole = rng.choice(("Binary", "Integer"))
    share = rng.choice((0.3, 0.45, 0.6))
    return f"""Set i /i1*i{n}/; Parameter v(i) {values(rng, n, 1, 9)}, w(i); w(i) = {weight};
{whole} Variable x(i); Variable z; x.up(i) = {1 if whole == "Binary" else 3};
Equations obj, con;
obj.. z =e= sum(i, {value}*v(i)*x(i));
con.. sum(i, {rng.choice(("w(i)", weight))}*x(i)) {"=g=" if cover else "=l="} {share}*sum(i, w(i));
Model m /all/; Solve m using mip {"min" if cover else "max"} z;"""


def impossible(rng):
    """No solution, or no limit on the objective, by a wide margin."""
    n = rng.randint(2, 12)
    whole = rng.random() < 0.3
    use = factor(rng)
    unlimited = rng.random() < 0.4
    need = "=g= 1" if unlimited else f"=g= 4*sum(j, {use})"
    return f"""Set i /i1*i{n}/; Alias(i,j); {"Integer" if whole else "Positive"} Variable x(i); Variable z;
x.up(i) = {"inf" if unlimited else 3}; Equations obj, need(i);
obj.. z =e= sum(i, {factor(rng, "i", "i")}*x(i));
need(i).. sum(j, {use}*x(j)) {need};
Model m /all/; Solve m using {"mip" if whole else "lp"} max z;"""


SHAPES = {
    "conditions": conditions,
    "coupled": coupled,
    "transport": transport,
    "planning": planning,
    "prices": prices,
    "regression": regression,
    "choice": choice,
    "impossible": impossible,
    "shares": shares,
}


def program(seed):
    # Conditions have the most variants, so every second program is one.
    names = list(SHAPES)
    name = names[1 + seed // 2 % (len(names) - 1)] if seed % 2 else names[0]
    rng = random.Random(seed)
    source = SHAPES[name](rng)
    if "using mip" in source and rng.random() < 0.4:
        source = "option optcr = 0;\n" + source
    return f"{name}.{seed}", source


def cases(start=0, count=COUNT):
    for seed in range(start, start + count):
        yield program(seed)


def restated(name):
    """The same model in a form that lets the reference state a verdict.

    Its conditions become data before the model, where the reference does not
    ask whether rounding decides them. An integer program loses its gap.
    """
    shape, seed = name.split(".")
    texts = {"conditions": condition, "shares": arithmetic}
    found = []

    def evaluated(rng):
        found.append(texts[shape](rng))
        return f"flag{len(found)}(i)"

    if shape not in texts:
        return "option optcr = 0;\n" + program(int(seed))[1]
    rng = random.Random(int(seed))
    source = SHAPES[shape](rng, evaluated)
    data = "".join(
        f"Parameter flag{k}(i); flag{k}(i) = 1$({text});\n"
        for k, text in enumerate(found, 1)
    )
    return "option optcr = 0;\n" + source.replace("Equations", data + "Equations", 1)


def confirmed(expected, found):
    """Whether the reference states the verdict of the engine for this model."""
    stated = isinstance(expected, list) and all(v in VERDICTS for v, _ in expected)
    return stated and lost(expected, found) is None


def engine(binary, sources):
    """The result of each program, from one process of the engine."""
    with tempfile.TemporaryDirectory() as folder:
        jobs = [json.dumps([folder, {"source": s}]) for s in sources]
        process = subprocess.run(
            [binary, "--batch"],
            cwd=folder,
            input="\n".join(jobs) + "\n",
            capture_output=True,
            text=True,
            check=True,
        )
    results = [json.loads(line)[0] for line in process.stdout.splitlines()]
    if len(results) != len(sources):
        raise RuntimeError(f"{len(results)} results for {len(sources)} programs")
    return results


def outcome(result):
    if error := result.get("error"):
        return error["message"]
    return [(s["model_status"], s["objective"]) for s in result["solves"]]


def lost(expected, found):
    """Why the engine does not state the verdict of the reference."""
    if isinstance(expected, str):
        return None if expected == found else f"error {expected!r}, engine {found}"
    if isinstance(found, str) or len(found) != len(expected):
        return f"reference {expected}, engine {found}"
    for (status, value), (other, objective) in zip(expected, found, strict=True):
        # The reference withholds some of these without a reason. The engine
        # may not.
        if status not in VERDICTS and other in VERDICTS:
            continue
        # A proven optimum is better than a found integer point.
        better = (status, other) == (8, 1)
        if status != other and not better or other not in VERDICTS:
            return f"reference {status} ({value}), engine {other} ({objective})"
        if other in (1, 2) and not math.isclose(
            number(value), number(objective), rel_tol=1e-6, abs_tol=1e-6
        ):
            return f"objective {value}, engine {objective}"
    return None


def number(value):
    return 0.0 if value == "EPS" else float(value)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bin", type=Path, default=ROOT / "target/release/ogrun")
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--count", type=int, default=COUNT)
    parser.add_argument("--show", action="store_true", help="print the lost programs")
    args = parser.parse_args()
    from reference import observe

    items = list(cases(args.start, args.count))
    results = engine(args.bin.resolve(), [source for _, source in items])
    counts, faults = Counter(), 0
    for (name, source), result in zip(items, results, strict=True):
        expected = outcome(observe({"source": source})[0])
        for status, _ in expected if isinstance(expected, list) else [("error", None)]:
            counts[name.split(".")[0], status] += 1
        if reason := lost(expected, outcome(result)):
            faults += 1
            print(f"{name}: {reason}")
            if args.show:
                print(source, end="\n\n")
    for (shape, status), count in sorted(counts.items(), key=str):
        print(f"{shape:12} reference status {status}: {count}")
    print(f"{len(items)} programs, {faults} lost verdicts")
    return 1 if faults else 0


if __name__ == "__main__":
    sys.exit(main())
