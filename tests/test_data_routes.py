"""The same rules on the different ways of data out of and into a program.

A rule that holds on one route and is forgotten on another loses data without a message. The matrices cover GDX and
OGDX files, embedded Python and Connect; CSV, Excel, gdxxrw, projections and execute_loadpoint have tests elsewhere.
"""

import contextlib
import io
import os
import tempfile
import unittest

from opengams import run_gams
from opengams.cli import main
from opengams.errors import OpenGAMSError
from opengams.gdx.exchange import open_data
from opengams.gdx.model import ACRONYM, fold_label, special_name
from opengams.gdx.ogdx import load_ogdx, save_ogdx
from opengams.lang.runtime import ExecutionContext

BLUE, RED = ACRONYM, 2 * ACRONYM  # as content() declares them
# Labels that differ only in the case of Ä, texts, a singleton set, all special values, acronyms, types, bounds and scales
DATA = """$onUndf
Acronym red, blue;
Set i 'a set' / 'Ä' upper, 'ä', Bb 'NA' /; Singleton Set o 'one' / 'ä' it /; Set oo(o) / 'ä' /;
Parameter p(*) 'par' / c inf, bB eps, d -inf, 'ä' undf, 'Ä' na, f 1.5 /, a(*) / x blue, y red /; Scalar s / eps /, z / 0 /;
"""
LEVELS = """Positive Variable x(i) 'var'; Equation e(i); e(i).. x(i) =g= 1;
x.l('Ä') = eps; x.up('ä') = 5; x.m('Bb') = eps; x.scale('Bb') = 7; e.l('Ä') = 2; e.up('ä') = 3; e.scale('Bb') = 4;
"""
# Kind, type, domain and records of each symbol: kind, type and domain as declared, records in the order of the labels
EXPECTED = {
    "i": ("set", "", ["*"], [("Ä", "upper"), ("ä", ""), ("bb", "NA")]),
    "o": ("set", "singleton", ["*"], [("ä", "it")]),
    "oo": ("set", "", ["o"], [("ä", "")]),
    "p": ("par", "", ["*"], [("Ä", ["NA"]), ("ä", ["UNDEF"]), ("bb", ["EPS"]), ("c", ["INF"]), ("d", ["-INF"]), ("f", [1.5])]),
    "s": ("par", "", [], [("", ["EPS"])]),
    "z": ("par", "", [], []),  # which means 0
    "a": ("par", "", ["*"], [("x", [BLUE]), ("y", [RED])]),
    "x": ("var", "positive", ["i"], [
        ("Ä", ["EPS", 0.0, 0.0, "INF", 1.0]), ("ä", [0.0, 0.0, 0.0, 5.0, 1.0]), ("bb", [0.0, "EPS", 0.0, "INF", 7.0])]),
    "e": ("equ", "g", ["i"], [
        ("Ä", [2.0, 0.0, 0.0, "INF", 1.0]), ("ä", [0.0, 0.0, 0.0, 3.0, 1.0]), ("bb", [0.0, 0.0, 0.0, "INF", 4.0])]),
}
READER = "$onUndf\nAcronym blue, red;\nSet i; Singleton Set o; Set oo(o); Parameter p(*), a(*); Scalar s, z;\n"
READER_LEVELS = "Positive Variable x(i); Equation e(i); e(i).. x(i) =g= 1;\n"
SETS_AND_PARAMETERS, EVERYTHING = "i o oo p s z".split(), "i o oo p s z a x e".split()


