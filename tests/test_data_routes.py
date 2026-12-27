"""Every rule about exchanged data on every route: rows are rules, columns are ways out of and into a program.

A rule that holds on one route and is forgotten on another loses data without a message, so each cell is a test.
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
from opengams.gdx.model import fold_label, special_name
from opengams.gdx.ogdx import load_ogdx, save_ogdx
from opengams.lang.runtime import ExecutionContext

# Labels that differ only in the case of Ä, texts, a singleton set, all special values, acronyms, types, bounds and scales
DATA = """$onUndf
Acronym red, blue;
Set i 'a set' / 'Ä' upper, 'ä', Bb 'NA' /; Singleton Set o 'one' / 'ä' it /; Set oo(o) / 'ä' /;
Parameter p(*) 'par' / 'Ä' na, 'ä' undf, bB eps, c inf, d -inf, f 1.5 /, a(*) / x blue, y red /; Scalar s / eps /, z / 0 /;
"""
LEVELS = """Positive Variable x(i) 'var'; Equation e(i); e(i).. x(i) =g= 1;
x.l('Ä') = eps; x.up('ä') = 5; x.m('Bb') = eps; x.scale('Bb') = 7; e.l('Ä') = 2; e.up('ä') = 3; e.scale('Bb') = 4;
"""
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

    def content(self, name, symbols):
        """All that a file says about the symbols but their texts, which a reading program declares itself."""
        file = open_data(self.path(name))
        try:
            file.acronyms = ["blue", "red"]
            found = [file.load(symbol) for symbol in symbols]
        finally:
            file.close()
        return {s.name.lower(): (s.kind, s.dim, s.subtype, {
            tuple(map(fold_label, key)): value if isinstance(value, str) else [
                special_name(v) or v for v in (value if isinstance(value, tuple) else (value,))]
            for key, value in s.records.items()}) for s in found}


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
                self.assertEqual(self.content(name, symbols), self.content("all.gdx", symbols))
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
                self.assertEqual(self.content("out.gdx", symbols), self.content("all.gdx", symbols))
        for route, ctx in (("load_ogdx, fresh", ExecutionContext()), ("load_ogdx, program", self.run_gams(declared))):
            with self.subTest(route=route):
                load_ogdx(ctx, self.path("all.json"))
                save_ogdx(ctx, self.path("out.json"))
                self.assertEqual(self.content("out.json", every), self.content("all.gdx", every))


class RefuseTest(Routes):
    """What does not fit is refused, or cut and filtered where the program asks for it."""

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
        self.each_refuses("is a variable|variable in the program|numeric value", "Variable p(*);", ["p"])
        self.each_refuses("is not in|not found|no symbol", "Parameter q;", ["q"])
        # the tuples with a value, where GAMS allows it
        self.each_refuses("is a set|set in the program|explanatory text", "Set p;", ["p"], skip=["execute_load", "$load"])

    def test_acronyms_that_the_program_does_not_declare(self):
        self.write("Acronym red; Parameter p(*) / a red /;", "p")
        self.each_refuses("acronym red is not declared", "Acronym blue; Parameter p(*);", ["p"])


if __name__ == "__main__":
    unittest.main()
