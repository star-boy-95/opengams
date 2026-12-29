"""Compare both backends in fresh interpreters. Run with python -m scripts.backend_parity."""

import argparse
import json
import os
import random
import struct
import subprocess
import sys
from pathlib import Path

import numpy as np

import opengams
from opengams.errors import OpenGAMSError
from opengams.ir import residual_interval, verify_primal_feasibility
from opengams.models import get_library_model_source, list_library_models
from opengams.solvers.nlsystem import CompiledNLSystem


def program(seed):
    rng = random.Random(seed)
    kind = rng.choice(("lp", "mip", "nlp", "cns", "mcp"))
    a = rng.choice(("1e16", "1e-16", "1e100", "1", str(rng.random())))
    b = rng.choice(("0", "1", "eps", str(rng.uniform(-2, 2))))
    term = rng.choice((f"({a}+x)-{a}", f"{a}*x", "x", "x-x", "x/3", "x+y-y"))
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
    return source + f" Variable z; Equation obj; obj.. z =e= x; Model m /all/; Solve m using {kind} min z;"


def bits(value):
    if isinstance(value, (tuple, list)):
        return [bits(v) for v in value]
    if isinstance(value, float):
        return struct.pack("<d", value).hex()
    if isinstance(value, np.ndarray):
        return [value.dtype.str, value.shape, value.tobytes().hex()]
    return value


def observe(source):
    outputs = []
    def solve(problem, solver):
        # Materialize the originals while the model data are still live.
        for eq in problem.equations:
            if eq.exact is not None:
                eq.exact()
        return opengams.solve_problem(problem, solver_name=solver)

    try:
        ctx = opengams.GAMSRuntime(allow_file_io=False, solve_callback=solve).run_source(source)
        for record in ctx.solves:
            result, problem = record.result, record.problem
            outputs.append({k: bits(v) for k, v in vars(result).items() if k != "solve_time"})
            tape = CompiledNLSystem(problem)
            outputs.append(bits([tape.jac_rows, tape.jac_cols, tape.hess_rows, tape.hess_cols]))
            for point in ([v.initial for v in problem.variables], result.primal):
                if len(point) != tape.n:
                    continue
                x = np.asarray(point, dtype=float)
                outputs.append(bits([residual_interval(eq, x.tolist()) for eq in problem.equations]))
                outputs.append(bits(verify_primal_feasibility(problem, x.tolist())))
                outputs.append(bits([tape.objective(x), tape.gradient(x), tape.constraints(x),
                                     tape.raw_jacobian(x), tape.raw_hessian(x, np.ones(tape.m))]))
    except (OpenGAMSError, ArithmeticError, ValueError) as exc:
        outputs.append([type(exc).__name__, str(exc)])
    return outputs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=5000)
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--dump", action="store_true")
    args = parser.parse_args()
    if args.dump:
        print(opengams.__file__, file=sys.stderr)
        for model in list_library_models():
            name = model["name"]
            result = observe(get_library_model_source(name))
            if not result or not isinstance(result[0], dict):
                raise RuntimeError(f"Library model {name} failed: {result}")
            print(json.dumps([name, result]))
        for seed in range(args.start, args.start + args.count):
            print(json.dumps([seed, observe(program(seed))]))
        return
    command = [sys.executable, str(Path(__file__).resolve()), "--dump", *sys.argv[1:]]
    left, right = [
        subprocess.check_output(command, env=dict(os.environ, OPENGAMS_BACKEND=mode,
                                                PYTHONPATH=str(Path.cwd()), PYTHONHASHSEED="0"))
        for mode in ("python", "rust")
    ]
    for a, b in zip(left.splitlines(), right.splitlines(), strict=True):
        if a != b:
            raise SystemExit(f"Backend mismatch: {a!r} != {b!r}")
    print(f"Matched {args.count} random programs and {len(list_library_models())} library models")


if __name__ == "__main__":
    main()