class Routes(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = folder.name

    def run_gams(self, source):
        return run_gams(source, base_dir=self.dir, allow_exec=True)

    def path(self, name):
        return os.path.join(self.dir, name)

    def check(self, name, symbols, lost=()):
        """The file holds the symbols as in EXPECTED; those in ``lost`` were declared over ``*``."""
        file = open_data(self.path(name))
        self.addCleanup(file.close)
        file.acronyms = ["blue", "red"]
        found = {symbol.name.lower(): (symbol.kind, symbol.subtype if symbol.kind != "par" else "", [d.lower() for d in symbol.domain], [
            (".".join(map(fold_label, key)), value if isinstance(value, str) else [
                special_name(v) or v for v in (value if isinstance(value, tuple) else (value,))])
            for key, value in symbol.records.items()]) for symbol in map(file.load, symbols)}
        expected = {symbol: EXPECTED[symbol] for symbol in symbols}
        for symbol in lost:
            kind, subtype, _, records = expected[symbol]
            expected[symbol] = (kind, subtype, ["*"], records)
        self.maxDiff = None
        self.assertEqual(found, expected)


class KeepTest(Routes):
    """Nothing gets lost."""

    def test_ways_out(self):
        self.run_gams(DATA + LEVELS + "execute_unload 'all.gdx';")
        with open(self.path("m.gms"), "w", encoding="utf-8") as model:
            model.write(DATA + LEVELS)

        def cli(*arguments):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main([arguments[0], self.path("m.gms"), *arguments[1:]]), 0)

        few, every = SETS_AND_PARAMETERS, EVERYTHING
        connect = "- GAMSReader: {symbols: [%s]}\n- GDXWriter: {file: out.gdx}\n" % ", ".join(f"{{name: {n}}}" for n in few)
        plain = DATA.replace("a(*) / x blue, y red /", "a(*)")  # only data without acronyms
        for route, name, symbols, write in (
            ("execute_unload", "out.gdx", every, lambda: self.run_gams(DATA + LEVELS + "execute_unload 'out.gdx', " + ",".join(every) + ";")),
            ("execute_unload", "out.json", every, lambda: self.run_gams(DATA + LEVELS + "execute_unload 'out.json';")),
            ("execute_unload, list", "out.json", every,
             lambda: self.run_gams(DATA + LEVELS + "execute_unload 'out.json', " + ",".join(every) + ";")),
            ("save_ogdx", "out.json", every, lambda: save_ogdx(self.run_gams(DATA + LEVELS), self.path("out.json"))),
            ("run --ogdx", "out.gdx", every, lambda: cli("run", "-q", "--ogdx", self.path("out.gdx"))),
            ("run --ogdx", "out.json", every, lambda: cli("run", "-q", "--ogdx", self.path("out.json"))),
            ("export", "out.json", every, lambda: cli("export", "--format", "json", "-o", self.path("out.json"))),
            ("$unload", "out.gdx", few, lambda: self.run_gams(f"{plain}$gdxout out.gdx\n$unload\n$gdxout\n")),
            ("$unload, list", "out.gdx", few, lambda: self.run_gams(f"{plain}$gdxout out.gdx\n$unload {' '.join(few)}\n$gdxout\n")),
            ("Connect", "out.gdx", few, lambda: self.run_gams(f"{DATA}embeddedCode Connect:\n{connect}endEmbeddedCode\n")),
            ("$ Connect", "out.gdx", few, lambda: self.run_gams(f"{plain}$onEmbeddedCode Connect:\n{connect}$offEmbeddedCode\n")),
            ("gams.transfer", "out.gdx", few, lambda: self.run_gams(
                f"{plain}execute_unload 'in.gdx';\nembeddedCode Python:\nimport gams.transfer as gt\n"
                "gt.Container('in.gdx').write('out.gdx', eps_to_zero=False)\nendEmbeddedCode\n")),
        ):
            with self.subTest(route=route, file=name):
                write()
                self.check(name, symbols)
                os.unlink(self.path(name))

    def test_ways_in(self):
        self.run_gams(DATA + LEVELS + "execute_unload 'all.gdx'; execute_unload 'all.json';")
        self.run_gams(DATA.replace("a(*) / x blue, y red /", "a(*)") + "execute_unload 'few.gdx';")
        few, every, declared = SETS_AND_PARAMETERS, EVERYTHING, READER + READER_LEVELS
        listed, words = ",".join(every), " ".join(every)
        connect = ("- GDXReader: {file: few.gdx, symbols: [%s]}\n- GAMSWriter: {writeAll: True}\n" % ", ".join(f"{{name: {n}}}" for n in few))
        python = ("gams.epsAsZero = False\ndb = gams.ws.add_database_from_gdx('few.gdx')\n"
                  "for n in ('i', 'o', 'oo'): gams.set(n, [(r.key(0), r.text) for r in db[n]])\n"
                  "gams.set('p', [(r.key(0), r.value) for r in db['p']])\nfor n in ('s', 'z'): gams.set(n, [r.value for r in db[n]])\n")
        routes = [
            ("Connect", few, f"{READER}embeddedCode Connect:\n{connect}endEmbeddedCode\n"),
            ("$ Connect", few, f"{READER}$onEmbeddedCode Connect:\n{connect}$offEmbeddedCode\n"),
            ("gams.set", few, f"{READER}embeddedCode Python:\n{python}endEmbeddedCode {' '.join(few)}\n"),
            ("$ gams.set", few, f"{READER}$onEmbeddedCode Python:\n{python}$offEmbeddedCode {' '.join(few)}\n"),
        ]
        for file in ("all.gdx", "all.json"):
            opened = f"{declared}$gdxin {file}\n"
            routes += [
                (f"execute_load {file}", every, f"{declared}execute_load '{file}', {listed};"),
                (f"execute_loaddc {file}", every, f"{declared}execute_loaddc '{file}', {listed};"),
                (f"execute_load {file}, no list", every, f"$onUndf\nAcronym blue, red; execute_load '{file}';"),
                (f"$load {file}", every, f"{opened}$load {words}\n"), (f"$loaddc {file}", every, f"{opened}$loaddc {words}\n"),
                (f"$loadm {file}", every, f"{opened}$loadm {words}\n"), (f"$loadr {file}", every, f"{opened}$loadr {words}\n"),
            ]
        for route, symbols, source in routes:
            with self.subTest(route=route):
                self.run_gams(source + "\nexecute_unload 'out.gdx';")
                self.check("out.gdx", symbols, lost=["oo", "x", "e"] if "no list" in route else ())
        for route, ctx in (("load_ogdx, fresh", ExecutionContext()), ("load_ogdx, program", self.run_gams(declared))):
            with self.subTest(route=route):
                load_ogdx(ctx, self.path("all.json"))
                self.assertEqual(dict(ctx.vars["x"].level), {("Ä",): 0.0, ("ä",): 0.0, ("bb",): 0.0})  # none is left out
                save_ogdx(ctx, self.path("out.json"))
                self.check("out.json", every)


