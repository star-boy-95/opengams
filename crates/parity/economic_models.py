"""Random variations of economists' programs, one per seed.

mutate   one to three small changes (typing mistakes, special values, other
         indices, moved or missing lines) in one of the programs/ files
others   programs built from a grammar around one theme
"""

import base64
import random
import re
from pathlib import Path

HERE = Path(__file__).parent / "models"
SOURCES = [p.read_text() for p in sorted((HERE / "programs").glob("*.gms"))]
TOKEN = re.compile(
    r"\s+|[A-Za-z_]\w*|\d+\.?\d*(?:[eE][-+]?\d+)?|\.\d+|'[^'\n]*'|\"[^\"\n]*\"|=[elgn]=|<=|>=|<>|\*\*|\+\+|--|\.\.|.",
    re.DOTALL,
)
KEY = {
    "set",
    "sets",
    "alias",
    "parameter",
    "parameters",
    "scalar",
    "scalars",
    "table",
    "variable",
    "variables",
    "equation",
    "equations",
    "model",
    "solve",
    "using",
    "minimizing",
    "maximizing",
    "loop",
    "if",
    "else",
    "elseif",
    "while",
    "for",
    "repeat",
    "until",
    "display",
    "option",
    "sum",
    "prod",
    "smax",
    "smin",
    "ord",
    "card",
    "yes",
    "no",
    "and",
    "or",
    "not",
    "positive",
    "binary",
    "free",
    "abort",
    "put",
    "file",
}
SPECIAL = [
    "0",
    "1",
    "-1",
    "2",
    "eps",
    "na",
    "inf",
    "-inf",
    "1e10",
    "0.5",
    "3",
    "undf",
    "1e-20",
]
OPERATORS = [
    "+",
    "-",
    "*",
    "/",
    "**",
    "=",
    "<>",
    "<",
    ">",
    "<=",
    ">=",
    " and ",
    " or ",
    "$",
    ",",
    ".",
    ";",
    "(",
    ")",
]


def mutate(rng):
    text = rng.choice(SOURCES)
    for _ in range(rng.choice((1, 1, 1, 2, 3))):
        lines = text.split("\n")
        tokens = TOKEN.findall(text)
        solid = [n for n, t in enumerate(tokens) if t.strip()]
        names = [n for n in solid if re.match(r"[A-Za-z_]", tokens[n])]
        words = [n for n in names if tokens[n].lower() not in KEY]
        numbers = [n for n in solid if re.match(r"\.?\d", tokens[n])]
        kind = rng.randrange(16)
        if kind == 0:  # a missing token
            del tokens[rng.choice(solid)]
        elif kind == 1:  # a missing semicolon, comma or bracket
            some = [n for n in solid if tokens[n] in ";,()/"]
            del tokens[rng.choice(some)]
        elif kind in (2, 3, 4):  # another name of the same program
            tokens[rng.choice(words)] = tokens[rng.choice(words)]
        elif kind == 5:  # misspelt
            n = rng.choice(names)
            word = tokens[n]
            at = rng.randrange(len(word))
            tokens[n] = rng.choice(
                (
                    word[:at] + word[at + 1 :] or "q",
                    word + rng.choice("sx1"),
                    word[:at] + word[at] + word[at:],
                )
            )
        elif kind in (6, 7) and numbers:
            tokens[rng.choice(numbers)] = rng.choice(SPECIAL)
        elif kind == 8:
            some = [n for n in solid if tokens[n] in "+-*/=<>$,.;"]
            tokens[rng.choice(some)] = rng.choice(OPERATORS)
        elif kind in (9, 10):  # an index with a lag, a suffix or a condition
            some = [
                n
                for n in solid[:-1]
                if n > 0
                and tokens[n - 1] in "(,"
                and re.match(r"[a-z]", tokens[n])
                and tokens[n + 1] in ",)"
            ]
            if some:
                n = rng.choice(some)
                tokens[n] = rng.choice(
                    (
                        f"{tokens[n]}+1",
                        f"{tokens[n]}-1",
                        f"{tokens[n]}++1",
                        f"{tokens[n]}--2",
                        f"'{tokens[n]}'",
                        f"{tokens[n]},{tokens[n]}",
                        "",
                        f"{tokens[n]}.val",
                        f"{tokens[n]}+ord({tokens[n]})",
                        "*",
                    )
                )
        elif kind == 11:  # lines in another order
            a, b = sorted(rng.sample(range(len(lines)), 2))
            lines[a], lines[b] = lines[b], lines[a]
            text = "\n".join(lines)
            continue
        elif kind == 12:
            del lines[rng.randrange(len(lines))]
            text = "\n".join(lines)
            continue
        elif kind == 13:
            n = rng.randrange(len(lines))
            lines.insert(rng.randrange(len(lines)), lines[n])
            text = "\n".join(lines)
            continue
        elif kind == 14:  # a second token of the same sort
            n = rng.choice(solid)
            tokens.insert(n, tokens[n])
        else:  # labels, spelling and layout
            n = rng.choice(solid)
            tokens[n] = rng.choice(
                (
                    tokens[n].upper(),
                    tokens[n] + "\n",
                    " " + tokens[n] + " ",
                    f"'{tokens[n]}'",
                )
            )
        text = "".join(tokens)
    return text


# --------------------------------------------------------------- a common grammar

LABELS = [
    "agr",
    "mfg",
    "srv",
    "USA",
    "eu",
    "'New York'",
    "2020",
    "2021",
    "a-b",
    "x_1",
    "c10",
    "c2",
    "7",
    '"it\'s"',
    "Z",
    "own+",
    "007",
]


def quoted(label):
    return label if label[0] in "'\"" else f"'{label}'"


