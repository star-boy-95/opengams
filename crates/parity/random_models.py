"""Seeded generator from the OpenGAMS backend comparison (719625d)."""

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
