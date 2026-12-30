"""Run 320 known-root checks with IPOPT installed.

From the repo root run python -m scripts.check_mcp_zero for Python or
python -m scripts.check_mcp_zero /path/to/ogrun for Rust.
"""
import json
import subprocess
import sys
from collections import Counter


def cases():
    zero = "(1e16+1-1e16-1)"
    for kind in ("mcp", "cns"):
        for solver in ("mcp", "ipopt"):
            for root in ("0.75", "1", "2", "4"):
                for step in ("1e-8", "1e-10"):
                    base = f"{step}*(p-{root})"
                    for name, term in (
                        ("plain", base), ("cancel", f"{base}+{zero}*p"),
                        ("partial", f"({zero}+{step})*p-{step}*{root}"),
                        ("offset", f"{base}+{zero}"), ("sum", f"{base}+(sum(i,c(i))-1)*p"),
                        ("product", f"{base}+(a*b+1-a*b-1)*p"),
                        ("square", f"{base}+{zero}*sqr(p)"),
                        ("log", f"{base}+{zero}*log(1+p)"),
                        ("distributed", f"{base}+(1e16*p+p-1e16*p-p)"),
                        ("ordinary", f"1e-7*1e7*p-{root}"),
                    ):
                        match = "e.p" if kind == "mcp" else "e"
                        yield kind, solver, name, float(root), f"""
Set i /1*3/; Parameter c(i) /1 1e16, 2 1, 3 -1e16/;
Scalars a /1e8/, b /1e8/;
Positive Variable p; Equation e; p.l=0.5; p.up=8;
e.. {term} =e= 0;
Model m /{match}/; option {kind}={solver}; solve m using {kind};"""


def solve(source):
    if len(sys.argv) > 1:
        data = subprocess.check_output([sys.argv[1]], input=source, text=True)
        s = json.loads(data)["solves"][-1]
        return s["model_status"], s["solve_status"], s["primal"][0]
    from opengams.lang.runtime import GAMSRuntime
    s = GAMSRuntime().run_source(source).solves[-1].result
    return s.model_status.value, s.solve_status.value, s.primal[0]


if __name__ == "__main__":
    counts = Counter()
    for kind, solver, name, root, source in cases():
        model, status, value = solve(source)
        confirmed = model in (1, 16) and status == 1
        result = ("correct" if abs(value - root) <= 1e-6 else "wrong") if confirmed else (
            "withheld" if (model, status) == (7, 4) else "other")
        if result == "withheld" and (solver == "mcp" or name in ("plain", "ordinary")):
            result = "other"
        counts[kind, solver, result] += 1
        if result != "correct":
            print(kind, solver, name, root, model, status, value, result)
    print(counts)
    sys.exit(any(key[-1] in ("wrong", "other") for key in counts))
