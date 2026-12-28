"""The ``gams`` object seen by embedded Python code."""

import math
import os
import sys
import tempfile
import types
import unittest
from dataclasses import replace

from opengams.errors import NotSupportedError, OpenGAMSError
from opengams.gdx.binary import write_gdx
from opengams.gdx.model import EPS, NA, GdxSymbol, is_eps, is_na
from opengams.lang.embedded import EmbeddedPython

INF = math.inf


class Store:
    def __init__(self, *symbols):
        self.symbols = {s.name.lower(): s for s in symbols}
        self.loaded = []

    def names(self):
        return [s.name for s in self.symbols.values()]

    def symbol(self, name, records=True):
        symbol = self.symbols.get(name.lower())
        if symbol is None or not records:
            return symbol and replace(symbol, records={})
        self.loaded.append(symbol.name)
        return symbol


def S(name, dim=1, records=None, text=""):
    records = records or {}
    if not isinstance(records, dict):
        records = {(k,) if isinstance(k, str) else k: "" for k in records}
    return GdxSymbol(name, "set", dim, text, ["*"] * dim, records=records)


def P(name, dim=0, records=None):
    return GdxSymbol(name, "par", dim, domain=["*"] * dim, records=records or {})


def V(name, dim, records, subtype="free"):
    return GdxSymbol(name, "var", dim, "a variable", ["i", "j"][:dim], subtype, records)


def E(name, dim, records, subtype="l"):
    return GdxSymbol(name, "equ", dim, "", ["i", "j"][:dim], subtype, records)


def sample():
    return Store(
        S("i", records={("i1",): "text 1", ("I2",): ""}, text="the i"),
        S("j", 2, [("a", "b")]),
        GdxSymbol("ii", "alias", 1, alias_of="i"),
        P("p0", records={(): 3.5}),
        P("p1", 1, {("i1",): 1.0, ("I2",): EPS}),
        P("p2", 2, {("i1", "j1"): NA, ("i1", "j2"): -INF}),
        P("z"),
        V("x", 2, {("i1", "j1"): (2.0, 0.5, 0.0, 2.0, 1.0), ("i1", "j2"): (0.0, 0.0, -INF, INF, 1.0)}),
        V("v0", 0, {}),
        E("e", 1, {("i1",): (5.0, 1.0, -INF, 4.0, 1.0)}),
    )


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = os.path.realpath(temp.name)
        self.log = []
        self.use(sample())

    def use(self, store, **kwargs):
        self.store = store
        self.py = EmbeddedPython(store, self.dir, self.dir, "/sys/dir", self.log.append, **kwargs)

    def run_code(self, code, env=None, **kwargs):
        return self.py.run(code, env or {}, **kwargs)

    def value(self, expression):
        self.run_code(f"result = {expression}")
        return self.py._namespace["result"]

    def fails(self, code, pattern, kind=OpenGAMSError):
        with self.assertRaisesRegex(kind, pattern) as caught:
            self.run_code(code)
        return caught.exception