class LoadCase(Routes):
    def routes(self, declared, names, *, off=False, check=False, merge=False):
        """(route, program or function) for loading ``names`` from data.gdx or data.json."""
        now, before = ("option strictSingleton = 0;\n", "$offStrictSingleton\n") if off else ("", "")
        dc, listed, words = "dc" * check, ", ".join(names), " ".join(names)
        for file in ("data.gdx", "data.json"):
            if not merge:
                yield f"execute_load{dc} {file}", f"{declared}{now}execute_load{dc} '{file}', {listed};"
            yield f"$load{dc} {file}", f"{before}{declared}\n$gdxin {file}\n$load{dc}{'m' * merge} {words}\n"
            writer = "".join(["domainCheckType: checked, " * check, "mergeType: merge, " * merge])
            code = "Connect:\n- GDXReader: {file: %s}\n- GAMSWriter: {%ssymbols: [%s]}\n" % (
                file, writer, ", ".join(f"{{name: {n}}}" for n in names))
            yield f"Connect {file}", f"{declared}{now}embeddedCode {code}endEmbeddedCode\n"
            yield f"$ Connect {file}", f"{before}{declared}\n$onEmbeddedCode {code}$offEmbeddedCode\n"
        extra = ", mergeType='merge'" * merge + ", domCheck='checked'" * check
        code = "Python:\ndb = gams.ws.add_database_from_gdx('data.gdx')\n" + "".join(
            f"gams.set('{n}', [(*r.keys, r.{'text' if n == 's' else 'value'}) for r in db['{n}']]{extra})\n" for n in names)
        yield "gams.set", f"{declared}{now}embeddedCode {code}endEmbeddedCode {words}\n"
        yield "$ gams.set", f"{before}{declared}\n$onEmbeddedCode {code}$offEmbeddedCode {words}\n"

        def load():
            ctx = self.run_gams(declared + now)
            before = repr(ctx)
            try:
                load_ogdx(ctx, self.path("data.json"), names)
            except OpenGAMSError:
                self.assertEqual(repr(ctx), before)
                raise
            return ctx

        if not merge:
            yield "load_ogdx", load

    def write(self, source, names):
        self.run_gams(f"{source} execute_unload 'data.gdx', {names}; execute_unload 'data.json', {names};")

    def go(self, program):
        return program() if callable(program) else self.run_gams(program)

    def each_refuses(self, message, declared, names, skip=(), **options):
        for route, program in self.routes(declared, names, **options):
            if not route.startswith(tuple(skip)):
                with self.subTest(route=route, declared=declared), self.assertRaisesRegex(OpenGAMSError, message):
                    self.go(program)

    def each_gives(self, elements, values, declared, names, skip=(), **options):
        for route, program in self.routes(declared, names, **options):
            if not route.startswith(tuple(skip)):
                with self.subTest(route=route, declared=declared):
                    ctx = self.go(program)
                    self.assertEqual((ctx.sets["s"].elements, ctx.params["p"].values), (elements, values))