class World:
    """Sets, aliases and parameters with random labels, and random expressions over them."""

    def __init__(self, rng, special=0.12):
        self.r = rng
        self.special = special
        self.sets = {}
        out = []
        pool = LABELS
        for name in ("i", "t"):
            if name == "t" and rng.random() < 0.93:
                first = rng.choice((1, 8, 2019))
                n = rng.randint(2, 6)
                labels = [str(first + k) for k in range(n)]
                text = f"{first}*{first + n - 1}"
            else:
                labels = rng.sample(pool, rng.randint(2, 6))
                text = rng.choice((", ", ",", "\n   ")).join(labels)
            self.sets[name] = labels
            out.append(
                f"Set {name} {rng.choice(('', 'items ', repr('the set ' + name) + ' '))}/ {text} /;"
            )
        out.append("Alias (i,j), (t,s);")
        self.sets["j"], self.sets["s"] = self.sets["i"], self.sets["t"]
        self.sub = {}
        for name, over in (("a", "i"), ("b", "i"), ("tt", "t")):
            some = [x for x in self.sets[over] if rng.random() < 0.6]
            data = f" / {', '.join(some)} /" if some else ""
            out.append(f"Set {name}({over}){data};")
            if not data:
                out.append(f"{name}({over}) = no;")
            self.sub[name] = over
        pairs = [
            f"{x}.{y}"
            for x in self.sets["i"]
            for y in self.sets["t"]
            if rng.random() < 0.4
        ]
        out.append(
            f"Set m(i,t) / {', '.join(pairs)} /;"
            if pairs
            else "Set m(i,t); m(i,t) = no;"
        )
        self.par = {
            "p": "i",
            "q": "i",
            "g": "t",
            "v": "it",
            "w": "it",
            "c": "",
            "d": "",
        }
        for name, dom in self.par.items():
            out.append(self.declare(name, dom))
        self.head = out

    def value(self):
        r = self.r
        if r.random() < self.special:
            return r.choice(("eps", "na", "inf", "-inf", "0", "undf", "1e-12", "1e15"))
        return r.choice(
            (
                str(r.randint(-5, 30)),
                f"{r.uniform(-3, 9):.3f}",
                str(r.randint(1, 9)),
                "0.5",
            )
        )

    def declare(self, name, dom):
        r = self.r
        if not dom:
            return f"Scalar {name} / {self.value()} /;"
        if len(dom) == 1:
            data = [f"{x} {self.value()}" for x in self.sets[dom] if r.random() < 0.75]
        elif r.random() < 0.5:
            return self.table(name)
        else:
            data = [
                f"{x}.{y} {self.value()}"
                for x in self.sets["i"]
                for y in self.sets["t"]
                if r.random() < 0.5
            ]
        domain = ",".join(dom)
        if data:
            return f"Parameter {name}({domain}) / {', '.join(data)} /;"
        return f"Parameter {name}({domain}); {name}({domain}) = 0;"

    def table(self, name):
        r = self.r
        cols = self.sets["t"][:]
        cut = r.randint(1, len(cols))
        out = [f"Table {name}(i,t) 'data'"]
        for part, some in enumerate((cols[:cut], cols[cut:])):
            if not some:
                continue
            width = max(map(len, some)) + 8
            head = (" + " if part else "   ").ljust(14)
            out.append(head + "".join(c.rjust(width) for c in some))
            for x in self.sets["i"]:
                if r.random() < 0.85:
                    cells = [self.value() if r.random() < 0.6 else "" for _ in some]
                    out.append(
                        (
                            " " + x.ljust(13) + "".join(c.rjust(width) for c in cells)
                        ).rstrip()
                    )
        out.append(";")
        return "\n".join(out)

    def index(self, kind, free, lag=True):
        """An index for a position of set i or t: controlled, lagged, or a label."""
        r = self.r
        names = [n for n in free if (n in ("i", "j", "a", "b")) == (kind == "i")]
        if not names or r.random() < 0.12:
            return quoted(r.choice(self.sets[kind]))
        n = r.choice(names)
        if lag and n in ("i", "j", "t", "s") and r.random() < 0.18:
            n += r.choice(
                (
                    "+1",
                    "-1",
                    "++1",
                    "--1",
                    "+2",
                    "-(1)",
                    f"+ord({n})",
                    f"-{r.randint(0, 3)}",
                )
            )
        return n

    def ref(self, free, lag=True):
        name = self.r.choice(list(self.par))
        dom = self.par[name]
        return (
            f"{name}({','.join(self.index(k, free, lag) for k in dom)})"
            if dom
            else name
        )

    def member(self, free):
        r = self.r
        name = r.choice(("a", "b", "tt", "m"))
        dom = {"a": "i", "b": "i", "tt": "t", "m": "it"}[name]
        return f"{name}({','.join(self.index(k, free) for k in dom)})"

    def number(self, free, depth=2):
        r = self.r
        x = r.random()
        if depth <= 0 or x < 0.25:
            return r.choice(
                (
                    self.ref(free),
                    self.ref(free),
                    self.value() if r.random() < 0.8 else "1",
                    *(f"ord({n})" for n in free if n in ("i", "j", "t", "s")),
                )
            )
        a = self.number(free, depth - 1)
        if x < 0.55:
            return f"({a} {r.choice('+-*+-*/')} {self.number(free, depth - 1)})"
        if x < 0.65:
            return f"{r.choice(('abs', 'sqr', 'round', 'sign', 'floor', 'mapval', 'trunc', '-', 'not '))}({a})"
        if x < 0.72:
            return f"{r.choice(('min', 'max', 'mod', 'ifthen'))}({a}, {self.number(free, depth - 1)})".replace(
                "ifthen(", f"ifthen({self.cond(free, 0)}, "
            )
        if x < 0.8:
            return f"{a}$({self.cond(free, depth - 1)})"
        if x < 0.86:
            return f"card({r.choice(('i', 't', 'a', 'b', 'tt', 'm', 'p', 'v'))})"
        new = [
            n
            for n in ("i", "j", "t", "s", "a", "b", "tt")
            if n not in free
            and self.sub.get(n) not in free
            and not (n in ("i", "t") and any(self.sub.get(f) == n for f in free))
        ]
        if not new:
            return a
        n = r.choice(new)
        cond = f"$({self.cond((*free, n), 0)})" if r.random() < 0.5 else ""
        return f"{r.choice(('sum', 'sum', 'prod', 'smin', 'smax'))}({n}{cond}, {self.number((*free, n), depth - 1)})"

    def cond(self, free, depth=1):
        r = self.r
        x = r.random()
        if x < 0.3:
            return self.member(free)
        if x < 0.45:
            return self.ref(free)
        if x < 0.8 or depth <= 0:
            return f"{self.number(free, depth - 1)} {r.choice(('<', '>', '<=', '>=', '=', '<>', 'eq', 'gt'))} {self.number(free, 0)}"
        return r.choice(
            (
                f"({self.cond(free, depth - 1)}) and ({self.cond(free, depth - 1)})",
                f"({self.cond(free, depth - 1)}) or ({self.cond(free, depth - 1)})",
                f"not ({self.cond(free, depth - 1)})",
                f"({self.cond(free, depth - 1)}) xor ({self.cond(free, 0)})",
            )
        )

    def assign(self, free=()):
        """One assignment. ``free`` are the indices of enclosing loops."""
        r = self.r
        if r.random() < 0.3:
            name = r.choice(("a", "b", "tt", "m"))
            dom = {"a": "i", "b": "i", "tt": "t", "m": "it"}[name]
        else:
            name = r.choice(list(self.par))
            dom = self.par[name]
        idx = []
        for k in dom:
            bound = [
                n
                for n in free
                if self.sub.get(n, n) in ({"i", "j"} if k == "i" else {"t", "s"})
            ]
            choices = bound or [
                k,
                k,
                k,
                {"i": "j", "t": "s"}[k],
                quoted(r.choice(self.sets[k])),
                {"i": "a", "t": "tt"}[k],
            ]
            idx.append(r.choice(choices))
        inner = tuple(
            dict.fromkeys(
                (*free, *(n for n in idx if n in ("i", "j", "t", "s", "a", "tt")))
            )
        )
        left = f"{name}({','.join(idx)})" if dom else name
        if r.random() < 0.35:
            left += f"$({self.cond(inner)})"
        if name in ("a", "b", "tt", "m"):
            right = r.choice(
                (
                    "yes",
                    "no",
                    self.cond(inner),
                    f"not {self.member(inner)}",
                    f"yes$({self.cond(inner)})",
                    f"{self.member(inner)} + {self.member(inner)}",
                    f"{self.member(inner)} * {self.member(inner)}",
                    f"{self.member(inner)} - {self.member(inner)}",
                )
            )
        else:
            right = self.number(inner)
        return f"{left} = {right};"

    def block(self, depth=2, free=()):
        r = self.r
        x = r.random()
        if depth == 0 or x < 0.6:
            return self.assign(free)
        body = " ".join(self.block(depth - 1, free) for _ in range(r.randint(1, 3)))
        if x < 0.8:
            n = r.choice(
                [
                    n
                    for n in ("i", "t", "j", "s", "a", "tt")
                    if n not in free
                    and self.sub.get(n) not in free
                    and not any(self.sub.get(f) == n for f in free)
                ]
                or [None]
            )
            if n is None:
                return self.assign(free)
            body = " ".join(
                self.block(depth - 1, (*free, n)) for _ in range(r.randint(1, 3))
            )
            cond = f"$({self.cond((*free, n))})" if r.random() < 0.4 else ""
            stop = r.choice(
                (
                    "",
                    "",
                    f"break$({self.cond((*free, n))}); ",
                    f"continue$({self.cond((*free, n))}); ",
                )
            )
            return f"loop({n}{cond}, {stop}{body});"
        if x < 0.92:
            return f"if({self.cond(free)}, {body} else {self.assign(free)});"
        return f"n0 = 0; while(n0 < 3, n0 = n0 + 1; {body});"

    def show(self):
        return "display i, t, a, b, tt, m, p, q, g, v, w, c, d;"