class GetTests(Case):
    def test_auto_formats(self):
        self.assertEqual(self.value("list(gams.get('i'))"), ["i1", "I2"])
        self.assertEqual(self.value("list(gams.get('II'))"), ["i1", "I2"])  # alias, any case
        self.assertEqual(self.value("list(gams.get('j'))"), [("a", "b")])
        self.assertEqual(self.value("list(gams.get('p0'))"), [3.5])
        self.assertEqual(self.value("list(gams.get('z'))"), [0.0])
        self.assertEqual(self.value("list(gams.get('p1'))"), [("i1", 1.0), ("I2", 0.0)])
        self.assertEqual(self.value("list(gams.get('v0'))"), [(0.0, 0.0, -INF, INF, 1.0)])
        self.assertEqual(self.value("list(gams.get('e'))"), [("i1", (5.0, 1.0, -INF, 4.0, 1.0))])
        self.assertEqual(self.value("list(gams.get('x'))")[0], (("i1", "j1"), (2.0, 0.5, 0.0, 2.0, 1.0)))

    def test_explicit_formats(self):
        get = "list(gams.get({}))"
        self.assertEqual(self.value(get.format("'x', keyFormat=KeyFormat.FLAT"))[0],
                         ("i1", "j1", (2.0, 0.5, 0.0, 2.0, 1.0)))
        self.assertEqual(self.value(get.format("'e', keyFormat=KeyFormat.FLAT, valueFormat=ValueFormat.FLAT")),
                         [("i1", 5.0, 1.0, -INF, 4.0, 1.0)])
        self.assertEqual(self.value(get.format("'i', valueFormat=ValueFormat.FLAT")), [("i1", "text 1"), ("I2", "")])
        self.assertEqual(self.value(get.format("'p1', keyFormat=KeyFormat.TUPLE, valueFormat=ValueFormat.TUPLE"))[0],
                         (("i1",), (1.0,)))
        self.assertEqual(self.value(get.format("'p1', keyFormat=KeyFormat.SKIP")), [1.0, 0.0])
        self.assertEqual(self.value(get.format("'p0', recordFormat=RecordFormat.TUPLE")), [(3.5,)])
        self.fails("gams.get('x', recordFormat=RecordFormat.FLAT)", "RecordFormat.FLAT")
        self.fails("gams.get('i', keyFormat='nested')", "invalid KeyFormat")
        self.fails("gams.get('i', keyType=KeyType.INT)", "label indexes", NotSupportedError)
        self.fails("gams.getUel(1)", "label indexes", NotSupportedError)
        self.fails("gams.get('nosuch')", "no symbol named 'nosuch'")

    def test_iterable(self):
        self.run_code("s = gams.get('i')\nresult = (len(s), list(s), list(s), 'I2' in s, 'i2' in s)")
        self.assertEqual(self.py._namespace["result"], (2, ["i1", "I2"], ["i1", "I2"], True, False))

    def test_special_values(self):
        values = self.value("[v for k1, k2, v in gams.get('p2', keyFormat=KeyFormat.FLAT)]")
        self.assertTrue(math.isnan(values[0]))
        self.assertEqual(values[1], -INF)
        self.run_code("gams.epsAsZero = False\nresult = dict(gams.get('p1'))['I2']")
        self.assertEqual(self.py._namespace["result"], 4.94066e-324)
        self.run_code("gams.set('p1', [('a', 4.94066e-324), ('b', float('nan')), ('c', 1e300), ('d', -0.0),"
                      " ('e', float('inf'))])")
        a, b, c, d, e = self.py.output("p1").records.values()
        self.assertTrue(is_eps(a) and is_na(b) and math.isnan(c) and not is_na(c))
        self.assertFalse(is_eps(d))
        self.assertEqual(e, INF)
        self.assertEqual(self.value("gams.db['p2'].first_record().value != gams.db['p2'].first_record().value"), True)


