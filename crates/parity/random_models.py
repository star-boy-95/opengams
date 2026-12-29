"""Keep the original backend seeds stable and vary independent review cases."""

import math
import random


def program(seed):
    rng = random.Random(seed)
    kind = rng.choice(("lp", "mip", "nlp", "cns", "mcp"))
    a = rng.choice(("1e16", "1e-16", "1e100", "1", str(rng.random())))
    b = rng.choice(("0", "1", "eps", str(rng.uniform(-2, 2))))
    term = rng.choice((f"({a}+x)-{a}", f"{a}*x", "x", "x-x", "x/3", "x+y-y"))
    if rng.randrange(3) == 0:
        divisor = rng.choice(
            (f"max(1e-12, abs({b})*{a})", f"({a}+({b})-{a})", f"({b})")
        )
        term = f"({term})/{divisor}"
    if kind in ("nlp", "cns", "mcp"):
        term = rng.choice((term, term, f"sqr({term})", f"log({term})", f"sqrt({term})"))
    if rng.randrange(10) == 0:
        b = rng.choice(("na", "undf", "inf", "-inf"))
    bound = "x.fx=1;" if rng.randrange(8) == 0 else "x.lo=-2; x.up=2;"
    var = "Integer Variable x;" if kind == "mip" else "Variable x;"
    source = f"{var} Variable y; y.fx={rng.randint(-2, 2)}; {bound} x.l={rng.random()};"
    source += f" Equation e; e.. {term} =e= {b}; option iterlim=10;"
    if kind in ("cns", "mcp"):
        rows = "e.x" if kind == "mcp" else "all"
        return source + f" Model m /{rows}/; Solve m using {kind};"
    return (
        source
        + f" Variable z; Equation obj; obj.. z =e= x; Model m /all/; Solve m using {kind} min z;"
    )


def _resize(rng):
    n = rng.randint(4, 33)
    m = rng.randint(2, n - 1)
    remove = rng.randint(1, m)
    grow = rng.randint(m + 1, n)
    writes = [f"i('a{remove}')=no;", f"i('a{grow}')=yes;"]
    rng.shuffle(writes)
    return f"""set u /a1*a{n}/, i(u) /a1*a{m}/; alias(i,j);
parameter p(i), q(i) /a{remove} {rng.randint(2, 99)}/;
p(i)={rng.randint(1, 1000)};
{" ".join(writes[: rng.randint(1, 2)])}
q(i)$sameas(i,'a{rng.randint(1, n)}')={rng.randint(1, 800)};
p(j)=q(j);"""


def _universal(rng):
    n = rng.randint(2, 31)
    axis = rng.choice(("i", "j"))
    outside = rng.choice(("eps", str(rng.randint(-1000, -1))))
    return f"""set i /a1*a{n}/; alias(i,j);
parameter p(i,i) /a1.a1 3/, q(i,i) /a1.a{n} {rng.randint(2, 97)}/;
$onUni
p('other{rng.randint(1, 9999)}','a1')={outside};
p('a{n}','extra')=7; q('a{n}','extra')=8;
$offUni
p({axis},{"i" if axis == "j" else "j"})=q({axis},{"i" if axis == "j" else "j"});"""


def _tuples(rng):
    n, m = rng.randint(3, 26), rng.randint(2, 8)
    parent = [f"i{k}.j{rng.randint(1, m)}" for k in range(1, n + 1)]
    subset = rng.sample(parent, rng.randint(1, n - 1))
    expr = rng.choice(
        (
            "sum(sub(i,j),p(sub))",
            "sum(j$sub(i,j),p(i,j))",
            "sum(j,sub(i,j))",
            "sum(j,3*sub(i,j))",
        )
    )
    return f"""set i /i1*i{n}/, j /j1*j{m}/,
ij(i,j) /{",".join(parent)}/, sub(ij) /{",".join(subset)}/;
parameter p(ij), v(i,j), r(i); p(ij)={rng.randint(1, 299)};
v(i,j)=2; v(i,j)=sub(i,j); r(i)={expr};"""