def algebra(rng):
    """Assignments, dynamic sets, loops and conditions over sparse data with special values."""
    w = World(rng, special=rng.choice((0, 0.05, 0.2)))
    lines = [
        "$onUndf" if rng.random() < 0.95 else "$offListing",
        *w.head,
        "Scalar n0 / 0 /;",
    ]
    for _ in range(rng.randint(3, 10)):
        lines.append(w.block())
        if rng.random() < 0.3:
            lines.append(f"display {rng.choice(('p', 'v', 'a', 'm', 'c'))};")
    lines.append(w.show())
    return "\n".join(lines) + "\n"


def layout(rng):
    """Display options and put formats over random data."""
    w = World(rng, special=0.1)
    lines = ["$onUndf", *w.head]
    lines += [
        f"v(i,t)$(not v(i,t)) = {rng.choice(('0', 'ord(i)*10**(ord(t)-3)', '-ord(t)/7', '1e6*ord(i)/3', '1e-6*ord(t)'))};",
        "Parameter z(i,t,*,j);",
        f"z(i,t,'x',j)$({w.cond(('i', 't', 'j'), 0)}) = {w.number(('i', 't', 'j'), 1)};",
        f"z(i,t,'long name',j)$(mod(ord(i)+ord(t)+ord(j),{rng.randint(2, 4)}) = 0) = ord(i)*{rng.uniform(0.001, 5000):.4f}/ord(j);",
    ]
    for _ in range(3):
        d = rng.randrange(9)
        r0 = rng.randint(0, 3)
        lines.append(f"option z:{d}:{r0}:{rng.randint(1, 4 - r0)}; display z;")
        lines.append(
            f"option v:{rng.randrange(9)}{rng.choice(('', ':0:1', ':1:1', ':0:2'))}; display v, m;"
        )
        if rng.random() < 0.4:
            lines.append(
                f"option decimals={rng.randrange(9)}; option dispwidth={rng.randint(10, 20)}; display p, c, 'text';"
            )
    lines.append("File f / 'out.txt' /; put f;")
    for _ in range(rng.randint(3, 9)):
        lines.append(
            rng.choice(
                (
                    f"f.{rng.choice(('nd', 'nr', 'nj', 'lj', 'sj', 'tj'))} = {rng.randint(0, 3)};",
                    f"f.{rng.choice(('nw', 'lw', 'sw', 'tw'))} = {rng.randint(0, 16)};",
                    f"f.pc = {rng.choice((0, 2, 3, 4, 5, 6, 8))};",
                    f"loop((i,t), put v(i,t){rng.choice((':', ':<', ':>', ':<>'))}{rng.randint(0, 14)}:{rng.randint(0, 6)});  put /;",
                    f"loop(i, put i.tl{rng.choice((':', ':<', ':>', ':<>'))}{rng.randint(0, 14)}, p(i), i.te(i) @{rng.randint(1, 60)} '|' /);",
                    f"put 'text':{rng.randint(0, 9)} {rng.choice(('/', '//', '#3', '@5', ''))} c, d /;",
                    "loop(m(i,t), put m(i,t), i.tl, t.tl /);",
                    "put v.ts, i.ts, system.date:0:0 /;".replace(
                        ", system.date:0:0", ""
                    ),
                )
            )
        )
    lines.append("putclose f;")
    return "\n".join(lines) + "\n"


def layouts_of_data(rng):
    """Data statements in many spellings, with an error now and then."""
    labels = rng.sample(LABELS, rng.randint(3, 7))
    sep = lambda: rng.choice((", ", ",", "\n    ", " , "))
    val = lambda: rng.choice(
        ("- 7", "yes", "1 2", "2d1", "4.", "1,5")
        if rng.random() < 0.03
        else ("1", "-2.5", "+3", ".5", "1e3", "eps", "na", "inf", "-inf", "1E-2", "17")
    )
    out = [rng.choice(("Set", "SETS", "set")) + " i 'rows' /"]
    multi = rng.random() < 0.6
    for x in labels:
        out[-1] += (
            x
            + rng.choice(
                (
                    "",
                    "",
                    " 'some text'",
                    " text",
                    ' "quoted, comma"',
                    " plain words here",
                )
            )
            + sep()
        )
    out[-1] = out[-1].rstrip(", \n") + rng.choice(("/;", " / ;", ",/;"))
    out.append("Alias (i,j);")
    out.append(
        "Set r / "
        + rng.choice(
            ("r1*r9", "r01*r12", "r9*r12", "r12*r9", "1*5", "a1b*a4b", "r1 * r3, x")
        )
        + " /, n(i,r);"
    )
    pick = lambda: rng.choice(labels)
    group = lambda: rng.choice(
        (
            pick(),
            pick(),
            "({},{})".format(*tuple(rng.sample(labels, 2))),
            "#i",
            "set.i",
            f"{labels[0]}*{labels[-1]}",
        )
        if rng.random() < 0.1
        else (pick(), pick(), "({},{})".format(*tuple(rng.sample(labels, 2))))
    )
    out.append(
        f"Parameter p(i) / {sep().join(f'{group()}{rng.choice((chr(32), chr(32) + chr(61) + chr(32)))}{val()}' for _ in range(rng.choice((1, 1, 2, 3))))} /;"
    )
    out.append(
        f"Parameter q(i,j) / {sep().join(f'{group()}{rng.choice((chr(46), chr(32) + chr(46), chr(46) + chr(32)))}{group()} {val()}' for _ in range(rng.choice((1, 1, 2))))} /;"
    )
    out.append(
        f"Scalar {rng.choice(('s', 's text here', chr(115) + ' ' + repr('quoted')))} / {val()} /{rng.choice((';', chr(10) + '   u / 3 /;', ', u;'))}"
    )
    cols = rng.sample(labels, rng.randint(1, len(labels)))
    wide = max(map(len, labels)) + 3
    head = " " * wide + "".join(c.center(wide + 4) for c in cols)
    out.append(
        f"Table t(i,j){rng.choice(('', ' text', chr(32) + repr('text')))}\n{head}"
    )
    for x in rng.sample(labels, rng.randint(1, len(labels))):
        cells = [(val() if rng.random() < 0.6 else "").center(wide + 4) for _ in cols]
        row = x.ljust(wide) + "".join(cells)
        if rng.random() < 0.08:
            row = " " * rng.randint(1, 5) + row
        out.append(row.rstrip())
        if rng.random() < 0.1:
            out.append("* a comment")
    out.append(";")
    if rng.random() < 0.4:
        out.append(
            "$onDelim\nTable cs(i,*)\n"
            + ",".join(["dummy", "a", "b c", "d"][: rng.randint(2, 4)])
        )
        for x in rng.sample(labels, rng.randint(1, len(labels))):
            out.append(
                ",".join(
                    [
                        x.strip("'\""),
                        *(rng.choice((val(), "")) for _ in range(rng.randint(0, 3))),
                    ]
                )
            )
        out.append("$offDelim\n;\ndisplay cs;")
    if multi:
        out.insert(0, "$onMulti")
    out.append("display i, r, p, q, s, t; Parameter y(r); y(r) = ord(r); display y;")
    return "\n".join(out) + "\n"