class SetTests(Case):
    def stored(self, code, name):
        self.run_code(code)
        return self.py.output(name).records

    def test_set_formats(self):
        self.assertEqual(self.stored("gams.set('i', ['a', ('b',), ('c', 'text'), (('d',), ('t2',))])", "i"),
                         {("a",): "", ("b",): "", ("c",): "text", ("d",): "t2"})
        self.assertEqual(self.stored("gams.set('j', [('a', 'b'), (('c', 'd'), 'x'), ('e', 'f', ('y',))])", "j"),
                         {("a", "b"): "", ("c", "d"): "x", ("e", "f"): "y"})
        self.assertEqual(self.stored("gams.set('ii', (s for s in ['k', 'K']))", "i"), {("k",): ""})
        self.assertEqual(self.stored("gams.set('i', [])", "i"), {})

    def test_numbers(self):
        for data in ("[7]", "[(7,)]", "7"):
            self.assertEqual(self.stored(f"gams.set('p0', {data})", "p0"), {(): 7.0})
        self.assertEqual(self.stored("gams.set('p2', [('a', 'b', 1), (('c', 'd'), (2,))])", "p2"),
                         {("a", "b"): 1.0, ("c", "d"): 2.0})
        five = (1.0, 0.0, 0.0, 9.0, 1.0)
        self.assertEqual(self.stored("gams.set('x', [('a', 'b', 1, 0, 0, 9, 1), (('c', 'd'), (1, 0, 0, 9, 1))])", "x"),
                         {("a", "b"): five, ("c", "d"): five})
        self.assertEqual(self.stored("gams.set('v0', [(1, 0, 0, 9, 1)])", "v0"), {(): five})

        class Scalar(float):  # numpy.float64 is a float subclass; numpy ints register as numbers
            pass

        self.py._namespace["Scalar"] = Scalar
        self.assertEqual(self.stored("gams.set('p1', [(1, Scalar(2))], mapKeys=str)", "p1"), {("1",): 2.0})

    def test_visible_and_options(self):
        self.run_code("gams.set('i', ['n'])\nresult = (list(gams.get('i')), list(gams.get('ii')),"
                      " len(gams.db['i']), gams.db['ii'].first_record().keys)")
        self.assertEqual(self.py._namespace["result"], (["n"], ["n"], 1, ["n"]))
        self.assertEqual([write[1:] for write in self.py.writes("i")], [(None, None)])
        self.run_code("gams.set('p0', [1], mergeType=MergeType.REPLACE, domCheck=DomainCheckType.CHECKED)")
        self.assertEqual([write[1:] for write in self.py.writes("P0")], [("replace", "checked")])
        self.assertEqual(self.value("list(gams.get('i'))"), ["i1", "I2"])  # the store is read anew

    def test_copy_symbol(self):
        self.assertEqual(self.stored("gams.set('p1', gams.db['p1'])", "p1"), sample().symbol("p1").records)
        self.fails("gams.set('p0', gams.db['p1'])", "dimension differs")

    def test_errors(self):
        for code, pattern in (
            ("gams.set('nosuch', [])", "no symbol named"),
            ("gams.set('j', ['a'])", "has 1 keys, the symbol has dimension 2"),
            ("gams.set('p1', [('a', 'b', 1)])", "numeric value"),
            ("gams.set('p1', [(1, 2)])", "integer label indexes"),
            ("gams.set('p1', [('a', '2')])", "numeric value"),
            ("gams.set('p1', [('a', 1), ('A', 2)])", "two different values"),
            ("gams.set('p1', [('a', float('nan')), ('A', 1e300)])", "two different values"),
            ("gams.set('p0', [1, 2])", "one record"),
            ("gams.set('i', 'abc')", "list of records"),
            ("gams.set('i', [('a', 1)])", "explanatory text"),
            ("gams.set('i', [], mergeType='add')", "invalid MergeType"),
        ):
            with self.subTest(code=code):
                self.fails(code, pattern)
        with self.assertRaisesRegex(OpenGAMSError, "never stored"):
            self.py.output("i")


