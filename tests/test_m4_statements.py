"""Statement and data syntax at AST level, and the put writing facility on its own."""

import math
import os
import tempfile
import time
import unittest

from opengams.errors import EvaluationError, ParseError
from opengams.gdx.model import EPS, NA, UNDF
from opengams.lang import ast_nodes as ast
from opengams.lang.parser import parse_gams
from opengams.lang.put import PutFiles, format_number

DECLARATIONS = """
Set i, j, k, t, arc(i,j), aact(i), ts(t);
Parameter p(i), x(i,j);
Scalar a, b, c1, c2;
"""


def statements(source):
    return parse_gams(source).statements


def last(source):
    return statements(DECLARATIONS + source)[-1]


def show(node):
    """Compact text of an expression, index argument or domain."""
    if isinstance(node, ast.DomainSpec):
        text = ",".join(show(item) for item in node.items)
        return f"({text})" + (f"${show(node.cond)}" if node.cond else "")
    if isinstance(node, ast.IndexArg):
        lag = f"{'++' if node.circular else '+'}[{show(node.lag_expr)}]" if node.lag_expr else ""
        return show(node.expr) + lag
    if isinstance(node, ast.SymbolRef):
        attr = f".{node.attr}" if node.attr else ""
        return node.name + attr + (f"({','.join(map(show, node.indices))})" if node.indices else "")
    if isinstance(node, ast.StringLit):
        return repr(node.value)
    if isinstance(node, ast.NumberLit):
        return f"{node.value:g}"
    if isinstance(node, ast.BinaryOp):
        return f"[{show(node.left)} {node.op} {show(node.right)}]"
    if isinstance(node, ast.UnaryOp):
        return f"{node.op}{show(node.operand)}"
    if isinstance(node, ast.DollarCond):
        return f"{show(node.expr)}${show(node.cond)}"
    if isinstance(node, ast.FuncCall):
        return f"{node.name}!({','.join(map(show, node.args))})"
    if isinstance(node, ast.AggregateExpr):
        return f"{node.func}({show(node.domain)},{show(node.body)})"
    raise AssertionError(node)


class DomainTests(unittest.TestCase):
    def test_sum_and_loop_forms(self):
        cases = {
            "i": "(i)",
            "(i,j)": "(i,j)",
            "i$c1": "(i)$c1",
            "(i,j)$(c1)$(c2)": "(i,j)$[c1 and c2]",
            "arc(i,j)$c1": "(arc(i,j))$c1",
            "(arc(i,j),k)$c1": "(arc(i,j),k)$c1",
            "(i$c1,j)": "(i,j)$c1",
            "(i$c1,j)$c2": "(i,j)$[c1 and c2]",
        }
        for domain, expected in cases.items():
            with self.subTest(domain=domain):
                self.assertEqual(show(last(f"a = sum({domain}, 1);").expr.domain), expected)
                self.assertEqual(show(last(f"loop({domain}, a = 1;);").domain), expected)

    def test_equation_domains(self):
        stmt = last("Equation e(i,t); e(aact(i),ts(t))$c1 .. a =e= b;")
        self.assertEqual([show(arg) for arg in stmt.indices], ["aact(i)", "ts(t)"])
        self.assertEqual(show(stmt.cond), "c1")
        stmt = last("Equation e(i,t); e('x',t).. a =e= b;")
        self.assertTrue(stmt.indices[0].is_literal)

    def test_references_with_filters_and_attributes(self):
        self.assertEqual(show(last("x(aact(i),t-1) = 1;").target), "x(aact(i),t+[-1])")
        self.assertEqual(show(last("x(arc(i,j-1)) = 1;").target), "x(arc(i,j+[-1]))")
        self.assertEqual(show(last("a = x.l(i,j) + x(i,j).l;").expr), "[x.l(i,j) + x.l(i,j)]")

    def test_errors(self):
        for source in ("a = sum(i+1, 1);", "a = sum('x', 1);",
                       "a = sum((i,j, 1);"):
            with self.subTest(source=source), self.assertRaises(ParseError):
                last(source)