def models(rng):
    """Repeated LP and MIP solves with changing sets and data; duals are used later."""
    r = rng
    n, m = r.randint(2, 5), r.randint(2, 4)
    kind = r.choice(("lp", "lp", "mip", "rmip"))
    var = {"lp": "Positive", "mip": r.choice(("Binary", "Integer")), "rmip": "Integer"}[
        kind
    ]
    num = lambda lo, hi: r.choice((str(r.randint(lo, hi)), f"{r.uniform(lo, hi):.2f}"))
    out = [
        f"Set i /i1*i{n}/, k /k1*k{m}/, s /s1*s{r.randint(2, 4)}/, on(i), act(k); on(i) = yes; act(k) = yes;",
        f"Parameter c(i), a(k,i), b(k), rep(s,*,*), z0; c(i) = {num(1, 9)} + mod(ord(i)*{r.randint(2, 7)}, 5); a(k,i)$(mod(ord(i)+ord(k),{r.randint(2, 4)}) <> 1) = {num(1, 5)} + ord(i)/{r.randint(1, 4)};",
        f"b(k) = {num(10, 60)}*ord(k);",
        f"Positive Variable y(i,k), sl(k); {var} Variable x(i); Variable z;",
        "Equations obj, res(k), lnk(i,k), lo(i);",
    ]
    sense = r.choice(("maximizing", "max", "minimizing"))
    if sense == "minimizing":
        out += [
            "obj.. z =e= sum(on, c(on)*x(on)) + 100*sum(act, sl(act));",
            "res(act(k)).. sum(on(i), a(k,i)*x(i)) + sl(k) =g= b(k);",
        ]
    else:
        out += [
            "obj.. z =e= sum(on(i), c(i)*x(i)) - 2*sum(act, sl(act));",
            f"res(act(k)).. sum(on(i), a(k,i)*x(i)) =l= b(k) + sl(k){r.choice(('', '$(ord(k) > 1)'))};",
        ]
    out += [
        r.choice(
            (
                "lnk(on(i),k)$(ord(k) = 1).. y(i,k) =l= x(i+1) + 1;",
                "lnk(i,act)$on(i).. y(i,act) =e= x(i)$on(i);",
                "lnk(i,k)$(on(i) and act(k)).. x(i) =g= y(i,k-1);",
            )
        ),
        f"lo(i)$(on(i) and ord(i) > 1).. x(i) {r.choice(('=l=', '=g=', '=n='))} {num(0, 6)};",
        f"x.up(i) = {r.choice(('10', '1', '25', '7.5', '100', 'ord(i)*3'))}; sl.up(k) = {r.choice(('inf', '5', '1000'))}; y.up(i,k) = 50;",
        r.choice(
            (
                "Model mm /all/;",
                "Model mm 'the model' /obj, res, lnk, lo/;",
                "Model mm /all - lo/;",
            )
        ),
    ]
    if r.random() < 0.3:
        out.append(f"mm.holdfixed = {r.randint(0, 1)};")
    if r.random() < 0.3:
        out.append("option optcr = 0;")
    body = [
        f"solve mm using {kind} {sense} z;",
        "rep(s,i,'x') = x.l(i); rep(s,k,'dual') = res.m(k); rep(s,i,'rc') = x.m(i);",
        "rep(s,'stat','m') = mm.modelstat; rep(s,'stat','s') = mm.solvestat; rep(s,'n','row') = mm.numequ; rep(s,'n','col') = mm.numvar;",
    ]
    changes = [
        "on(i)$(ord(i) = ord(s)) = no;",
        "on(i) = yes; act(k) = ord(k) <> ord(s);",
        f"b(k) = b(k)*{num(0, 2)};",
        "c(i) = c(i)$(ord(i) <> ord(s)) + 1;",
        f"x.fx('i1') = {num(0, 4)};",
        "x.lo(i) = 0; x.up(i) = 8;",
        "c(i) = c(i) + sum(act(k), abs(res.m(k))*a(k,i))/10;",
        "a(k,i)$(ord(k) = ord(s)) = 0;",
        f"x.lo(i)$(ord(i) = 2) = {num(0, 12)};",
        "if(mm.modelstat <> 1, b(k) = b(k) + 20);",
        "z0 = z.l; b(k)$(z0 > 50) = b(k)/2;",
    ]
    body += r.sample(changes, r.randint(1, 3))
    out.append("loop(s,\n  " + "\n  ".join(body) + "\n);")
    out.append(
        "option rep:4:1:1; display rep, on, act, x.l, res.m, res.l, res.up, y.m;"
    )
    return "\n".join(out) + "\n"


def nonlinear(rng):
    """Small systems with a known form: CES demand, Cobb-Douglas, Cournot, quadratic."""
    r = rng
    n = r.randint(1, 4)
    f = lambda lo, hi: f"{r.uniform(lo, hi):.3f}"
    kind = r.choice(("cns", "mcp", "nlp", "qcp", "cns"))
    out = [
        f"Set i /i1*i{n}/, on(i); on(i) = {r.choice(('yes', 'yes', 'yes', 'ord(i) > 1', 'no'))};",
        f"Parameter al(i), be(i); al(i) = {f(0.1, 3)} + ord(i)/7; be(i) = {f(0.1, 0.9)}/ord(i); Scalar inc /{f(1, 200)}/;",
    ]
    start = r.choice(("1", "0.1", "10", "100", "0", "ord(i)"))
    if r.random() < 0.3:
        out.append(f"option {kind} = {'ipopt' if kind != 'mcp' else 'default'};")
    if kind == "cns":
        out.append(
            r.choice(
                (
                    "Positive Variables q(i), pp(i); Variable y; Equations d(i), sp(i), bu; d(on).. q(on)*pp(on) =e= al(on)*y; sp(on).. q(on) =e= 2*pp(on)**be(on); bu.. y =e= inc; pp.lo(i) = 1e-4;",
                    "Variables q(i), pp; Equations d(i), mk; d(on).. q(on) =e= al(on)*(pp + 0.1)**(-be(on)); mk.. sum(on, q(on)) =e= inc/50; pp.lo = 0; pp.l = "
                    + start
                    + ";",
                    "Variables q(i), pp(i); Equations d(i), sp(i); d(on).. log(q(on)) =e= al(on) - be(on)*pp(on); sp(on).. q(on) =e= sqr(pp(on)) + 1; q.lo(i) = 1e-3; pp.l(i) = 1;",
                    "Variables q(i), pp(i); Equations d(i), sp(i); d(on).. q(on)*pp(on) =e= inc; sp(on).. q(on) - pp(on) =e= al(on);"
                    + r.choice(("", " q.lo(i) = 0.01;")),
                )
            )
        )
        out += [f"q.l(i) = {start};", "Model sys /all/; solve sys using cns;"]
    elif kind == "mcp":
        out.append(
            r.choice(
                (
                    f"Positive Variables q(i), pp; Equations d(i), mk; d(i).. al(i) + be(i)*q(i) =g= pp; mk.. sum(i, q(i)) =g= inc/20 - {f(0.1, 2)}*pp; Model sys /d.q, mk.pp/;",
                    "Positive Variables q(i), w; Equations d(i), mk; d(i).. al(i)*w**be(i) =g= 2 - q(i)/10; mk.. 10 =g= sum(i, q(i)/(1 + w)); w.lo = 0.01; Model sys /d.q, mk.w/;",
                    "Variables q(i); Equations d(i); d(i).. al(i) - inc/50 + be(i)*sum(i.local, q(i)) =n= 0; q.lo(i) = 0; q.up(i) = 2; Model sys /d.q/;",
                )
            )
        )
        out += [
            f"q.l(i) = {start};",
            r.choice(("", "q.fx('i1') = 1;")),
            "solve sys using mcp;",
        ]
    else:
        out.append(
            r.choice(
                (
                    "Positive Variable q(i); Variable u; Equations d, bu; d.. u =e= sum(on, be(on)*log(q(on) + 0.01)); bu.. sum(on, al(on)*q(on)) =l= inc;",
                    "Positive Variable q(i); Variable u; Equations d, bu; d.. u =e= -sum(on, sqr(q(on) - al(on))) - sum((on,i), q(on)*q(i))/20; bu.. sum(on, q(on)) =l= inc/100;",
                    "Positive Variable q(i); Variable u; Equations d, bu; d.. u =e= -sum(on, al(on)*sqr(q(on))) + 3; bu.. sum(on, q(on)) =g= 1;",
                    "Positive Variable q(i); Variable u; Equations d, bu; d.. u =e= prod(on, (q(on) + 1)**be(on)); bu.. sum(on, al(on)*q(on)) =e= inc;",
                )
            )
        )
        out += [
            f"q.l(i) = {start}; q.up(i) = {r.choice(('inf', '50', '3'))};",
            "Model sys /all/; solve sys using nlp maximizing u;",
        ]
    out.append("display q.l, q.m, sys.modelstat, sys.solvestat, sys.numvar;")
    if r.random() < 0.5:
        out.append(
            f"inc = inc*{f(0.5, 1.5)}; solve sys using {kind if kind in ('cns', 'mcp') else 'nlp maximizing u'}; display q.l, d.l, d.m;".replace(
                "using nlp maximizing u", "using nlp maximizing u"
            )
        )
    return "\n".join(x for x in out if x) + "\n"