class DatabaseTests(Case):
    def test_symbols_without_loading_records(self):
        self.run_code("result = [(s.name, type(s).__name__, s.dimension, s.text) for s in gams.db]")
        self.assertIn(("ii", "GamsSet", 1, "the i"), self.py._namespace["result"])  # an alias shows its set
        self.assertIn(("e", "GamsEquation", 1, ""), self.py._namespace["result"])
        self.assertEqual(self.value("(len(gams.db), 'P1' in gams.db, 'q' in gams.db)"), (10, True, False))
        self.assertEqual(self.value("[s.name for s in gams.db if type(s) == GamsVariable]"), ["x", "v0"])
        self.assertEqual(self.value("(gams.db['I'].name, gams.db['x'].domains_as_strings)"), ("i", ["i", "j"]))
        self.assertEqual(self.store.loaded, [])

    def test_records(self):
        self.run_code("x = gams.db.get_variable('X')\nr = x.first_record()\n"
                      "result = (len(x), x.number_records, r.key(1), r.level, r.marginal, r.lower, r.upper, r.scale,\n"
                      "          x.find_record(['I1', 'J2']).upper, x['i1', 'j2'].keys)")
        self.assertEqual(self.py._namespace["result"],
                         (2, 2, "j1", 2.0, 0.5, 0.0, 2.0, 1.0, INF, ["i1", "j2"]))
        self.assertEqual(self.value("gams.db.get_parameter('p0').first_record().value"), 3.5)
        self.assertEqual(self.value("gams.db.get_set('i')['i1'].text"), "text 1")
        self.fails("gams.db['x'].first_record().level = 1", "AttributeError")
        self.fails("gams.db['x'].add_record(('a', 'b'))", "add_record")
        self.fails("gams.db['i'].find_record('zz')", "cannot find record")
        self.fails("gams.db['z'].first_record()", "is empty")
        for call in ("get_symbol('nosuch')", "get_set('nosuch')", "get_set('p0')", "get_equation('x')"):
            with self.subTest(call=call):
                self.fails(f"gams.db.{call}", "nosuch|not a")

    def test_str(self):
        text = "[str(r) for n in ('i', 'x', 'e', 'p0') for r in gams.db[n]]"
        self.assertEqual(self.value(text), [
            "i(i1)  text 1", "i(I2)  yes",
            "x(i1, j1)  level=2.0  marginal=0.5  lower=0.0  upper=2.0", "x(i1, j2)",
            "e(i1)  level=5.0  marginal=1.0  upper=4.0",
            "p0  value=3.5",
        ])

    def test_unknown_members(self):
        self.fails("gams.wsDir", "AttributeError.*wsDir")
        self.fails("gams.ws.add_job_from_string('')", "AttributeError.*add_job_from_string")
        self.fails("gams.db.add_set('a', 1)", "AttributeError.*add_set")

    def test_gdx_database(self):
        os.mkdir(os.path.join(self.dir, "inc"))
        write_gdx(os.path.join(self.dir, "inc", "d.gdx"), [
            S("gtapVersion", records=["gtapData10a"]),
            V("x", 1, {("a",): (1.0, EPS, 1.0, 2.0, 1.0)}, "positive"),
            E("e", 1, {("a",): (3.0, 0.0, -INF, 2.0, 1.0)}),
        ])
        self.use(Store(), find_file=lambda name: os.path.join(self.dir, "inc", name))
        self.run_code(
            "db = gams.ws.add_database_from_gdx('d.gdx')\n"
            "rec = str(db.get_set('GTAPversion').first_record())\n"
            "name = rec[rec.find('(') + 1:rec.find(')')]\n"
            "found = {}\n"
            "for n in ('macc', 'x'):\n"
            "    try:\n"
            "        db.get_symbol(n); found[n] = True\n"
            "    except:\n"
            "        found[n] = False\n"
            "msgs = []\n"
            "for s in db:\n"
            "    if type(s) == GamsVariable:\n"
            "        msgs += [str(r) for r in s if abs(r.level - r.lower) < 1e-8]\n"
            "    if type(s) == GamsEquation:\n"
            "        msgs += [abs(r.level - r.upper) for r in s]\n"
            "empty = len(gams.ws.add_database())\n"
        )
        ns = self.py._namespace
        self.assertEqual((ns["name"], ns["found"], ns["empty"]), ("gtapData10a", {"macc": False, "x": True}, 0))
        self.assertEqual(ns["msgs"], ["x(a)  level=1.0  marginal=5e-324  lower=1.0  upper=2.0", 1.0])
        self.run_code("result = len(gams.ws.add_database_from_gdx('d.gdx').get_symbol('x'))")  # db not kept
        self.assertEqual(ns["result"], 1)
        self.fails("gams.ws.add_database_from_gdx('missing.gdx')", "cannot open GDX file")

    def test_workspace(self):
        self.assertEqual(self.value("(gams.ws.working_directory.rstrip('/'), gams.ws.system_directory,"
                                    " gams._system_directory)"), (self.dir, "/sys/dir", "/sys/dir"))