def _text(rng):
    word = "".join(rng.choices("ABcextÉλ", k=rng.randint(4, 13)))
    pad = " " * rng.randrange(5)
    pos = rng.randint(0, len(word) + len(pad) + 1)
    return f"""set i 'Letters {word}' /'Hello' '{word}{pad}', 'World'/;
scalar n,c; parameter p(i),q(i),r(i),t(i);
n=card('{word}{pad}'); c=ord('{word}{pad}',{pos});
p(i)=ord(i.tl,{pos}); q(i)=ord(i.te,{pos}); r(i)=card(i.te); t(i)=card(i.ts);"""


def _condition(rng):
    right = rng.choice(("uniform(0,1)", "uniform(1,3)", "uniform(0,1)>0.5", "(1/0)"))
    test = f"0 and {right}"
    control = rng.choice(
        (
            f"if({test},x=1;);",
            f"while({test},x=1;);",
            f"repeat(x=x+1;until ({test}) or 1);",
        )
    )
    return f"""scalar x /0/, y; option forlim=2;
execseed={rng.randint(1, 10**8)};
{control}
y=uniform(0,1);"""


def _cancelled_problem(rng):
    # Squaring sqrt(n) cancels n exactly in real arithmetic. The sign of
    # the remaining perturbation decides whether any positive x is feasible.
    n = rng.choice((2, 3, 5, 6, 7, 10, 11, 12, 13, 14, 15, 17))
    delta = rng.choice(("-1e-16", "+1e-16", "-1e-12", "+1e-12"))
    power = rng.choice((0, 3, 6, 8, 9))
    var, kind = rng.choice((("positive", "lp"), ("binary", "mip")))
    factor = f"1e{power}*(sqrt({n})*sqrt({n})-{n}{delta})"
    reward = rng.randint(1, 100000)
    source = f"""{var} variable x; positive variable y; variable z;
equations f,g; f.. z=e={reward}*x; g.. {factor}*x+y=l=0;
x.up=1; model m/all/; solve m using {kind} maximizing z;"""
    return source, reward if delta.startswith("-") else 0


def _cancellation(rng):
    return _cancelled_problem(rng)[0]


def check_cancellation(name, python, rust):
    """Audit the known maximum independently, even if both engines agree."""
    shape, seed = name.split(".")
    if shape != "cancellation":
        return None
    _, maximum = _cancelled_problem(random.Random(int(seed)))

    def verdict(result):
        solves = result.get("solves", ())
        if not solves:
            return "absent"
        solve = solves[0]
        status = solve["model_status"]
        if status in (3, 4, 5, 10, 18, 19):
            return "wrong"
        if status not in (1, 2):
            return "withheld"
        value = solve["objective"]
        if value == "EPS":
            value = 0
        if isinstance(value, (int, float)) and math.isclose(
            value, maximum, rel_tol=1e-8, abs_tol=1e-10
        ):
            return "correct"
        return "wrong"

    return {"maximum": maximum, "python": verdict(python), "rust": verdict(rust)}


def _circular(rng):
    n = rng.randint(3, 31)
    offset = f"{rng.randint(1, 9)}e{rng.randint(37, 250)}"
    return f"""set i /a1*a{n}/; parameter p(i), q(i), r(i);
p(i)=ord(i)*{rng.randint(1, 500)}; q(i)=p(i++{offset}); r(i)=p(i--{offset});"""


def _subscript(rng):
    n = rng.randint(17, 72)
    bad = rng.randint(2, n)
    # Integer offsets everywhere except one missing coefficient.
    var = f"x(i+1/abs(sign(ord(i)-{bad})))"
    term = rng.choice((f"p(i)*{var}", f"{var}*p(i)"))
    return f"""set i /i1*i{n}/; parameter p(i) /i1 {rng.randint(1, 100000)}/;
variables x(i),z; equation e;
e.. z=e=sum(i,{term}); model m/all/; solve m using lp min z;"""


REVIEW = (
    _resize,
    _universal,
    _tuples,
    _text,
    _condition,
    _cancellation,
    _circular,
    _subscript,
)


def review(seed):
    """One deterministic job per seed, balanced across the review shapes."""
    generate = REVIEW[seed % len(REVIEW)]
    options = {"allow_file_io": False}
    if generate is _subscript:
        options["check_only"] = True
    return f"{generate.__name__[1:]}.{seed}", {
        "source": generate(random.Random(seed)),
        "options": options,
    }