def directives(rng):
    """Compile-time variables, conditions, macros and files."""
    r = rng
    out = [
        "$onEmpty" if r.random() < 0.3 else "$offSymXref",
        "Set i /a,b,c/; Parameter p(i) /a 1, b 2/; Scalar acc /0/;",
    ]
    names = ["v1", "V2", "scen", "path", "n"]
    word = lambda: r.choice(
        (
            "base",
            "HIGH",
            "3",
            "0.5",
            "'two words'",
            '"x y"',
            "",
            "a",
            "%v1%",
            "%n%",
            "-4",
            "1e3",
        )
    )
    cond = lambda: r.choice(
        (
            f"set {r.choice(names)}",
            f"not set {r.choice(names)}",
            f'"%{r.choice(names)}%" == "{word().strip(chr(34))}"',
            f"%{r.choice(names)}% == {word() or 0}",
            "declared p",
            "defined zz",
            "exist params.inc",
            "not exist none.inc",
            f"setglobal {r.choice(names)}",
            "dimension 1 p",
            f"%{r.choice(names)}%x == x",
            "errorfree",
            "partype p",
            "settype i",
            "not declared i",
        )
    )
    num = lambda: r.choice(
        (
            "1",
            "2",
            "3 > 2",
            "%n%",
            "card(i)",
            "(1+2)*3",
            "%n% >= 2",
            "5/2",
            "mod(7,3)",
            "max(1,%n%)",
            "round(2.567,1)",
            "%n%+1 = 4 and 1",
            "2**3",
            "sqrt(16)",
        )
    )
    out.append(f"$set n {r.randint(1, 4)}")
    for k in range(r.randint(5, 14)):
        acc = f"acc = acc + {k + 1};"
        out.append(
            r.choice(
                (
                    f"$set{r.choice(('', '', 'Global', 'Local'))} {r.choice(names)} {word()}",
                    f"$drop{r.choice(('', 'Global', 'Local'))} {r.choice(names)}",
                    f"$if {cond()} {acc}",
                    f"$ifi {cond()} {acc}",
                    f"$ifE {num()} {acc}",
                    f"$eval n {num()}",
                    f"$evalGlobal {r.choice(names)} {num()}",
                    f"$ifThen {cond()}\n{acc}\n$elseIf {cond()}\nacc = -acc;\n$else\nacc = acc*2;\n$endIf",
                    f"$ifThenI.t{k} {cond()}\n{acc}\n$endIf.t{k}",
                    f"$ifThenE {num()}\n{acc}\n$else\nacc = 0.5*acc;\n$endIf",
                    f"$log value %{r.choice(names)}% %n%",
                    f"display \"%{r.choice(names)}%\", '%system.fn%';",
                    f"$macro mc{k}(x,y) (&x*2 + y{r.choice(('', '&&3'))})\nacc = mc{k}(acc,{r.randint(1, 9)});",
                    f"$macro mn{k} (acc+1)\nacc = mn{k}*2;",
                    f"$echo {acc} > f{k}.inc\n$include f{k}.inc",
                    f"$onEcho{r.choice(('', 'V', 'S'))} > g{k}.inc\n{acc}\n* %n%\n$offEcho\n$include 'g{k}.inc'",
                    f"$onEcho > h{k}.inc\nacc = acc + %2;\n$if '%3' == '' $exit\nacc = acc*%1;\n$offEcho\n$batInclude h{k}.inc 2 3{r.choice(('', ' 4', ' ' + chr(34) + 'x y' + chr(34)))}",
                    f"$goto l{k}\nacc = 1e6;\n$label l{k}",
                    "$onText\nacc = 1e9;\n$offText",
                    "$onInline\nacc = acc /* note */ + 1;",
                    "$onEolCom\nacc = acc + 1; !! note",
                    f"p('a') = {r.choice(('%n%', '%v1%', '2'))};",
                    f"$if {cond()} $set {r.choice(names)} {word()}",
                    f"$if {cond()} $goto m{k}\nacc = acc + 100;\n$label m{k}",
                    "$ifThen %n% == 2\n$set scen two\n$elseIfE %n% > 2\n$set scen more\n$endIf\n$log %scen%",
                )
            )
        )
    out.append("display acc, p;")
    return "\n".join(out) + "\n"