class RunTests(Case):
    def test_namespace_persists(self):
        self.run_code("from os import sep\ndef add(n): records.append(n)\nrecords = []", args="first 2")
        self.run_code("add(gams.arguments)", args="second")
        self.assertEqual(self.py._namespace["records"], ["second"])
        self.assertEqual(self.value("(__name__, sep, gams.arguments)"), ("__main__", os.sep, ""))

    def test_environment_and_cwd(self):
        os.environ["M3_HOST"] = "host"
        self.addCleanup(os.environ.pop, "M3_HOST", None)
        before, cwd = dict(os.environ), os.getcwd()
        code = ("import os, subprocess, sys\n"
                "seen = (os.environ.get('M3_IN'), os.environ.get('M3_HOST'), gams.get_env('M3_IN'), os.getcwd())\n"
                "child = subprocess.run([sys.executable, '-c', 'import os; print(os.environ[\"M3_IN\"])'],\n"
                "                       capture_output=True, text=True).stdout.strip()\n"
                "os.environ['M3_NEW'] = 'on'\ndel os.environ['M3_IN']\nos.chdir('/')\n")
        changes = self.run_code(code, {"M3_IN": "in", "M3_HOST": None, "M3_SAME": "s"})
        self.assertEqual(changes, {"M3_NEW": "on", "M3_IN": None})
        self.assertEqual(self.py._namespace["seen"], ("in", None, "in", self.dir))
        self.assertEqual(self.py._namespace["child"], "in")
        self.assertEqual((dict(os.environ), os.getcwd()), (before, cwd))
        for code in ("os.environ.clear(); os.chdir('/'); 1/0", "os.environ = {}; raise SystemExit(3)", "("):
            with self.assertRaises(OpenGAMSError):
                self.run_code("import os\n" + code, {"M3_IN": "in"})
            self.assertEqual((dict(os.environ), os.getcwd()), (before, cwd))

    def test_keyboard_interrupt(self):
        cwd = os.getcwd()
        with self.assertRaises(KeyboardInterrupt):
            self.run_code("raise KeyboardInterrupt", {"M3_IN": "in"})
        self.assertNotIn("M3_IN", os.environ)
        self.assertEqual(os.getcwd(), cwd)

    def test_log(self):
        streams = sys.stdout, sys.stderr
        self.run_code("import sys\nprint('a', 'b')\ngams.printLog('c', end='')\ngams.printLog('d')\n"
                      "sys.stderr.write('e\\nf')")
        self.assertEqual(self.log, ["a b", "cd", "e", "f"])
        self.assertEqual((sys.stdout, sys.stderr), streams)
        self.py = EmbeddedPython(self.store, self.dir, self.dir)  # the default log prints
        with tempfile.TemporaryFile("w+") as out:
            from contextlib import redirect_stdout
            with redirect_stdout(out):
                self.run_code("gams.printLog('once')")
            out.seek(0)
            self.assertEqual(out.read(), "once\n")

    def test_error_lines(self):
        error = self.fails("x = 1\n\nraise ValueError('boom')", "line 3 of the block: ValueError: boom")
        self.assertEqual((error.embedded_line, error.embedded_type), (3, "ValueError"))
        indented = "\n# note\n      x = 1\n#\n      y = x/0"
        self.assertEqual(self.fails(indented, "ZeroDivisionError").embedded_line, 5)
        self.assertEqual(self.fails("x = 1\ny = (", "SyntaxError").embedded_line, 2)
        self.assertEqual(self.fails("    x = 1\n    y = )", "SyntaxError").embedded_line, 2)
        self.assertEqual(self.fails("    x = 1\n  y = 2", "IndentationError").embedded_line, 2)
        self.run_code("def f():\n    raise KeyError('k')")
        self.assertEqual(self.fails("# c\nf()", "KeyError").embedded_line, 2)  # line in this block
        self.fails("raise SystemExit(2)", "SystemExit: 2")
        self.fails("exit()", "SystemExit")

    def test_indentation(self):
        self.run_code('# top\n\n          a = """x\n  y"""\n# column 1\n          if a:\n              b = 2\n')
        self.assertEqual((self.py._namespace["a"], self.py._namespace["b"]), ("x\n  y", 2))
        self.run_code("\t\tc = 1\n\t\tfor _ in range(2):\n\t\t\tc += 1")
        self.assertEqual(self.py._namespace["c"], 3)
        self.run_code("  # only comments\n")

    def test_gams_packages_refused(self):
        fake = types.ModuleType("gams")
        sys.modules["gams"] = fake
        self.addCleanup(sys.modules.pop, "gams", None)
        finders = list(sys.meta_path)
        for code in ("import gams.magic", "from gams import magic", "from gams_connect.agents import x",
                     "from gams.transfer import Variable", "import gams\ngams.numpy", "import gamspy"):
            with self.subTest(code=code):
                error = self.fails("x = 1\n" + code, "of the GAMS Python packages", NotSupportedError)
                self.assertEqual(error.embedded_line, code.count("\n") + 2)
                self.assertEqual(str(error).count("NotSupportedError"), 1)
                self.assertIs(sys.modules["gams"], fake)
        self.assertEqual(sys.meta_path, finders)