class RefuseTest(LoadCase):
    """What does not fit is refused, or cut and filtered where the program asks for it."""

    def test_singleton_sets(self):
        self.write("Set s / b, a /; Parameter p(s) / b 1, a 2 /;", "s, p")
        declared, merged = "Singleton Set s; Parameter p(s);", "Singleton Set s / a /; Parameter p(s);"
        self.each_refuses("more than one element", declared, ["s", "p"])
        self.each_refuses("more than one element", merged, ["s"], merge=True)
        self.each_refuses("Domain violation", declared, ["s", "p"], off=True, check=True)
        self.each_refuses("Domain violation", merged, ["s", "p"], off=True, check=True, merge=True)
        for names in (["s", "p"], ["p", "s"]):
            self.each_gives([("b",)], {("b",): 1.0}, declared, names, off=True, skip=["load_ogdx"])  # which always checks
            self.each_gives([("a",)], {("a",): 2.0}, merged, names, off=True, merge=True)

    def test_domains(self):
        self.write("Set j / b, 'B', 'é', 'É' /; Parameter p(*) / b 1, 'é' 2, 'É' 3 /;", "p")
        declared = "Set s / B, 'É' /; Parameter p(s);"
        self.each_refuses("Domain violation.*'é'", declared, ["p"], check=True)
        self.each_gives([("b",), ("É",)], {("b",): 1.0, ("É",): 3.0}, declared, ["p"], skip=["load_ogdx"])

    def test_symbols_that_do_not_fit(self):
        self.write("Set j / b, c /; Parameter p(j) / b 1 /;", "p")
        self.each_refuses("dimension|index|labels", "Set s / b /; Parameter p(s,s);", ["p"])
        self.each_refuses("is a variable|declared as variable|numeric value", "Variable p(*);", ["p"])
        self.each_refuses("is not in|not found|no symbol", "Parameter q;", ["q"])
        # the tuples with a value, where GAMS allows it
        self.each_refuses("is a set|declared as set|explanatory text", "Set p;", ["p"], skip=["execute_load", "$load"])

    def test_acronyms_that_the_program_does_not_declare(self):
        self.write("Acronym red; Parameter p(*) / a red /;", "p")
        self.each_refuses("acronym red is not declared", "Acronym blue; Parameter p(*);", ["p"])

    def test_empty_symbols_of_another_dimension(self):
        kinds = {"Set": "/ a.b /", "Parameter": "/ a.b 99 /", "Variable": "/ a.b.l 99 /", "Equation": "/ a.b.l 99 /"}
        for kind, data in kinds.items():
            self.write(f"{kind} p(*);", "p")
            self.each_refuses("has 2 dimension", f"{kind} p(*,*);", ["p"], skip=["gams.set", "$ gams.set"])  # which gives no records
            for file in ("data.gdx", "data.json"):
                ctx = self.run_gams(f"{kind} p(*,*) {data};")
                before = repr(ctx)
                for load in ("execute_load", "execute_loaddc", "$loadr"):
                    call = f"\n$gdxin {file}\n$loadr p\n" if load == "$loadr" else f"{load} '{file}', p;"
                    with self.subTest(kind=kind, file=file, load=load), self.assertRaisesRegex(OpenGAMSError, "has 2 dimension"):
                        self.run_gams(f"{kind} p(*,*) {data}; {call}")
            with self.subTest(kind=kind), self.assertRaisesRegex(OpenGAMSError, "has 2 dimension"):
                load_ogdx(ctx, self.path("data.json"))
            self.assertEqual(repr(ctx), before)

    def test_names_that_are_taken(self):
        self.write("Parameter p(*) / a 3 /;", "p")
        for declared, kind in (("Acronym p;", "acronym"), ("Set i; Alias (i,p);", "alias"), ("Model p / all /;", "model")):
            ctx = self.run_gams(declared)
            for route, load in (("load_ogdx", lambda: load_ogdx(ctx, self.path("data.json"))),
                                ("execute_load", lambda: self.run_gams(f"{declared} execute_load 'data.json';"))):
                with self.subTest(route=route, kind=kind), self.assertRaisesRegex(OpenGAMSError, f"already declared as {kind}"):
                    load()
            self.assertEqual(ctx.params, {})
        self.write("Acronym red; Parameter q(*) / a red /;", "q")
        with self.assertRaisesRegex(OpenGAMSError, "'red' is already declared as set"):
            load_ogdx(self.run_gams("Set red;"), self.path("data.json"))


