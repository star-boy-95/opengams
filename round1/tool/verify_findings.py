"""Clean-environment minimal reproducers for all OpenGAMS 0.6.3 findings.

Run with:
    /data/workspace/refgams/.venv/bin/python -I /data/workspace/refgams/tool/verify_findings.py
"""

from __future__ import annotations

import tempfile
import time
import opengams


REPRODUCERS: list[tuple[str, str]] = [
    ("F1_mip_zero_marginals", """
Binary Variable y;
Positive Variable x;
Variable z;
Equation obj, cap, dem;
obj.. z =e= 100*y + 10*x;
cap.. x =l= 20*y;
dem.. x =g= 5;
Model m / all /;
Solve m using mip minimizing z;
Display obj.m, cap.m, dem.m, y.m, x.m;
"""),
    ("F2_mcp_unmatched_marginal_order", """
Set i / i1, i2 /;
Free Variable a(i), b;
Equation ea(i), eb;
ea(i).. a(i) + b =e= 10*ord(i);
eb..    a('i1') - b =e= 0;
Model m / ea, eb /;
Solve m using mcp;
Display a.l, b.l, ea.m, eb.m;
"""),
    ("F3_nl_constant_rhs_shift", """
Positive Variable x; x.lo = 0.5; x.l = 2;
Variable y, z;
Equation eq, obj;
eq..  y =e= (x**(-1) - 1) / (-1);
obj.. z =e= sqr(y - 0.5);
Model m / all /;
Solve m using nlp minimizing z;
Display eq.lo, eq.l, eq.up;
"""),
    ("F4_mcp_objval_zero", """
Positive Variable x; x.l = 2;
Equation f;
f.. x - 10 =g= 0;
Model m / f.x /;
option iterlim = 0;
Solve m using mcp;
Scalar ov; ov = m.objval;
Display ov;
"""),
    ("F5_parameter_table_silent_drop", """
$onMulti
Set i / a, b /;
Parameter p(i,i) / a.a 9 /;
Parameter Table
p(i,i)
    a   b
a   1   2
b   3   4 ;
Display p;
"""),
    ("F6_nonquadratic_qcp_accepted", """
Positive Variable x; x.lo = 1;
Variable z;
Equation obj, c2;
obj.. z =e= 10*x;
c2..  sqrt(x) =g= 2;
Model m2 / obj, c2 /;
Solve m2 using qcp minimizing z;
Display m2.solvestat, m2.modelstat, m2.objval;
"""),
    ("F7_option_cns_path_refused", """
Variable x; x.l = 1;
Equation e; e.. sqr(x) =e= 4;
Model m / e /;
option cns = path;
Solve m using cns;
"""),
    ("F8_put_bare_variable_name", """
Variable x; x.l = 3.5; x.m = 0;
File f / 'out.dat' /;
put f;
put x x.l x.m /;
putclose;
"""),
    ("F9_declareAndLoad_refused", """
$declareAndLoad nonexistent.gdx
"""),
    ("F10_executeTool_parse_error", """
Scalar a / 1 /;
executeTool 'win32.ShellExecute "plot.html"';
"""),
    ("F11_ifthen_endogenous_dnlp_refused", """
Variable x, z; x.l = 2;
Equation obj;
obj.. z =e= ifthen(abs(x) <= 1, sqr(x), 2*abs(x) - 1);
Model m / all /;
Solve m using dnlp minimizing z;
"""),
    ("F12_F13_ramsey_status13_and_conopt_bypass", """
Set t / t0*t25 /;
Set tfirst(t), tlast(t), tnotlast(t);
tfirst(t)$(ord(t)=1) = yes; tlast(t)$(ord(t)=card(t)) = yes; tnotlast(t) = not tlast(t);
Parameter L(t), beta(t), tval(t);
tval(t) = ord(t) - 1;
beta(tnotlast(t)) = (1.05)**(-tval(t));
beta(tlast(t)) = (1/0.05)*(1.05)**(1-tval(t));
L(t) = (1.03)**tval(t);
Scalar a; a = 1 / (3**0.25);
Positive Variables C(t), Y(t), K(t), I(t);
Variable W;
Equations util, prod(t), alloc(t), accum(t), final(t);
util..               W =e= sum(t, beta(t)*log(C(t)));
prod(t)..            Y(t) =e= a * (K(t)**0.25) * (L(t)**0.75);
alloc(t)..           Y(t) =e= C(t) + I(t);
accum(tnotlast(t)).. K(t+1) =e= 0.98*K(t) + I(t);
final(tlast)..       I(tlast) =g= 0.05*K(tlast);
K.lo(t) = 0.001; C.lo(t) = 0.001;
K.fx(tfirst) = 3; I.fx(tfirst) = 0.05; C.fx(tfirst) = 0.95;
K.l(t) = 3; C.l(t) = 0.95;
Model m / all /;
option nlp = conopt;
Solve m maximizing W using nlp;
Display m.solvestat, m.modelstat, W.l;
"""),
]


def main() -> None:
    print(f"OpenGAMS {opengams.__version__} ({opengams.__file__})")
    for name, src in REPRODUCERS:
        t0 = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="refgams-repro-") as td:
            try:
                ctx = opengams.run_gams(src, base_dir=td, allow_exec=False, filename=f"{name}.gms")
                dt = time.perf_counter() - t0
                solves = [
                    f"{sr.problem.problem_type.value.upper()}/{sr.result.solver_name} "
                    f"sstat={sr.result.solve_status.value}({sr.result.solve_status.name}) "
                    f"mstat={sr.result.model_status.value}({sr.result.model_status.name}) "
                    f"obj={sr.result.objective_value}"
                    for sr in ctx.solves
                ]
                disps = {d.label: d.data for d in ctx.displays}
                print(f"[OK   ] {name} ({dt:.3f}s) | solves={solves} | displays={disps}")
            except Exception as exc:
                dt = time.perf_counter() - t0
                print(f"[ERROR] {name} ({dt:.3f}s) | {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
