"""Baseline -> GDX -> Simulation, homogeneity in the exchange rate and the speed gate.

SMALL_ECONOMY is a synthetic CGE with the structure of MANAGE-WB's run.gms: a baseline unloads every
symbol, and a simulation reads them back, shocks the exchange rate and solves year by year.

GhanaScenarioTests runs the real model. Set OPENGAMS_MANAGE_WB_DIR to a patched MANAGE-WB checkout,
which is never part of this repository; the test works on copies.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from opengams import run_gams
from opengams.errors import OpenGAMSError
from opengams.gdx.binary import GdxFile
from opengams.ir import ModelStatus
from opengams.lang.preprocessor import Preprocessor
from opengams.lang.runtime import GAMSRuntime
from opengams.solvers.ipopt import IPOPTSolver

SOURCE = os.environ.get("OPENGAMS_MANAGE_WB_DIR", "")
HAS_IPOPT = IPOPTSolver().is_available()
HAS_OPENPYXL = importlib.util.find_spec("openpyxl") is not None
MACRO = ("rgdpmp", "gdpmp", "er")


def levels(path, *names):
    """{symbol: {key: level}} of variables in a GDX file, read through the binary reader."""
    with GdxFile(path) as file:
        return {name: {key: record[0] for key, record in file.load(name).records.items()} for name in names}


# Two sectors, two factors, one traded good at a world price and a fixed foreign transfer. Every
# nominal variable is proportional to er; Walras' law leaves the market of the traded good redundant.
SMALL_ECONOMY = """
$if not set shock $set shock 1
Set i / trd, ntr /;
$ifthen %task%==Baseline
  Set t / 2014*2020 /, tt(t); Singleton Set t0(t) / 2014 /;
  Parameters be(i) / trd 0.4, ntr 0.7 /, sh(i) / trd 0.45, ntr 0.55 /, ls(t), ks(t), ft(t), p0(i);
  tt(t) = yes;
  ls(t) = 100 * 1.02**(t.pos - 1);
  ks(t) = 80 * 1.035**(t.pos - 1);
  ft(t) = 5 * 1.01**(t.pos - 1);
$else
  Set t, tt(t); Singleton Set t0(t);
$gdxin bau.gdx
$load t tt t0
$gdxin
  Parameters be(i), sh(i), ls(t), ks(t), ft(t), p0(i);
$endif
Set ts(t);
Positive Variables p(i,t), x(i,t), l(i,t), k(i,t), c(i,t), w(t), r(t);
Variables y(t), er(t), gdpmp(t), rgdpmp(t), walras(t);
Equations e_x(i,t), e_l(i,t), e_k(i,t), e_c(i,t), e_y(t), e_ls(t), e_ks(t), e_p(t), e_ntr(t), e_trd(t), e_gdp(t), e_rgdp(t);
e_x(i,ts(t))..  x(i,t) =e= l(i,t)**be(i) * k(i,t)**(1 - be(i));
e_l(i,ts(t))..  w(t)*l(i,t) =e= be(i)*p(i,t)*x(i,t);
e_k(i,ts(t))..  r(t)*k(i,t) =e= (1 - be(i))*p(i,t)*x(i,t);
e_c(i,ts(t))..  p(i,t)*c(i,t) =e= sh(i)*y(t);
e_y(ts(t))..    y(t) =e= w(t)*ls(t) + r(t)*ks(t) + er(t)*ft(t);
e_ls(ts(t))..   sum(i, l(i,t)) =e= ls(t);
e_ks(ts(t))..   sum(i, k(i,t)) =e= ks(t);
e_p(ts(t))..    p('trd',t) =e= er(t);
e_ntr(ts(t))..  x('ntr',t) =e= c('ntr',t);
e_trd(ts(t))..  x('trd',t) + ft(t) =e= c('trd',t) + walras(t);
e_gdp(ts(t))..  gdpmp(t) =e= sum(i, p(i,t)*x(i,t));
e_rgdp(ts(t)).. rgdpmp(t) =e= sum(i, p0(i)*x(i,t));
Model cge / all /;