class ConsistentTest(LoadCase):
    """After a load no set lacks a label that a symbol over it has."""

    def test_subset_of_a_singleton_set(self):
        self.write("Set s / a, b /; Set t(s) / b /;", "s, t")
        self.each_refuses("Domain violation loading 't'", "Singleton Set s; Set t(s);", ["s", "t"], off=True, check=True,
                          skip=["gams.set", "$ gams.set"])  # written for a set s and a parameter

    def test_several_symbols_that_fill_a_set(self):
        self.write("Parameter q(*) / c 3, a 4 /, p(*) / b 1 /; Set t(*) / c /;", "p, q, t")
        for file in ("data.gdx", "data.json"):
            for load in (f"execute_load '{file}', t, p, q;", f"execute_loaddc '{file}', t, p, q;", f"\n$gdxin {file}\n$loadr t p q\n"):
                with self.subTest(load=load):
                    ctx = self.run_gams(f"Set s; Set t(s); Parameter p(s<), q(s<); {load} execute_unload 'out.json'; execute_loaddc 'out.json';")
                    self.assertEqual((sorted(ctx.sets["s"].elements), ctx.sets["t"].elements), ([("a",), ("b",), ("c",)], [("c",)]))
                    self.assertEqual((ctx.params["p"].values, ctx.params["q"].values), ({("b",): 1.0}, {("a",): 4.0, ("c",): 3.0}))
        # GAMS wants $onMulti for it at compile time
        head = "Set s; Parameter p(s<), q(s<);\n$gdxin data.gdx\n"
        with self.assertRaisesRegex(OpenGAMSError, "implicit set 's' already has data"):
            self.run_gams(f"{head}$load p q\n")
        self.assertEqual(len(self.run_gams(f"{head}$onMulti\n$load p q\n").sets["s"].elements), 3)

    def test_several_symbols_that_fill_a_singleton_set(self):
        self.write("Parameter p(*) / a 1 /, q(*) / b 2 /;", "p, q")
        head = "Singleton Set s; Parameter p(s<), q(s<);\n"
        for file in ("data.gdx", "data.json"):
            for source, message in ((f"{head}execute_load '{file}', p, q;", "more than one element"),
                                    (f"{head}$gdxin {file}\n$loadr p q\n", "more than one element"),
                                    (f"{head}option strictSingleton = 0; execute_loaddc '{file}', p, q;", "Domain violation loading 'q'")):
                with self.subTest(source=source), self.assertRaisesRegex(OpenGAMSError, message):
                    self.run_gams(source)
            for source in (f"{head}option strictSingleton = 0; execute_load '{file}', p, q;",
                           f"$offStrictSingleton\n{head}$gdxin {file}\n$loadr p q\n"):
                with self.subTest(source=source):
                    ctx = self.run_gams(source + "\nexecute_unload 'out.json'; execute_loaddc 'out.json';")
                    self.assertEqual((ctx.sets["s"].elements, ctx.params["p"].values, ctx.params["q"].values), ([("a",)], {("a",): 1.0}, {}))

    def test_sets_that_would_filter_each_other(self):
        self.write("Parameter p(*,*) / a.x 1 /, q(*,*) / b.x 1 /;", "p, q")
        for load in ("execute_load 'data.gdx', p, q;", "\n$gdxin data.gdx\n$loadr p q\n"):
            with self.subTest(load=load), self.assertRaisesRegex(OpenGAMSError, "depend on each other"):
                self.run_gams(f"Set i, j; Parameter p(i,j<), q(i<,j); {load}")

    def test_a_new_symbol_over_a_set_with_other_elements(self):
        self.write("Set i / a, b /; Parameter p(i) / a 1 /, q(i) / b 2 /;", "i, p, q")
        ctx = self.run_gams("Set i / a /;")
        load_ogdx(ctx, self.path("data.json"), ["p", "q"])
        self.assertEqual([(ctx.params[n].domain, ctx.params[n].values) for n in "pq"], [(["i"], {("a",): 1.0}), (["*"], {("b",): 2.0})])