def cge(rng):
    """Calibrated CGE models of random size, units, closure and shock, as CNS, MCP or NLP with a dummy objective."""
    r = rng
    n, m = r.randint(2, 5), r.randint(2, 3)
    unit = r.choice((1, 1, 1000, 1e6, 0.001))
    kind = r.choice(("cns", "cns", "mcp", "nlp"))
    sec, fac = [f"s{k + 1}" for k in range(n)], ["lab", "cap", "land"][:m]
    ces = r.random() < 0.5
    num = lambda v: f"{v * unit:.10g}"
    use = lambda rows, lo, hi: "\n".join(
        x.ljust(6)
        + "".join(
            num(r.randint(lo, hi)).rjust(13) if r.random() < 0.9 or i == 0 else " " * 13
            for i, _ in enumerate(sec)
        )
        for x in rows
    )
    head = " " * 6 + "".join(x.rjust(13) for x in sec)
    shock = r.choice(
        (
            "tx('s1') = {v};",
            "tf(f,'s1') = {v};",
            "en('lab') = en('lab')*(1 + {v});",
            "tx(i) = {v};",
            "g(i) = {v}*c0(i);",
            "tfp('s2') = 1 + {v};",
        )
    )
    out = [
        f"$title CGE {n} sectors",
        f"Set i /{','.join(sec)}/, f /{','.join(fac)}/, sc /base, small, large/; Alias (i,j), (f,ff);",
        f"Table fd(f,i) factor use\n{head}\n{use(fac, 1, 60)} ;",
        f"Table io(i,j) intermediate\n{head}\n{use(sec, 0, 25)} ;",
        "Parameter va0(i), z0(i), c0(i), a(i,j), sh(f,i), b(i), th(i), en(f), tx(i), tf(f,i), g(i), tfp(i), d(f,i), rho;",
        "va0(i) = sum(f, fd(f,i)); z0(i) = va0(i) + sum(j, io(j,i));",
        "c0(i) = z0(i) - sum(j, io(i,j));",
        "* keep final demand positive by scaling intermediate use down",
        "Scalar k /1/; k = min(1, smin(i, 0.7*z0(i)/max(sum(j, io(i,j)), 1e-9))); io(i,j) = io(i,j)*k*0.5; z0(i) = va0(i) + sum(j, io(j,i)); c0(i) = z0(i) - sum(j, io(i,j));",
        "abort$(smin(i, c0(i)) <= 0) 'no final demand', c0;"
        if r.random() < 0.5
        else "c0(i) = max(c0(i), 0.001*z0(i));",
        "a(i,j) = io(i,j)/z0(j); en(f) = sum(i, fd(f,i)); th(i) = c0(i)/sum(j, c0(j)); tx(i) = 0; tf(f,i) = 0; g(i) = 0; tfp(i) = 1;",
        f"rho = {r.choice((-1, 0.5, 0.2, -0.3, -4))};",
        "sh(f,i) = fd(f,i)/va0(i);"
        if not ces
        else "sh(f,i)$fd(f,i) = fd(f,i)**(1-rho)/sum(ff$fd(ff,i), fd(ff,i)**(1-rho));",
        "b(i) = va0(i)/prod(f$fd(f,i), fd(f,i)**sh(f,i));"
        if not ces
        else "b(i) = va0(i)/sum(f$fd(f,i), sh(f,i)*fd(f,i)**rho)**(1/rho);",
        "Positive Variables Z(i), X(f,i), C(i), P(i), PV(i), W(f), Y; Variable dummy;",
        "Equations ez(i), ex(f,i), ep(i), ec(i), em(i), ef(f), ey, eo;",
    ]
    if ces:
        out += [
            "ez(i).. Z(i)*va0(i)/z0(i) =e= tfp(i)*b(i)*sum(f$fd(f,i), sh(f,i)*X(f,i)**rho)**(1/rho);",
            "ex(f,i)$fd(f,i).. X(f,i) =e= Z(i)*va0(i)/z0(i)*(PV(i)*sh(f,i)*(tfp(i)*b(i))**rho/(W(f)*(1+tf(f,i))))**(1/(1-rho));",
        ]
    else:
        out += [
            "ez(i).. Z(i)*va0(i)/z0(i) =e= tfp(i)*b(i)*prod(f$fd(f,i), X(f,i)**sh(f,i));",
            "ex(f,i)$fd(f,i).. W(f)*(1+tf(f,i))*X(f,i) =e= sh(f,i)*PV(i)*Z(i)*va0(i)/z0(i);",
        ]
    out += [
        "ep(i).. P(i)*(1-tx(i)) =e= PV(i)*va0(i)/z0(i) + sum(j, a(j,i)*P(j));",
        "ec(i).. P(i)*C(i) =e= th(i)*(Y - sum(j, P(j)*g(j)));",
        "em(i).. Z(i) =e= C(i) + g(i) + sum(j, a(i,j)*Z(j));",
        "ef(f)$(ord(f) > 1).. sum(i$fd(f,i), X(f,i)) =e= en(f);",
        "ey.. Y =e= sum(f, W(f)*en(f)) + sum(i, tx(i)*P(i)*Z(i)) + sum((f,i)$fd(f,i), tf(f,i)*W(f)*X(f,i));",
        "eo.. dummy =e= 0;",
        f"Z.l(i) = z0(i); X.l(f,i) = fd(f,i); C.l(i) = c0(i); P.l(i) = 1; PV.l(i) = 1; W.l(f) = 1; Y.l = sum(f, en(f)); W.fx({r.choice((chr(39) + 'lab' + chr(39), chr(39) + 'lab' + chr(39)))}) = 1;",
    ]
    if r.random() < 0.8:
        out.append(
            "Z.lo(i) = 1e-4*z0(i); X.lo(f,i)$fd(f,i) = 1e-4*fd(f,i); C.lo(i) = 1e-5*z0(i); P.lo(i) = 1e-3; PV.lo(i) = 1e-3; W.lo('cap') = 1e-3;"
        )
    if r.random() < 0.3:
        out.append(
            f"Z.l(i) = z0(i)*{r.choice((0.5, 2, 5, 1.1))}; P.l(i) = {r.choice((0.5, 2, 1.2))};"
        )
    rows = "ez.PV, ex.X, ep.Z, ec.C, em.P, ef.W, ey.Y"
    out.append(
        f"Model m /{rows}/;"
        if kind == "mcp"
        else "Model m /ez, ex, ep, ec, em, ef, ey/;"
        if kind == "cns"
        else "Model m /all/;"
    )
    out.append(
        r.choice(
            (
                "",
                "m.holdfixed = 1;",
                "option iterlim = 500;",
                "option cns = ipopt, nlp = ipopt;",
            )
        )
    )
    solve = {
        "cns": "solve m using cns;",
        "mcp": "solve m using mcp;",
        "nlp": "solve m using nlp minimizing dummy;",
    }[kind]
    v = r.choice((0.1, 0.3, 0.6, -0.1, -0.3))
    out += [
        "Parameter rep(sc,*,*), wal(sc);",
        "loop(sc,",
        f"  if(ord(sc) = 2, {shock.replace('{v}', str(v / 5))}); if(ord(sc) = 3, {shock.replace('{v}', str(v))});",
        f"  {solve}",
        "  rep(sc,i,'z') = Z.l(i)/z0(i); rep(sc,i,'p') = P.l(i); rep(sc,f,'w') = W.l(f); rep(sc,'stat','m') = m.modelstat;",
        f"  wal(sc) = round((sum(i, X.l('lab',i)$fd('lab',i)) - en('lab'))/en('lab'), 5); {r.choice(('', 'option clear = m;' if False else ''))}",
        ");",
        "display rep, wal;",
    ]
    return "\n".join(x for x in out if x) + "\n"


def growth(rng):
    """Dynamic models: optimal growth, storage and age structure over a random horizon."""
    r = rng
    t = r.randint(4, 25)
    f = lambda lo, hi: f"{r.uniform(lo, hi):.3f}"
    out = [
        f"Set t /{r.choice(('1', '2020', 't1', 't01'))[:-1] or ''}{'1' if False else ''}",
        "",
    ]
    first = r.choice((1, 2020))
    out = [
        f"Set t /{first}*{first + t}/, tf(t), tl(t); tf(t) = t.first; tl(t) = t.last;"
    ]
    kind = r.randrange(3)
    if kind == 0:
        out += [
            f"Scalar a /{f(0.2, 0.5)}/, d /{f(0.02, 0.2)}/, rho /{f(0.01, 0.1)}/, eta /{r.choice((0.5, 2, 1.5))}/, k0; k0 = (a/(rho+d))**(1/(1-a)); Variables u, k(t), c(t); Equations o, l(t), e(t);",
            f"o.. u =e= sum(t, (1+rho)**(1-ord(t))*{r.choice(('log(c(t))', 'c(t)**(1-eta)/(1-eta)'))}){r.choice((' + sum(tl, 10*log(k(tl)))', ' + 1/rho*(1+rho)**(1-card(t))*sum(tl, log(k(tl)**a - d*k(tl)))'))};",
            "l(t+1).. k(t+1) =e= (1-d)*k(t) + k(t)**a - c(t);"
            if r.random() < 0.7
            else "l(t+1).. k(t+1) =l= (1-d)*k(t) + k(t)**a - c(t);",
            "e(tl).. k(tl) =g= 0.5*k0;",
            f"k.lo(t) = 0.01; c.lo(t) = 0.001; k.l(t) = k0; c.l(t) = 0.5; k.fx(tf) = {r.choice(('0.3', '0.9', '1.5'))}*k0; c.up(tl) = 1;",
            "Model m /all/; solve m using nlp maximizing u; display k.l, c.l, l.m; Parameter r(t); r(t)$(not tl(t)) = l.m(t+1)/(l.m(t) + 1$(not l.m(t))); display r;",
        ]
    elif kind == 1:
        out += [
            f"Parameter p(t), dd(t); p(t) = {r.randint(20, 60)} + {r.randint(5, 20)}*sin({f(0.3, 2)}*ord(t)); dd(t) = 3 + mod(ord(t)*{r.randint(2, 7)}, 5); Positive Variables s(t), b(t), v(t); Variable c; Equations bal(t), cy, o;",
            f"bal(t).. s(t) =e= {r.choice(('s(t-1)', 's(t--1)'))}*{f(0.8, 1)} + b(t) - dd(t) - v(t); cy.. sum(tl, s(tl)) =g= {r.randint(0, 6)}; o.. c =e= sum(t, p(t)*b(t) - 0.5*p(t)*v(t){r.choice(('', ' + 0.1*sqr(b(t))'))});",
            f"s.up(t) = {r.randint(5, 30)}; b.up(t) = {r.randint(8, 30)}; v.up(t) = 5; Model m /all/; solve m using {{}} min c; display s.l, b.l, bal.m, m.modelstat;",
        ]
        out[-1] = out[-1].format("qcp" if "sqr" in out[-2] else "lp")
    else:
        out += [
            f"Set g /g0*g4/; Parameter pop(g,t), sv(g) /g0 .98, g1 .97, g2 .9, g3 .6/, fr(g) /g1 {f(0.2, 0.9)}, g2 {f(0.1, 0.5)}/, w(t); pop(g,tf) = 100 - 10*ord(g);",
            "loop(t$(not tl(t)), pop(g+1,t+1) = sv(g)*pop(g,t); pop('g0',t+1) = sum(g, fr(g)*pop(g,t));); w(t) = sum(g$(ord(g) > 1 and ord(g) < 5), pop(g,t))/sum(g, pop(g,t)); option pop:1; display pop, w;",
            "Variables q(g,t), z; Equations e1(g,t), e2(t), o; e1(g+1,t+1).. q(g+1,t+1) =e= sv(g)*q(g,t); e2(t+1).. q('g0',t+1) =e= sum(g, fr(g)*q(g,t)); o.. z =e= sum((g,t), q(g,t)); q.fx(g,tf) = pop(g,tf);",
            "Model m /all/; solve m using lp min z; Scalar err; err = smax((g,t), abs(q.l(g,t) - pop(g,t))); err = round(err, 6); display err, z.l;",
        ]
    return "\n".join(out) + "\n"