$ifthen %task%==Baseline
  p.l(i,t) = 1; x.l(i,t) = 50; l.l(i,t) = 50; k.l(i,t) = 40; c.l(i,t) = 50; w.l(t) = 0.5; r.l(t) = 0.5; y.l(t) = 90;
  p0(i) = 1; er.fx(t) = 1;
$else
  execute_load 'bau.gdx' p,x,l,k,c,w,r,y,er,gdpmp,rgdpmp,walras,be,sh,ls,ks,ft,p0;
* the baseline fixed the years it had solved
  option kill=x.lo, kill=x.up;
  er.fx(t) = er.l(t0) * %shock%;
$endif
p.lo(i,t) = 1e-6; l.lo(i,t) = 1e-6; k.lo(i,t) = 1e-6; w.lo(t) = 1e-6; r.lo(t) = 1e-6;

cge.holdfixed = 1;
loop(tt,
  option kill=ts; ts(tt) = yes;
  solve cge using cns;
  abort$(cge.modelstat <> 16 or cge.numequ <> cge.numvar) "not solved";
  x.fx(i,tt) = x.l(i,tt);
);
option kill=ts;
execute_unload '%out%.gdx';
"""


class WorkDir(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def run_gams(self, source, **settings):
        head = "".join(f"$setglobal {name} {value}\n" for name, value in settings.items())
        return run_gams(head + source, base_dir=str(self.dir))


class HandoffTests(WorkDir):
    """What a simulation needs from the baseline runtime and its GDX file."""

    def test_copied_runtime_records_each_scenario_in_its_own_context(self):
        for check_only in (False, True):
            with self.subTest(check_only=check_only):
                baseline = GAMSRuntime(check_only=check_only)
                baseline.run_source("""
                    Scalar target;
                    Variable x; Equation balance;
                    balance.. x =e= target;
                    Model scenario /balance/;
                """)
                first, second = copy.deepcopy(baseline), copy.deepcopy(baseline)
                for runtime, target in ((first, 1), (second, 2)):
                    runtime.run_source(f"target = {target}; solve scenario using lp minimizing x;")

                self.assertEqual(
                    [len(runtime.ctx.solves) for runtime in (baseline, first, second)],
                    [0, 1, 1],
                )
                for runtime, target in ((first, 1), (second, 2)):
                    record, = runtime.ctx.solves
                    self.assertIs(record.result, runtime.ctx.models["scenario"].last_result)
                    if not check_only:
                        self.assertAlmostEqual(record.result.primal[0], target)

    def test_empty_callable_recorder_is_used(self):
        class Sink(list):
            __call__ = list.append

        for check_only in (False, True):
            with self.subTest(check_only=check_only):
                sink = Sink()
                ctx = GAMSRuntime(check_only=check_only, record_solve=sink).run_source(
                    "Variable x; Equation e; e.. x =e= 1; Model m /e/; solve m using lp minimizing x;")
                self.assertEqual((len(sink), len(ctx.solves)), (1, 0))

    def test_everything_survives_and_past_years_can_be_released(self):
        self.run_gams(
            "Set t / 2014*2016 /; Singleton Set t0(t) / 2014 /; Alias (t, tf);\n"
            "Parameter g(t) / 2015 eps, 2016 3 /; Positive Variable x(t); Variable er(t);\n"
            "x.l(t) = 1.5 * t.pos; x.fx('2015') = 0.1 + 0.2; x.m('2016') = 7; er.fx(t) = 1 / 3;\n"
            "execute_unload 'bau.gdx';")
        ctx = self.run_gams(
            "Set t; Singleton Set t0(t);\n$gdxin bau\n$load t t0\n$gdxin\n"
            "Parameter g(t), seen(t), fixed; Positive Variable x(t); Variable er(t);\n"
            "execute_load 'bau', g,x,er; seen(t)$g(t) = 1; fixed = x.up('2015');\n"
            "option kill=x.lo, kill=x.up; er.fx(t) = er.l(t0) * 1.1;\n"
            "execute_unload 'sim.gdx';")
        self.assertEqual(set(ctx.params["seen"].values), {("2015",), ("2016",)})
        self.assertEqual(ctx.params["fixed"].get(()), 0.1 + 0.2)
        with GdxFile(self.dir / "sim.gdx") as file:
            x, er = file.load("x").records, file.load("er").records
            self.assertEqual(file.load("t0").subtype, "singleton")
        inf = float("inf")
        self.assertEqual(x, {("2014",): (1.5, 0, 0, inf, 1), ("2015",): (0.1 + 0.2, 0, 0, inf, 1), ("2016",): (4.5, 7, 0, inf, 1)})
        shocked = 1 / 3 * 1.1
        self.assertEqual(er, {(year,): (shocked, 0, shocked, shocked, 1) for year in ("2014", "2015", "2016")})


    def test_acronyms_are_matched_by_name(self):
        """Each program numbers its acronyms itself; the closure rule of MANAGE-WB is one."""
        self.run_gams("Set i / a, b, c /; Acronym red, green; Scalar rule; Parameter p(i); Variable x(i);\n"
                      "rule = green; p('a') = red; p('b') = 2; x.l('c') = green; execute_unload 'a.gdx';")
        reader = "Set i / a, b, c /; Acronym {}; Scalar rule, ok; Parameter p(i); Variable x(i);\n{}\n" \
                 "ok = (rule = green) + (p('a') = red) + (p('b') = 2) + (x.l('c') = green);"
        for load in ("execute_load 'a.gdx' rule, p, x;", "$gdxin a.gdx\n$load rule p x\n$gdxin"):
            with self.subTest(load=load):
                ctx = self.run_gams(reader.format("blue, Green, red", load))
                self.assertEqual(ctx.params["ok"].get(()), 4.0)
                # At execution time the program itself names the missing acronym first
                with self.assertRaisesRegex(OpenGAMSError, "acronym red is not declared|Undeclared symbol 'red'"):
                    self.run_gams(reader.format("green", load))

    def test_loaded_zero_replaces_the_data_of_a_scalar(self):
        """A scalar that is 0 has no record in the file, and still switches off a flag that is 1 by default."""
        self.run_gams("Set i / a, b /; Scalar flag / 1 /; Parameter p(i) / a 1 /; flag = 0; execute_unload 'f.gdx';")
        for mode in ("$onmulti", "$onmultir"):
            with self.subTest(mode=mode):
                ctx = self.run_gams(f"Set i / a, b /; Scalar flag / 1 /, seen; Parameter p(i) / b 3 /;\n{mode}\n"
                                    "$gdxin f\n$loaddc flag p\n$gdxin\n$ife flag=0 seen = 1;\n")
                self.assertEqual((ctx.params["flag"].get(()), ctx.params["seen"].get(())), (0.0, 1.0))
                self.assertEqual(ctx.params["p"].get(("b",)), 3.0 if mode == "$onmulti" else 0.0)

    def test_equation_gives_a_variable_its_dimension_before_the_first_solve(self):
        source = ("Set t / 1*3 /, k / a, b /, kt(k,t) / a.1, b.3 /; Variables w, two, s; Equations e(t), f;\n"
                  "e(t).. w(t) + sum(kt(k,t), two(kt)) =e= 0; f.. s =e= sum(t, w(t)); Model m / all /;\n")
        self.run_gams(source + "w.l(t) = t.pos; two.l(kt) = 5; s.l = 7; execute_unload 'w.gdx', w, two, s;")
        ctx = self.run_gams(source + "execute_load 'w.gdx', w, two, s;")
        self.assertEqual(ctx.vars["w"].level, {("1",): 1.0, ("2",): 2.0, ("3",): 3.0})
        self.assertEqual(ctx.vars["two"].level, {("a", "1"): 5.0, ("b", "3"): 5.0})
        self.assertEqual(ctx.vars["s"].level, {(): 7.0})
        with self.assertRaisesRegex(OpenGAMSError, "'s' has 0 dimension"):
            self.run_gams(source + "execute_load 'w.gdx', s=w;")

    def test_failed_load_changes_nothing(self):
        """As execute_load, a $load line stores all of its symbols or none."""
        self.run_gams("Set i / a, b, new /; Acronym red; Scalar s; Parameter q(i) / a 1, new 2 /, r(i) / new 5 /;\n"
                      "s = red; execute_unload 'a.gdx';")
        head = "Set i / a, b /; Parameter q(i) / b 3 /, r(i); Scalar s, t / 7 /;\n$onmulti\n$gdxin a.gdx\n$load q=q\n"
        for line, message in (("$loadr q r s", "acronym red is not declared"), ("$loadm t q s", "is not in the file"),
                              ("$load q s", "acronym red is not declared"), ("$loaddc s=t q", "is not in the file"),
                              ("$loaddc r", "Domain violation")):
            with self.subTest(line=line):
                pre = Preprocessor(base_dir=str(self.dir))
                states = []
                store = pre.symbols.all_or_nothing

                def snapshot():
                    table = pre.symbols
                    return copy.deepcopy((table.data, table.defined, list(table.labels.items()), table.domains,
                                          table.loaded_types, pre.result.loads))

                def spy(names):
                    states.append(snapshot())
                    return store(names)

                pre.symbols.all_or_nothing = spy
                with self.assertRaisesRegex(OpenGAMSError, message):
                    pre.run(head + line + "\n")
                self.assertEqual(len(states), 2)  # the good line, then the failing one
                self.assertEqual(snapshot(), states[-1])

    def test_acronyms_survive_load_and_unload_at_compile_time(self):
        self.run_gams("Set i / a, b /; Acronym red, green; Scalar s; Parameter p(i) / b 2 /; s = green; p('a') = red;\n"
                      "execute_unload 'a.gdx', i, s, p;")
        self.run_gams("Acronym green, blue, red; Set i; Scalar s; Parameter p(i);\n"
                      "$gdxin a.gdx\n$load i s p\n$gdxin\n$gdxout b.gdx\n$unload i s p\n$gdxout\n")
        ctx = self.run_gams("Acronym blue, red, green; Set i / a, b /; Scalar s, ok; Parameter p(i);\n"
                            "execute_load 'b.gdx', s, p; ok = (s = green) + (p('a') = red) + (p('b') = 2);")
        self.assertEqual(ctx.params["ok"].get(()), 3.0)


class LateDomainTests(WorkDir):
    """A domain inferred from an equation or from data gives way to a declared one, which is then enforced."""

    HEAD = ("Set i / u, v /, j / outside /, m(i,i) / u.v /; Variable w; Parameter q; Equation e, f;\n"
            "e(i).. w(i) * q(i) =e= 0;\n")

    def rejects(self, message, *lines):
        with self.subTest(lines=lines), self.assertRaisesRegex(OpenGAMSError, message):
            self.run_gams(self.HEAD + "\n".join(lines))

    def test_declared_domain_is_enforced(self):
        self.rejects("Domain violation for 'w'", "Positive Variable w(i);", "w.l('outside') = 5;")
        self.rejects("Domain violation for 'w'", "Positive Variable w(i) / outside.l 5 /;")
        self.rejects("Domain violation for 'q'", "Parameter q(i);", "q('outside') = 5;")
        self.rejects("Domain violation for 'q'", "$onmulti", "Parameter q(i) / u 3 /;", "q('outside') = 5;")
        ctx = self.run_gams(self.HEAD + "Positive Variable w(i); Parameter q(i); w.l('u') = 5; q(i) = 2;")
        self.assertEqual((ctx.vars["w"].domain, ctx.vars["w"].level), (["i"], {("u",): 5.0}))
        self.assertEqual((ctx.params["q"].domain, ctx.params["q"].values), (["i"], {("u",): 2.0, ("v",): 2.0}))

    def test_dimension_cannot_change(self):
        for line in ("Positive Variable w(i,i);", "Positive Variable w(m);", "Parameter q(i,i);", "Parameter q(i,i) / u.u 1 /;",
                     "Table q(i,i)\n   u\nu  1;"):
            self.rejects("changes its dimension", line)
        self.rejects("changes its dimension", "Variable x(i);", "Positive Variable x(i,i);")
        ctx = self.run_gams(self.HEAD + "Variable w2; Parameter q2;\nf.. sum(m, w2(m) * q2(m)) =e= 0;\n"
                            "Positive Variable w2(m); Parameter q2(m); w2.l(m) = 1; q2(m) = 2;")
        self.assertEqual((ctx.vars["w2"].level, ctx.params["q2"].values), ({("u", "v"): 1.0}, {("u", "v"): 2.0}))

    def test_declared_parameters_keep_their_dimension(self):
        """Counted in index positions: m(i,i) fills two. The records are not thrown away for the new ones."""
        for first, second in (("Parameter p(i); p('v') = 7;", "Parameter p(i,i) / u.u 1 /;"), ("Parameter p(i);", "Parameter p(m);"),
                              ("Parameter p(i);", "Parameter p(m) / u.v 1 /;"), ("Parameter p(i,i);", "Parameter p(i);"),
                              ("Parameter p(i); p('v') = 7;", "Table p(i,i)\n   u\nu  1;"), ("Parameter p(i);", "Scalar p / 3 /;"),
                              ("Parameter p(i);", "Parameter p / 3 /;"), ("Scalar p / 3 /;", "Parameter p(i) / u 1 /;"),
                              ("Scalar p / 0 /;", "Parameter p(i);"), ("Scalar p;", "Parameter p(i) / u 1 /;"),
                              ("Scalar p;", "Parameter p(i);"), ("Scalar p;", "Table p(i,i)\n   u\nu  1;"),
                              ("Parameter p(i);", "Scalar p;"), ("Parameter p(i); p('v') = 7;", "Scalar p;"),
                              ("Parameter p; Scalar p;", "Parameter p(i);")):
            for mode in ("", "$onmulti", "$onmultir"):
                with self.subTest(first=first, second=second, mode=mode):
                    runtime = GAMSRuntime(base_dir=str(self.dir))
                    with self.assertRaisesRegex(OpenGAMSError, "'p' changes its dimension|'p' already got its data"):
                        runtime.run_source("\n".join(("Set i / u, v /, m(i,i) / u.v /;", first, mode, second)))
                    if "p('v')" in first:
                        kept = runtime.ctx.params.get("p")  # the Rust engine keeps nothing of a refused program
                        self.assertFalse(kept and kept.values)
        for lines, values in (("Parameter p(m); Parameter p(i,i); p('u','v') = 2;", {("u", "v"): 2.0}),
                              ("Parameter p(i,i); Parameter p(m) / u.v 2 /;", {("u", "v"): 2.0}),
                              ("Parameter p; Parameter p(i) / u 1 /;", {("u",): 1.0}),
                              ("Scalar p; Scalar p; Parameter p; p = 3;", {(): 3.0}),
                              ("Parameter p; Scalar p; Parameter p / 3 /;", {(): 3.0}),
                              ("Parameter p(i) / u 1 /; Parameter p;", {("u",): 1.0})):
            with self.subTest(lines=lines):
                ctx = self.run_gams("Set i / u, v /, m(i,i) / u.v /;\n" + lines)
                self.assertEqual(ctx.params["p"].values, values)

    def test_existing_records_must_fit(self):
        self.rejects("Domain violation for 'w'", "w.up('outside') = 5;", "Positive Variable w(i);")
        self.rejects("Domain violation for 'q'", "q('outside') = 5;", "Parameter q(i);")
        with unittest.mock.patch("opengams.lang.evaluator.BLANKET_SIZE", 1):  # one default for the whole universe
            self.rejects("Domain violation for 'w'", "Alias (a,*);", "w.l(a) = 5;", "Positive Variable w(i);")
        ctx = self.run_gams(self.HEAD + "w.l('u') = 5; w.lo('v') = -1; Positive Variable w(i); Positive Variable w;")
        self.assertEqual((ctx.vars["w"].level, ctx.vars["w"].lower), ({("u",): 5.0}, {("v",): -1.0}))

    def test_domain_from_data_gives_way_too(self):
        self.run_gams("Set i / u, v /; Parameter p(i) / u 1 /; execute_unload 'p.gdx', p;")
        load = "Set i / u, v /, j / v /; Parameter p;\n$gdxin p.gdx\n$load p\n$gdxin\n"
        self.assertEqual(self.run_gams(load + "Parameter p(i); p('v') = 2;").params["p"].values, {("u",): 1.0, ("v",): 2.0})
        for lines in ("Parameter p(i); p('zz') = 1;", "Parameter p(j);"):
            with self.subTest(lines=lines), self.assertRaisesRegex(OpenGAMSError, "Domain violation for 'p'"):
                self.run_gams(load + lines)


@unittest.skipUnless(HAS_IPOPT, "IPOPT not installed")
class SmallEconomyTests(WorkDir):
    def simulate(self, name, shock):
        ctx = self.run_gams(SMALL_ECONOMY, task="Simulation", shock=shock, out=name)
        self.assertEqual(len(ctx.solves), 7)
        return levels(self.dir / f"{name}.gdx", "p", "x", "w", "y", "walras", *MACRO)

    def test_no_shock_and_numeraire_shock(self):
        self.run_gams(SMALL_ECONOMY, task="Baseline", out="bau")
        bau = levels(self.dir / "bau.gdx", "p", "x", "w", "y", "walras", *MACRO)
        self.assertGreater(bau["rgdpmp"][("2020",)] / bau["rgdpmp"][("2014",)], 1.1)
        self.assertNotAlmostEqual(bau["p"][("ntr", "2020")], bau["p"][("ntr", "2014")], places=3)
        for name, shock in (("none", 1.0), ("numtest", 1.1)):
            sim = self.simulate(name, shock)
            for symbol, factor in (("p", shock), ("w", shock), ("y", shock), ("gdpmp", shock), ("er", shock),
                                   ("x", 1.0), ("rgdpmp", 1.0)):
                self.assertEqual(set(sim[symbol]), set(bau[symbol]))
                for key, value in bau[symbol].items():
                    with self.subTest(scenario=name, symbol=symbol, key=key):
                        self.assertLess(abs(sim[symbol][key] / (factor * value) - 1.0), 1e-9)
            self.assertLess(max(map(abs, sim["walras"].values())), 1e-7)


# Runs one model file as the CLI does, then reports the time it took and checks every solve.
RUNNER = """
import json, sys, time
from opengams.ir import row_violations
from opengams.lang.runtime import GAMSRuntime
started = time.perf_counter()
name = sys.argv[1]
source = open(name, encoding="utf-8", errors="replace").read()
ctx = GAMSRuntime(filename=name, allow_exec=True).run_source(source)
seconds = time.perf_counter() - started
solves = [(s.model_name, s.problem.num_eqs, s.problem.num_vars, s.result.model_status.value,
           len(row_violations(s.problem, s.result.primal, 1e-7))) for s in ctx.solves if s.model_name.startswith("cge")]