class ManageWbPatterns(Case):
    """Synthetic blocks with common MANAGE-WB embedded-code patterns."""

    def test_label_mapping(self):
        self.use(Store(S("ag", records=["wht", "ric"]), S("out"), S("map", 2), S("test", records=["r1"]),
                       S("t_nodes", 2), P("flag", records={(): 1.0})))
        changes = self.run_code(
            "      import os\n"
            "      out, pairs = [], []\n"
            "      labels = gams.get('ag')\n"
            "      for s in labels:\n"
            "          out.append('a-' + s); pairs.append(('a-' + s, s))\n"
            "      gams.set('out', out)\n"
            "      gams.set('map', pairs)\n"
            "      gams.set('t_nodes', [(str(t), 'n' + str(t)) for t in range(2, 4)])\n"
            "      os.environ['FLAG'] = 'on' if list(gams.get('flag'))[0] > 0 else 'off'\n"
            "      os.environ['FOUND'] = str(any(t == 'r1' for s in labels for t in gams.get('test')))\n"
        )
        self.assertEqual(changes, {"FLAG": "on", "FOUND": "True"})
        self.assertEqual(list(self.py.output("out").records), [("a-wht",), ("a-ric",)])
        self.assertEqual(list(self.py.output("map").records), [("a-wht", "wht"), ("a-ric", "ric")])
        self.assertEqual(list(self.py.output("t_nodes").records), [("2", "n2"), ("3", "n3")])

    def test_messages_and_write_file(self):
        self.use(Store(S("amsg"), P("nMsg"), V("x", 1, {}), E("eq", 1, {})))
        self.run_code("gams.set('nMsg', [0]); amsg = []; gams.set('amsg', amsg)\n"
                      "amsg.append(('msg' + str(len(amsg) + 1), 'x(a)  level=1.0'))\n"
                      "gams.set('amsg', amsg); gams.set('nMsg', [len(amsg)])\n"
                      "with open('equs.gms', 'w') as f:\n"
                      "    for s in gams.db:\n"
                      "        if type(s) == GamsEquation:\n"
                      "            f.write('  kill=' + s.name + '\\n')\n")
        self.assertEqual(self.py.output("amsg").records, {("msg1",): "x(a)  level=1.0"})
        self.assertEqual(self.py.output("nMsg").records, {(): 1.0})
        with open(os.path.join(self.dir, "equs.gms")) as f:
            self.assertEqual(f.read(), "  kill=eq\n")

    def test_flat_records_and_text_lookup(self):
        block_vars = S("block_vars", 3, [("b1", "x", "exo")])
        self.use(Store(block_vars, S("newLabels"), P("out", 3), V("x", 2, {("r", "2020"): (4.0, 0, 0, INF, 1)})))
        self.run_code("block_vars = list(gams.get('block_vars', keyFormat=KeyFormat.FLAT))")
        self.run_code("gams.set('newLabels', [gams.db[x[1]].text for x in block_vars])\n"
                      "records = []\n"
                      "for y in gams.get('x', keyFormat=KeyFormat.FLAT):\n"
                      "    n = len(y) - 1\n"
                      "    records.append((block_vars[0][0], y[n - 1], y[0], y[n][0]))\n"
                      "gams.set('out', records)\n")
        self.assertEqual(list(self.py.output("newLabels").records), [("a variable",)])
        self.assertEqual(self.py.output("out").records, {("b1", "2020", "r"): 4.0})


if __name__ == "__main__":
    unittest.main()