def units(rng):
    """NLP and QCP whose variables differ by many orders of magnitude."""
    r = rng
    n = r.randint(2, 6)
    size = (
        [r.choice((1e-3, 1, 1e3, 1e6, 1e8)) for _ in range(n)]
        if r.random() < 0.5
        else [r.choice((1e4, 1e6, 1e7))] * n
    )
    d = lambda lo, hi, u=None: ", ".join(
        f"{k + 1} {r.uniform(lo, hi) * (u[k] if u else 1):.6g}" for k in range(n)
    )
    big = sum(size)
    out = [
        f"Set i /1*{n}/; Alias (i,j); Parameter q0(i) /{d(1, 9, size)}/, p0(i) /{d(1, 9)}/, el(i) /{d(0.3, 2.5)}/, sh(i) /{d(0.1, 0.6)}/; Positive Variables q(i), l(i); Variable z; Equations o, c, h(i);"
    ]
    out.append(
        r.choice(
            (
                f"o.. z =e= sum(i, p0(i)*q(i) - 0.5*p0(i)*sqr(q(i))/q0(i)/el(i)); c.. sum(i, q(i)) =l= {big * r.uniform(0.5, 6):.6g}; h(i).. q(i) =l= 2*q0(i);",
                f"o.. z =e= sum(i, p0(i)*q(i)) - sum(i, l(i)); h(i).. q(i) =e= q0(i)*(l(i)/q0(i))**sh(i); c.. sum(i, l(i)) =l= {big * r.uniform(0.5, 6):.6g}; l.lo(i) = 1e-4*q0(i);",
                "o.. z =e= sum(i, sqr(q(i) - q0(i))/q0(i)); c.. sum(i, p0(i)*q(i)) =e= 1.2*sum(i, p0(i)*q0(i)); h(i).. l(i) =e= q(i)/p0(i);",
                "o.. z =e= sum(i, q(i)*log(q(i)/q0(i))); c.. sum(i, q(i)) =e= 1.5*sum(i, q0(i)); h(i).. l(i) =g= 0.1*q(i); q.lo(i) = 1e-6*q0(i);",
            )
        )
    )
    sense = "min" if "sqr(q(i) - q0" in out[-1] or "log(" in out[-1] else "max"
    out.append(
        f"q.l(i) = {r.choice(('q0(i)', '1', '0', '10*q0(i)'))}; l.l(i) = {r.choice(('q0(i)', '1'))}; l.up(i) = 1e3*q0(i);"
    )
    if r.random() < 0.4:
        out.append("option nlp = ipopt;")
    out.append(
        f"Model m /all/; solve m using nlp {sense} z; Parameter rel(i); rel(i) = q.l(i)/q0(i); display rel, z.l, c.m, m.modelstat;"
    )
    return "\n".join(out) + "\n"


def gdx(rng):
    """Data sent through GDX at compile and at run time: renamed, projected, filtered, with special values."""
    w = World(rng, special=0.2)
    r = w.r
    out = [
        "$onUndf",
        *w.head,
        "Variable x(i,t); Equation e(i); x.l(i,t) = v(i,t)$(mapval(v(i,t)) = 0); x.up(i,t) = 7; x.m(i,'{}') = eps; e.l(i) = ord(i);".format(
            w.sets["t"][0].strip("'\"")
        ),
    ]
    out.append(
        r.choice(
            (
                "execute_unload 'a.gdx', i, t, a, b, m, p, q, v, w, c, d, x, e;",
                "execute_unload 'a.gdx';",
                "execute_unload 'a.gdx', p, v=wv, q, i, a, m, x, c, w=v, t, b, d, e;",
            )
        )
    )
    out.append(
        "$onEmpty\nSet i2(*) / /, t2(*) / /, m2(i,t) / /, a2(i) / /; Parameter p2(i) / /, v2(i,t) / /, vs(*,*) / /, xl(i,t) / /, xu(i,t) / /, back(t,i) / /; Scalar c2 /0/;\n$offEmpty"
    )
    for _ in range(r.randint(3, 8)):
        out.append(
            r.choice(
                (
                    "execute_load 'a.gdx', p2=p;",
                    "execute_load 'a.gdx', v2=v;",
                    "execute_load 'a.gdx', vs=v;",
                    "execute_load 'a.gdx', m2=m, a2=a;",
                    "execute_loaddc 'a.gdx', v2=w;",
                    "execute_load 'a.gdx', xl=x.l, xu=x.up;",
                    "execute_load 'a.gdx', x;",
                    "execute_load 'a.gdx', c2=c;",
                    "execute_load 'a.gdx', a2<p;",
                    "execute_load 'a.gdx', i2<v.dim1, t2<v.dim2;",
                    "p(i) = 0; execute_load 'a.gdx', p;",
                    "execute_load$(card(p) > 1) 'a.gdx', p2=q;",
                    "option a2 < v2; ",
                    "option back < v2;",
                    "option p2 < v2;",
                    "option clear = v2;",
                    f"a2({w.r.choice(('i', 'a'))}) = yes;",
                    "execute_unload 'b.gdx', v2, m2; execute_load 'b.gdx', v2;",
                    "execute_unload$(card(a) > 0) 'c.gdx', a2=a;",
                    "x.l(i,t) = 0; execute_loadpoint 'a.gdx';",
                )
            )
        )
        if r.random() < 0.3:
            out.append(w.assign())
    out.append(
        "display i2, t2, m2, a2, p2, v2, vs, xl, xu, x.l, x.m, x.up, e.l, c2, back;"
    )
    text = "\n".join(out)
    if r.random() < 0.6:
        text += "\n$onEcho > in.gms\n$offEcho\n" + r.choice(
            (
                "Set k /k1*k4/, kk(k) /k2,k4/; Parameter y(k) /k1 1, k2 eps, k4 -3/;\n$gdxOut z.gdx\n$unload k kk y\n$gdxOut\nSet n(*); Parameter yy(*);\n$gdxIn z.gdx\n$load n=k yy=y\n$gdxIn\ndisplay n, yy;",
                "Set k /k1*k4/; Parameter y(k) /k1 1, k2 5, k4 -3/;\n$gdxOut z.gdx\n$unload y k=kset\n$gdxOut\nSet n(*), part /k1,k2/; Parameter yy(part);\n$gdxIn z.gdx\n$load n<y yy=y\n$gdxIn\ndisplay n, yy;",
                "Set k /k1*k3/, k9 /k1,k2/; Parameter y(k) /k1 1, k3 2/;\n$gdxOut z.gdx\n$unload\n$gdxOut\nParameter yy(k9);\n$gdxIn z.gdx\n$loadDC yy=y\n$gdxIn\ndisplay yy;",
            )
        )
    return text + "\n"