json.dump({"seconds": seconds, "solves": solves}, open(sys.argv[2], "w"))
"""


@unittest.skipUnless(SOURCE, "OPENGAMS_MANAGE_WB_DIR is not set")
@unittest.skipUnless(HAS_IPOPT and HAS_OPENPYXL, "needs IPOPT and openpyxl")
class GhanaScenarioTests(unittest.TestCase):
    """Prepare SAM, Baseline 2015-2050, then ``none`` and ``numtest`` 2015-2030."""

    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="m6-")
        cls.addClassCleanup(temp.cleanup)
        cls.temp = Path(temp.name)
        cls.report = {}
        base = cls.temp / "base"
        shutil.copytree(SOURCE, base, ignore=shutil.ignore_patterns(".git", "GHA"))
        cls.finish("sam", cls.start("sam", base, "gtapSamV6.gms", "Prepare GTAP SAM", "Version=gtapData9",
                                    "regName=GHA", "QCPSolver=IPOPT"))
        cls.finish("bau", cls.start("bau", base, "run.gms", "Baseline", "RegGtapName=GHA",
                                    "bridgeFile=BaseBridge_GHA_GTAP_9", "lastYear=2100", "lastSimYear=2050",
                                    "shk_file=none", "nlpSolver=ipopt"))
        runs = {}
        for shock in ("none", "numtest"):  # independent of each other, so side by side
            shutil.copytree(base, cls.temp / shock)
            runs[shock] = cls.start(shock, cls.temp / shock, "run.gms", "Simulation", "RegGtapName=GHA", "bauFile=GHA_BaU",
                                    "lastSimYear=2030", f"shk_file={shock}", "outputGDX=on", "nlpSolver=ipopt")
        for shock, run in runs.items():
            cls.finish(shock, run)
        cls.bau = levels(base / "res" / "GHA" / "GHA_BaU.gdx", *MACRO, "xp")

    @classmethod
    def start(cls, name, root, model, *settings):
        subprocess.run([sys.executable, "mac/settings.py", *settings], cwd=root, check=True)
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}
        with open(cls.temp / f"{name}.log", "w") as log:
            run = subprocess.Popen([sys.executable, "-c", RUNNER, model, str(cls.temp / f"{name}.json")],
                                   cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
        cls.addClassCleanup(run.wait)
        cls.addClassCleanup(run.kill)
        return run

    @classmethod
    def finish(cls, name, run):
        if run.wait():
            raise AssertionError(f"{name} failed:\n" + (cls.temp / f"{name}.log").read_text(errors="replace")[-3000:])
        cls.report[name] = json.loads((cls.temp / f"{name}.json").read_text())
        print(f"{name}: {cls.report[name]['seconds']:.1f} s", file=sys.stderr)

    def test_every_year_solves_at_the_first_attempt(self):
        # A simulation keeps the baseline's labour productivity (chixFacL) and frees real GDP instead. MANAGE-WB
        # then fixes lambdaXFac of the 5 labour nests in 51 activities, and drops these e_lambdaXFac rows.
        for name, years, size in (("bau", 36, 9452), ("none", 16, 9452 - 5 * 51), ("numtest", 16, 9452 - 5 * 51)):
            with self.subTest(run=name):
                solves = self.report[name]["solves"]
                self.assertEqual(len(solves), years)
                for model, rows, columns, status, violated in solves:
                    self.assertEqual((rows, columns, status, violated), (size, size, ModelStatus.SOLVED.value, 0), model)

    def test_baseline_takes_less_than_ten_minutes(self):
        self.assertLess(self.report["bau"]["seconds"], 600)

    def compare(self, shock, **factors):
        """Largest relative error of each variable against the baseline times its factor, 2015-2030."""
        (output,) = (path for path in (self.temp / shock / "res" / "GHA").glob("*.gdx") if path.name != "GHA_BaU.gdx")
        found = levels(output, *factors)
        years = {str(year) for year in range(2015, 2031)}
        for name, factor in factors.items():
            errors = {}
            for key, value in self.bau[name].items():
                if key[-1] in years and abs(value) > 1e-6:
                    errors[key] = abs(found[name][key] / (factor * value) - 1.0)
            worst = max(errors, key=errors.get)
            print(f"{shock} {name}: max relative error {errors[worst]:.2e} at {worst}, {len(errors)} values", file=sys.stderr)
            with self.subTest(scenario=shock, variable=name):
                self.assertEqual({key[-1] for key in errors}, years)
                self.assertLess(errors[worst], 1e-6)

    def test_none_reproduces_the_baseline(self):
        self.compare("none", rgdpmp=1.0, gdpmp=1.0, er=1.0, xp=1.0)

    def test_numtest_raises_prices_and_no_quantity(self):
        self.compare("numtest", rgdpmp=1.0, gdpmp=1.1, er=1.1, xp=1.0)


if __name__ == "__main__":
    unittest.main()