class SingletonOrderTest(LoadCase):
    """Of several elements, a singleton set takes the first in the order of the labels, not of the data."""

    def test_everywhere(self):
        self.write("Set x / 2, 1 /; Parameter q(x) / 2 2, 1 1 /;", "x, q")
        now, before = "option strictSingleton = 0;", "$offStrictSingleton\n"
        head = "Set i / 1, 2 /; Singleton Set ii(i)"
        for source in (
            f"set i /1,2/\n{before}singleton set ii(i) /2,1/;",  # the example of UG_DollarControlOptions, $offStrictSingleton
            f"{before}$onMulti\n{head} / 2 /; Singleton Set ii / 1 /;",
            f"{head}; {now} ii(i) = yes;",
            f"{head}; {now} Set k(i,*) / 2.a, 1.b /; option ii < k;",
            f"{before}{head};\n$gdxin data.gdx\n$load ii=x\n",
            f"{before}{head};\n$gdxin data.json\n$load ii=x\n",
            f"{before}{head} / 2 /;\n$gdxin data.gdx\n$loadm ii=x\n",
            f"{before}{head}; Parameter q(ii<);\n$gdxin data.gdx\n$load q\n",
            f"{head}; {now} execute_load 'data.gdx', ii=x;",
            f"{head}; {now} execute_load 'data.json', ii=x;",
            f"{head}; Parameter q(ii<); {now} execute_load 'data.gdx', q;",
        ):
            with self.subTest(source=source):
                self.assertEqual(self.run_gams(source).sets["ii"].elements, [("1",)])
        ctx = self.run_gams(f"Set i / 1, 2 /; Singleton Set x(i); {now}")
        load_ogdx(ctx, self.path("data.json"), ["x"])
        self.assertEqual(ctx.sets["x"].elements, [("1",)])

    def test_export(self):
        for out in ("$gdxout off.gdx\n$unload ii\n$gdxout\n", "execute_unload 'off.gdx', ii;"):
            with self.subTest(out=out):
                self.run_gams(f"set i /1,2/;\n$offStrictSingleton\nsingleton set ii(i) /2,1/;\n{out}")
                file = open_data(self.path("off.gdx"))
                self.addCleanup(file.close)
                self.assertEqual((file.load("ii").subtype, file.load("ii").records), ("singleton", {("1",): ""}))


if __name__ == "__main__":
    unittest.main()