def discrete(rng):
    """Small MIP, MIQCP and MINLP: fixed cost, lots, choice, integer cuts in a loop."""
    r = rng
    n = r.randint(2, 6)
    d = lambda lo, hi: ", ".join(f"i{k + 1} {r.randint(lo, hi)}" for k in range(n))
    kind = r.choice(("mip", "mip", "miqcp", "minlp"))
    term = {
        "mip": "0",
        "miqcp": f"0.{r.randint(1, 9)}*sum(i, sqr(x(i) - {r.randint(0, 4)}))",
        "minlp": f"sum(i, {r.choice(('exp(x(i)/4)', '5*log(1 + x(i))', 'x(i)**1.5', '10/(1 + x(i))'))})",
    }[kind]
    out = [
        f"Set i /i1*i{n}/, cut /c1*c4/, act(cut); act(cut) = no; Parameter f(i) /{d(1, 40)}/, c(i) /{d(1, 12)}/, cap(i) /{d(3, 15)}/, old(cut,i), z0(cut);",
        f"Binary Variable y(i); {r.choice(('Integer', 'Integer', 'Positive'))} Variable x(i); Variable z; Equations o, dem, lim(i), cuts(cut), few;",
        f"o.. z =e= sum(i, f(i)*y(i) + c(i)*x(i)) + {term}; dem.. sum(i, x(i)) =g= {r.randint(3, 25)}; lim(i).. x(i) =l= cap(i)*y(i); few.. sum(i, y(i)) =l= {r.randint(1, n)};",
        "cuts(act).. sum(i$(old(act,i) > 0.5), 1 - y(i)) + sum(i$(old(act,i) < 0.5), y(i)) =g= 1; x.up(i) = cap(i); old(cut,i) = 0;",
        f"Model m /all/; m.optcr = 0; {r.choice(('', 'option optca = 0;', 'm.prioropt = 1; y.prior(i) = ord(i);'))}",
        f"loop(cut, solve m using {kind} min z; z0(cut) = z.l$(m.modelstat = 1 or m.modelstat = 8) + na$(m.modelstat <> 1 and m.modelstat <> 8); old(cut,i) = round(y.l(i)); act(cut) = yes; {r.choice(('', 'break$(m.modelstat > 8);'))});",
        "display z0, old, m.modelstat; Set up(cut); up(cut)$(ord(cut) > 1) = z0(cut) < z0(cut-1) - 1e-6 and z0(cut) <> na and z0(cut-1) <> na; abort$card(up) 'cuts improve the optimum', z0;",
    ]
    out[-1] = "display z0, old, m.modelstat;"
    return "\n".join(out) + "\n"


SHAPES = {
    "gdx": gdx,
    "discrete": discrete,
    "units": units,
    "cge": cge,
    "growth": growth,
    "mutate": mutate,
    "algebra": algebra,
    "layout": layout,
    "data": layouts_of_data,
    "models": models,
    "nonlinear": nonlinear,
    "directives": directives,
}


def program(seed, shape=None):
    names = sorted(SHAPES)
    name = shape or names[seed % len(names)]
    return name, SHAPES[name](random.Random(f"{name}.{seed}"))


# The number of programs of each shape. Seeds start at 0.
SEEDS = {
    "mutate": 1000,
    "algebra": 1000,
    "layout": 500,
    "data": 1000,
    "directives": 600,
    "gdx": 400,
    "models": 200,
    "growth": 100,
    "nonlinear": 300,
    "cge": 150,
    "units": 40,
    "discrete": 40,
}
# The changed loop condition leaves these without an end.
ENDLESS = {"mutate.117", "mutate.698"}

STATEMENTS = """set i /a,b/, d(i); parameter p(i) /a 1, b 2/, q(i); scalar s /1/; variable x(i), z; equation e(i), o; file f /o.txt/;
e(i).. x(i) =g= p(i); o.. z =e= sum(i, x(i)); model m /all/; x.l(i) = 1; q(i) = 1;
"""
FORMS = {
    "assign": "s = 2",
    "index": "p(i) = 3",
    "cond": "p(i)$(ord(i)=1) = 4",
    "attr": "x.up(i) = 5",
    "display": "display s, p",
    "text": "display 'hello'",
    "abort": "abort$(s > 50) 'big', s",
    "solve": "solve m using lp min z",
    "solve2": "solve m min z using lp",
    "option": "option decimals = 2",
    "clear": "option clear = q",
    "put": "put f 'x' s",
    "putclose": "putclose f",
    "set": "set k /k1,k2/",
    "setdecl": "set k",
    "param": "parameter r(i)",
    "paramtext": "parameter r(i) some text",
    "paramdata": "parameter r(i) /a 1/",
    "scalar": "scalar r /3/",
    "alias": "alias(i,j)",
    "var": "positive variable y",
    "eqn": "equation g",
    "def": "e(i).. x(i) =g= 2*p(i)",
    "model": "model n /e,o/",
    "loop": "loop(i, s = s + 1)",
    "if": "if(s > 0, s = 3)",
    "set dyn": "d(i) = yes",
    "unload": "execute_unload 'a.gdx', p",
    "mattr": "m.optcr = 0.1",
    "table": "table w(i,i)\n   a b\na  1 2",
    "break": "loop(i, break)",
    "file": "file h /h.txt/",
}


def semicolons():
    """Each ordered pair of statements without the semicolon between them."""
    for a, first in FORMS.items():
        for b, second in FORMS.items():
            if a == b or b == "table":
                continue
            head = STATEMENTS + "d(i)$(ord(i)=1) = yes;\n"
            if "def" in (a, b):
                head = head.replace("e(i).. x(i) =g= p(i);", "")
            for gap, place in ((" ", "line"), ("\n", "lines")):
                yield (
                    f"{a}/{b}/{place}",
                    head + first + gap + second + ";\ndisplay s, p, q;\n",
                )


def cases():
    """The written programs, small programs for single faults, and the random ones."""
    files = {
        p.name: base64.b64encode(p.read_bytes()).decode()
        for p in sorted((HERE / "inc").iterdir())
    }

    def job(source, name="job.gms"):
        options = {"allow_file_io": True, "filename": name}
        return {"source": source, "files": files, "options": options}

    for folder in ("programs", "reduced"):
        for path in sorted((HERE / folder).glob("*.gms")):
            yield f"{folder}.{path.stem}", job(path.read_text(), path.name), None
    for n, source in enumerate((HERE / "faults.txt").read_text().split("----\n"), 1):
        yield f"fault.{n}", job(source), None
    for name, source in semicolons():
        yield f"semicolon.{name}", job(source), None
    for shape, count in SEEDS.items():
        for seed in range(count):
            name = f"{shape}.{seed}"
            if name not in ENDLESS:
                yield name, job(program(seed, shape)[1]), None