class ExpressionTests(unittest.TestCase):
    def test_brackets(self):
        stmt = last("a = [b + {c1 * (c2)}] $ {a > 0} + sum{(i,j), x[i,j]};")
        self.assertEqual(show(stmt.expr), "[[b + [c1 * c2]]$[a > 0] + sum((i,j),x(i,j))]")
        self.assertEqual(show(last("loop[i$[c1], a = max{a, 1};];").domain), "(i)$c1")
        for source in ("a = (b];", "a = [b};", "a = {b;"):
            with self.subTest(source=source), self.assertRaises(ParseError):
                last(source)

    def test_brackets_in_data_are_text(self):
        item = statements('Set s / a "[t]", b some [unit] /;')[0].items[0]
        self.assertEqual([(e.key, e.description) for e in item.elements],
                         [(("a",), "[t]"), (("b",), "some [unit]")])

    def test_dollar_binds_strongest(self):
        cases = {
            "x.l(i,j)$c1": "x.l(i,j)$c1",
            "1 $ a * b": "[1$a * b]",
            "- a $ b": "-a$b",
            "a ** 2 $ b": "[a ** 2$b]",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(show(last(f"c1 = {source};").expr), expected)

    def test_imp_eqv(self):
        self.assertEqual(show(last("a = a or b imp c1;").expr), "[[a or b] imp c1]")
        self.assertEqual(show(last("a = a -> b;").expr), "[a imp b]")
        self.assertEqual(show(last("a = a <=> b eqv c1;").expr), "[[a eqv b] eqv c1]")

    def test_functions(self):
        self.assertEqual(show(last("a = mapval(b) + uniform(0,1) + div0(1,b);").expr),
                         "[[mapval!(b) + uniform!(0,1)] + div0!(1,b)]")
        self.assertEqual(show(last("a = timeElapsed + execError() + jnow;").expr),
                         "[[timeelapsed!() + execerror!()] + jnow!()]")
        self.assertEqual(show(last('a = card("i") + smin(i, p(i)) + sameas(i, "u");').expr),
                         "[[card!('i') + smin((i),p(i))] + sameas!(i,'u')]")
        self.assertEqual(last("execError = 0;").target.name, "execerror")

    def test_declared_symbols_win(self):
        stmts = statements("Set i, mod(i); Scalar sign, jnow; Variable prod(i);\n"
                           "Scalar a; a = sum(mod(i), sign) + jnow + prod.l(i);")
        self.assertEqual(show(stmts[-1].expr), "[[sum((mod(i)),sign) + jnow] + prod.l(i)]")

    def test_undf(self):
        self.assertTrue(math.isnan(last("$onUndf\na = undf;").expr.value))


class StatementTests(unittest.TestCase):
    def test_declarations(self):
        stmts = statements("""
            Singleton set s "one" / a /;
            Acronym red, green "text", blue;
            File f "report" / "out/a.txt" /, g / b.txt /, h;
            Set uel; Alias (uel,*);
            Alias (i,ii), (j,jj) (k,kk);
        """)
        self.assertTrue(stmts[0].items[0].singleton)
        self.assertEqual(stmts[1].names, ["red", "green", "blue"])
        self.assertEqual([(f.name, f.description, f.path) for f in stmts[2].items],
                         [("f", "report", "out/a.txt"), ("g", "", "b.txt"), ("h", "", None)])
        self.assertEqual([s.groups for s in stmts[4:]], [[["uel", "*"]], [["i", "ii"], ["j", "jj"], ["k", "kk"]]])
        for source in ("File f / dir/a.txt /;", "singleton parameter p;"):
            with self.subTest(source=source), self.assertRaises(ParseError):
                statements(source)

    def test_put(self):
        stmts = statements("""
            Set i; Scalar n; File f, g;
            put f;
            put f i.tl i.te(i):<20, n:8:2 / @5 n:<>(n+1):0 #3 'x':0, system.date;
            put$(n > 0) f 'a' g 'b';
            putclose f;
            putclose;
            puttl i.tl:<>; puthd n:12:n; putpage;
        """)[3:]
        self.assertEqual([s.action for s in stmts], ["put", "put", "put", "putclose", "putclose", "puttl", "puthd",
                                                     "putpage"])
        self.assertEqual(stmts[0].files, [("f", [])])
        (name, items), = stmts[1].files
        self.assertEqual((name, [i.kind for i in items]),
                         ("f", ["value", "value", "value", "/", "@", "value", "#", "value", "value"]))
        self.assertEqual([show(i.expr) for i in items if i.expr],
                         ["i.tl", "i.te(i)", "n", "5", "n", "3", "'x'", "system.date"])
        self.assertEqual((items[1].justify, show(items[1].width), items[1].decimals), ("<", "20", None))
        self.assertEqual((items[2].justify, show(items[2].width), show(items[2].decimals)), ("", "8", "2"))
        self.assertEqual((items[5].justify, show(items[5].width), show(items[5].decimals)), ("<>", "[n + 1]", "0"))
        self.assertEqual(show(stmts[2].cond), "[n > 0]")
        self.assertEqual([name for name, _ in stmts[2].files], ["f", "g"])
        self.assertEqual(stmts[3].files, [("f", [])])
        self.assertEqual(stmts[4].files, [])
        self.assertEqual((stmts[5].files[0][1][0].justify, stmts[5].files[0][1][0].width), ("<>", None))

    def test_put_without_semicolon_before_keyword(self):
        stmts = statements("Scalar n; File f; loop(i, put f n\n); put f\n abort 'x';")
        self.assertEqual([type(s).__name__ for s in stmts[2:]], ["LoopStmt", "PutStmt", "AbortStmt"])

    def test_put_utility(self):
        stmts = statements("""
            Set i; File f; Scalar n;
            put_utility 'log' / 'a ' i.tl:0;
            put_utility f 'shell' / 'ls';
            put_utility$n "msglog"  / '*' /;
        """)[3:]
        self.assertEqual([show(s.utility) for s in stmts], ["'log'", "'shell'", "'msglog'"])
        self.assertEqual([s.files[0][0] for s in stmts], ["", "f", ""])
        self.assertEqual([i.kind for i in stmts[2].files[0][1]], ["value", "/"])
        with self.assertRaises(ParseError):
            statements("put_utility 'log';")

    def test_abort(self):
        stmt = last("abort$(a) 'x' 'y', p, x.l;")
        self.assertEqual((show(stmt.cond), stmt.message, [show(e) for e in stmt.items]),
                         ("a", "x", ["'y'", "p", "x.l"]))
        stmt = last("abort p;")
        self.assertEqual((stmt.message, [show(e) for e in stmt.items]), ("", ["p"]))
        stmt = last('abort$sum(i$(not p(i)), 1) "none",p;')
        self.assertEqual((show(stmt.cond), stmt.message), ("sum((i)$notp(i),1)", "none"))

    def test_control_flow(self):
        stmt = last("repeat( a = a+1; break$(a>2); continue; until a > 3 );")
        self.assertIsInstance(stmt, ast.RepeatStmt)
        self.assertEqual([type(s) for s in stmt.body], [ast.AssignStmt, ast.BreakStmt, ast.ContinueStmt])
        self.assertEqual((show(stmt.cond), show(stmt.body[1].cond), stmt.body[2].cond), ("[a > 3]", "[a > 2]", None))
        stmt = last("while(a, if(b, break; elseif c1, continue else a = 1));")
        self.assertIsInstance(stmt.body[0], ast.IfStmt)
        for source in ("repeat( a = 1; );", "loop(i, break 0;);"):
            with self.subTest(source=source), self.assertRaises(ParseError):
                last(source)

    def test_option(self):
        stmt = last("option kill=p, kill=x.l clear=a\n seed=123, nlp=conopt4, decimals=3, x:2:1:1;")
        self.assertEqual(stmt.items, [
            ("kill", "assign", "p"), ("kill", "assign", "x.l"), ("clear", "assign", "a"),
            ("seed", "assign", 123), ("nlp", "assign", "conopt4"), ("decimals", "assign", 3),
            ("x", "format", (2, 1, 1)),
        ])
        stmts = statements(DECLARATIONS + "option kill=p\n loop(i, option limrow=0 ) ;")
        self.assertEqual([type(s) for s in stmts[-2:]], [ast.OptionStmt, ast.LoopStmt])

    def test_assignments_to_attributes(self):
        for source, name, attr in (("File f; f.pw = 9999;", "f", "pw"), ("File f; file.nd = 1;", "file", "nd"),
                                   ("m.optfile = 2;", "m", "optfile")):
            with self.subTest(source=source):
                stmt = last(source)
                self.assertEqual((stmt.target.name, stmt.target.attr), (name, attr))
        self.assertEqual(last("execerror$mapval(a) = 0;").target.name, "execerror")

    def test_solve_orders(self):
        for text in ("using qcp minimizing z", "minimizing z using qcp", "min z use qcp", "use qcp min z"):
            with self.subTest(text=text):
                stmt = last(f"solve m {text};")
                self.assertEqual((stmt.problem_type, stmt.sense, stmt.objective), ("qcp", "minimizing", "z"))
        with self.assertRaises(ParseError):
            last("solve m using lp using lp min z;")

    def test_model_pairs(self):
        item = last("model m / e1.x, e2, f /;").items[0]
        self.assertEqual((item.equations, item.pairs), (["e1", "e2", "f"], {0: ("x",)}))

    def test_execute(self):
        stmt = last("execute_unload 'f' a, b=c1, c2;")
        self.assertEqual([item.target for item in stmt.items], ["a", "b", "c2"])
        self.assertEqual(last("execute 'rm -f x';").command, "rm -f x")


class DataTests(unittest.TestCase):
    def keys(self, data):
        return [e.key for e in statements(f"Set s / {data} /;")[0].items[0].elements]

    def test_set_references(self):
        self.assertEqual(self.keys("a, b, set.c, #d"), [("a",), ("b",), ("\0set:c",), ("\0set:d",)])
        self.assertEqual(self.keys("a.set.b, (x,y).set.t"),
                         [("a", "\0set:b"), ("x", "\0set:t"), ("y", "\0set:t")])

    def test_set_layout(self):
        self.assertEqual(self.keys("1990*1992"), [("1990",), ("1991",), ("1992",)])
        self.assertEqual(self.keys("(a,\n b).c\n d . e"), [("a", "c"), ("b", "c"), ("d", "e")])
        elements = statements('Set s / a  first element\n b "second, quoted"\n c (see a, d) /;')[0].items[0].elements
        self.assertEqual([e.key for e in elements], [("a",), ("b",), ("c",), ("d",)])
        for empty in ("Set s / /;", "Set s //;"):
            item = statements(empty)[0].items[0]
            self.assertEqual((item.elements, item.has_data), ([], True))

    def test_parameter_references(self):
        item = statements("Parameter p(c) / set.c 1, #d 2 /;")[0].items[0]
        self.assertEqual(item.data, {("\0set:c",): 1.0, ("\0set:d",): 2.0})
        item = statements("Parameter p(c,c) / set.m 1, b . d 2 /;")[0].items[0]
        self.assertEqual(item.data, {("\0set:m",): 1.0, ("b", "d"): 2.0})
        item = statements("Parameter p(c) / a .5 /;")[0].items[0]
        self.assertEqual(item.data, {("a",): 0.5})

    def test_table(self):
        table = statements("""
Table t(s,c,y)  "panels"
                       2020          2021
    bau.      c-coa    67.8         147.9
    (hi, lo).c-oil  1234567.5
    'NZ.x'.c-gas                        3
  +                    2030
    bau . c-coa           1
;""")[0]
        self.assertEqual(table.data, {
            ("bau", "c-coa", "2020"): 67.8, ("bau", "c-coa", "2021"): 147.9,
            ("hi", "c-oil", "2020"): 1234567.5, ("lo", "c-oil", "2020"): 1234567.5,
            ("nz.x", "c-gas", "2021"): 3.0, ("bau", "c-coa", "2030"): 1.0,
        })
        table = statements("Table t(a,b,c)\n        u . v    w.z\n  r        1      2\n;")[0]
        self.assertEqual(table.data, {("r", "u", "v"): 1.0, ("r", "w", "z"): 2.0})

    def test_data_errors(self):
        for source in ("Table t(a,b)\n      set.x\n  r     1\n;", "Variable v(i) / set.i.i.upper 1 /;"):
            with self.subTest(source=source), self.assertRaises(ParseError):
                statements(source)


class SpeedTests(unittest.TestCase):
    def test_long_program_is_linear(self):
        source = DECLARATIONS + "\n$onText\n$offText\n".join(
            "x(arc(i,j))$(x(i,j) > 0) = sum(k$(p(k) > 0), x(i,k) * x(k,j));" for _ in range(10000))
        start = time.perf_counter()
        self.assertEqual(len(statements(source)), 10003)
        self.assertLess(time.perf_counter() - start, 30)


# -- put ----------------------------------------------------------------


class Run:
    """PutFiles with a minimal stand-in for the runtime."""

    def __init__(self, directory, source, env=None):
        self.directory, self.env = directory, env or {}
        self.log = []
        self.put = PutFiles(self.open_path, self.text, self.number,
                            lambda kind, text, line: self.log.append((kind, text)))
        for stmt in statements(source):
            if isinstance(stmt, ast.FileDecl):
                for item in stmt.items:
                    self.put.declare(item)
            elif isinstance(stmt, ast.PutStmt):
                self.put.execute(stmt, None)
            elif isinstance(stmt, ast.AssignStmt):
                target = stmt.target
                value = self.number(stmt.expr, None)
                if target.attr and self.put.is_file(target.name):
                    self.put.set_attr(target.name, target.attr, value)
                else:
                    self.env[target.name] = value

    def open_path(self, path):
        if path.startswith("/"):
            raise EvaluationError("outside the model directory")
        return os.path.join(self.directory, path)

    def text(self, expr, env):
        if isinstance(expr, ast.StringLit):
            return expr.value
        value = self.env.get(show(expr)) if isinstance(expr, ast.SymbolRef) else None
        return value if isinstance(value, str) else None

    def number(self, expr, env):
        if isinstance(expr, ast.NumberLit):
            return EPS if expr.is_eps else expr.value
        if isinstance(expr, ast.UnaryOp):
            return -self.number(expr.operand, env)
        if isinstance(expr, ast.BinaryOp):
            left, right = self.number(expr.left, env), self.number(expr.right, env)
            return left + right if expr.op == "+" else left * right
        if expr.attr and self.put.is_file(expr.name):
            return self.put.get_attr(expr.name, expr.attr)
        return self.env[show(expr)]

    def read(self, name):
        self.put.close_all()
        with open(os.path.join(self.directory, name), encoding="utf-8", newline="") as handle:
            return handle.read()


class PutTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = tmp.name

    def run_put(self, source, env=None):
        return Run(self.directory, "File f; put f;\n" + source, env)

    def written(self, source, env=None):
        return self.run_put(source, env).read("f.put")

    def test_default_formats(self):
        env = {"i.tl": "seattle", "i.te(i)": "a long text", "j(i)": "YES", "a": 350.0}
        self.assertEqual(self.written("put 'Cost  ', a / i.tl i.te(i) '|' j(i) '|';", env),
                         "Cost        350.00\nseattle     a long text|         YES|\n")

    def test_local_formats(self):
        env = {"a": 17.6745, "i.tl": "abcdefgh"}
        self.assertEqual(self.written("put a:<8:2 '|' a:0:0 '|' a:<>8:1 '|' 'xy':>5 '|' 'abcdef':3 i.tl:4;", env),
                         "17.67   |18|  17.7  |   xy|abcabcd\n")
        self.assertEqual(self.written("put 12345678:3 '|' 12345678:4;"), "***|1E+7\n")
        self.assertEqual(self.written("put i.tl:0:30 '|' 'xy':4:30 '|';", env), "abcdefgh|xy  |\n")
        with self.assertRaisesRegex(EvaluationError, "number of decimals 30"):
            self.written("put a:0:30;", env)

    def test_special_values(self):
        env = {"n": NA, "u": UNDF}
        self.assertEqual(self.written("put eps:5 '|' n:0 '|' u:0 '|' inf:0 '|' (-inf):0;", env),
                         "  EPS|NA|UNDF|+INF|-INF\n")

    def test_number_formats_of_the_documentation(self):
        values = [1.2345678901e14, math.pi, -0.1234567, 0.0001234567, 1.234567e-13]
        table = [
            (3, 0, 0, 12, ["1.234568E+14", "3.142", "-0.123", "1.2345670E-4", "1.234567E-13"]),
            (3, 1e-5, 1, 12, ["1.234568E+14", "3.142", "-0.123", "0.000", "0.000"]),
            (8, 0, 0, 10, ["1.2346E+14", "3.14159265", "-0.1234567", "0.00012346", "1.2346E-13"]),
            (0, 1e-5, 1, 12, ["1.234568E+14", "3", "-0", "0", "0"]),
            (10, 0, 2, 18, [" 1.2345678901E+14", " 3.1415926536E+00", "-1.2345670000E-01", " 1.2345670000E-04",
                            " 1.2345670000E-13"]),
            (0, 0, 3, 14, ["1.23456789E+14", "3.141592653590", "-0.12345670000", "0.000123456700", "0.000000000000"]),
        ]
        for nd, nz, nr, nw, expected in table:
            with self.subTest(nd=nd, nr=nr):
                self.assertEqual([format_number(v, nw, nd, nr, nz) for v in values], expected)

    def test_cursor(self):
        self.assertEqual(self.written("put 'Good' @3 'morning';"), "Gomorning\n")
        self.assertEqual(self.written("put 'a' / / 'b' #5 @(2+1) 'c';"), "a\n\nb\n\n  c\n")
        self.assertEqual(self.written("put 'a' / /;"), "a\n\n")
        # .cc keeps its value during a statement
        self.assertEqual(self.written("put 'abc'; put @f.cc 'x' / @f.cc 'y';"), "abcx\n   y\n")

    def test_last_line_and_title(self):
        self.assertEqual(self.written("puttl 'T'; puthd 'H'; put 'body';"), "T\nH\nbody\n")
        self.assertEqual(self.written("puthd 'H'; f.hdll = 0; put 'body';"), "body\n")
        self.assertEqual(self.written("put 'a' / 'b'; f.ll = 1; put 'c';"), "a\nc\n")

    def test_pages(self):
        self.assertEqual(self.written("f.pc = 0; f.ps = 3; puttl 'T'; put 'a' / 'b' / 'c';"), "T\na\nb\nT\nc\n\n")
        self.assertEqual(self.written("f.pc = 3; put 'a'; putpage; put 'b';"), "a\n\fb\n")
        self.assertEqual(self.written("f.tm = 1; f.lm = 2; putpage 'a'; puttl 'T'; putpage;"), "\n  a\n")

    def test_delimited(self):
        env = {"i.tl": "ahmsa", "a": 3.25}
        self.assertEqual(self.written("f.pc = 5; put 'cap', i.tl; put a:8:1 / 'x\"y';", env),
                         '"cap","ahmsa",3.2\n"x""y"\n')
        with self.assertRaisesRegex(EvaluationError, "delimited"):
            self.written("f.pc = 5; put @3 'a';")

    def test_case_and_attributes(self):
        run = self.run_put("f.case = 1; f.nw = 6; f.nd = 1; put 'ab' a;", {"a": 2.0})
        self.assertEqual(run.read("f.put"), "AB   2.0\n")
        self.assertEqual((run.put.get_attr("f", "nw"), run.put.get_attr("file", "ll")), (6.0, 0.0))
        self.assertTrue(run.put.is_file("F"))
        self.assertFalse(run.put.is_file("g"))

    def test_close_append_and_switch(self):
        run = Run(self.directory, "File f, g / sub.txt /; put f 'one' g 'two'; putclose f; f.ap = 1;\n"
                                  "put f 'three'; putclose; put 'four';")
        self.assertEqual(run.read("f.put"), "one\nthree\nfour\n")
        self.assertEqual(run.read("sub.txt"), "two\n")

    def test_put_utility(self):
        env = {"i.tl": "x1"}
        run = self.run_put("put_utility 'log' / 'BaU ' i.tl:0 / 'msglog' / '*' /;\nput_utility 'shell' / i.tl;", env)
        self.assertEqual(run.log, [("log", "BaU x1"), ("msglog", "*"), ("shell", "x1          ")])

    def test_ren_and_inc(self):
        run = self.run_put("put 'old'; put_utility 'ren' / 'new.txt'; put 'new';")
        self.assertEqual((run.read("f.put"), run.read("new.txt")), ("old\n", "new\n"))
        run = Run(self.directory, "File r, f; putclose r 'in' / 'two'; put f 'out'; put_utility 'inc' / 'r.put';")
        self.assertEqual(run.read("f.put"), "out\nin\ntwo\n")

    def test_errors_are_explicit(self):
        for source, message in (
            ("f.pw = 8; put \"Let's try this.\";", "overflow"),
            ("f.nd = 30;", "Invalid value"),
            ("f.nr = 5;", "Invalid value"),
            ("f.ws = 3;", "cannot be set"),
            ("f.pw = 5; put @9 'a';", "page width"),
            ("put a:(-1);", "Invalid put field width"),
            ("put_utility 'log';x", None),
            ("File g / '/etc/x' /; put g;", "outside"),
            ("put_utility 'log' / 'a' / 'msg';", "without '/'"),
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(EvaluationError if message else ParseError, message or ""):
                    self.run_put(source, {"a": 1.0})
        with self.assertRaisesRegex(EvaluationError, "no current put file"):
            Run(self.directory, "File f; put 'a';")


if __name__ == "__main__":
    unittest.main()
