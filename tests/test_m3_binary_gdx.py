"""Binary GDX reader and writer. Set OPENGAMS_MANAGE_WB_DIR to also run on real files."""

import base64
import glob
import json
import math
import os
import random
import struct
import tempfile
import time
import unittest
import zlib
from unittest import mock

from opengams import run_gams
from opengams.errors import OpenGAMSError
from opengams.gdx import binary
from opengams.gdx.binary import GdxFile, is_gdx, write_gdx
from opengams.gdx.model import EPS, EQU_TYPES, NA, UNDF, VAR_TYPES, GdxSymbol
from opengams.gdx.ogdx import context_to_ogdx_dict, load_ogdx
from opengams.lang.runtime import ExecutionContext, ParamSymbol

INF = math.inf

# Written by the official GDX library (compressed, synthetic content): reference from other code.
OFFICIAL = base64.b64decode("""
AjQSBHhWNBIIGC1EVPshCUB7B0dBTVNHRFgHAAAAAQAAAD9HRFggTGlicmFyeSBDKysgVjcgKEFVRElUKSBUaHUgRGVjIDI0IDEw
OjQ0OjMxIDIwMjYgYXJtNjQgbWFjT1MNb3JhY2xlIGRyaXZlcmC1KQGZAQAAAAAAAJICAAAAAAAAcQIAAAAAAAAxBAAAAAAAAJkB
AAAAAAAARgQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAaBl9EQVRBXwECAAAAAQAAAAIAAAABAAYCBf8BADN4
nGOLd3EMcYxnYmNgYGAEYiYgZgZiDiifmZGZiZmZmYWRkZVLQtcl5Lcip8N/AG84BV4BACB4nGOLd3EMcYxnZGRgYEBgLgYw8HRg
ZWVi+w8AQqEDiAZfREFUQV8AAQAAAAEFBgoAAAAAAIBWQAoAAAAAAIBWQAb/AAAYBl9EQVRBXwEBAAAAAwAAAAMAAAABAAb/AQAi
eJxji3dxDHGMZzzBwMDACcQXgJiRgY1pFA4i+B8Alk8KvwEA1XicdZGxEoIwDIZb8FAXFgfXzu666+7kxOSVkpMo0B4tyOM5+hK+
i1WKFu/M0rvk/5L8aXQ8JPvdcUYIoXgjfVD3kmBIRAINgu4L9Ew84eSjfkW8LZBryNgVTc7QyZoRQP4DKydTD2+D94DoA2gFAnnB
Wl40diUaeN1ot6DfSUHom5nrHFUJlbHMkJwIqc3GcxCuR4hMzyAMtuCa1onXno5uFddQ8M4ayWTJsaLvylRfUCnIwhRP5he9D+gS
KtmccmYkS4EJWaoatL1JD0T9Fz0BtxE4wQAAHgZfU0VUVF8CAAAAAApmaXJzdCBjaXR5Bl9TRVRUXwEBnHicHdPLipNBFEXh8Hca
8WGE1LlWzXXmrHHcBIwS0DJg+54+kns5OHu0vklBPb9++fT59e/pdHr3cru+vf24vX+57g8f77fvv57+7K/Hvp4f9/3t/FPzdHv8
Ph73Y1+OPY5tx/Zjx7Hz2HXsPvY89nra46IbOtO5LnSpK13rpk6dqTN1ps7UmTpTZ+pMnakzda7O1bk6V+fqXJ2rc3WuztWFulAX
6kJdqAt1oS7UhbpQl+pSXapLdaku1aW6VJfqUl2pK3WlrtSVulJX6kpdqSt1ra7VtbpW1+paXatrda2u1U11U91UN9VNdVPdVDfV
TXVT3VK31C11S91St9QtdUvdUrfWWe98YQZjjDPBJFNMM5NBDMRADMRADMRADMRADMRAGMIQhjCEIQxhCEMYwhCOcIQjHOEIRzjC
EY5wRCACEYhABCIQgQhEIAKRiEQkIhGJSEQiEpGIRBSiEIUoRCEKUYhCFKIQjWhEIxrRiEY0ohGNaMRETMRETMRETMRETMRETMRC
LMRCLMRCLMRCLMRCrPX8/7f+AzE8zcoAABIGX0FDUk9fAAAAAAZfQUNST18BACZ4nGOLd/H3DY5nZGBgYCsuSSwpLWaDiLADRUCi
/4EAKgQA+AgMlQ==
""")


def bits(value):
    """A record value in a form where NA, UNDF and EPS are distinct."""
    if isinstance(value, str):
        return value
    return tuple(struct.pack("<d", v) for v in (value if isinstance(value, tuple) else (value,)))


def plain(symbol):
    return (symbol.name, symbol.kind, symbol.dim, symbol.text, symbol.domain, symbol.subtype,
            symbol.alias_of, {k: bits(v) for k, v in symbol.records.items()})


def sym(name, kind, dim=0, records=None, **more):
    more.setdefault("domain", ["*"] * dim)
    return GdxSymbol(name, kind, dim, records=records or {}, **more)


def sample():
    """Every symbol kind, variable and equation type, special value and domain flavour."""
    symbols = [
        sym("i", "set", 1, {("Seattle",): "first city", ("san-diego",): "", ("Zürich",): "First City"},
            text="cities — ünï"),
        sym("one", "set", 1, {("Seattle",): ""}, subtype="singleton"),
        sym("ij", "set", 2, {("Seattle", "new-york"): "x" * 255}, domain=["i", "*"]),
        sym("j", "alias", 1, alias_of="i", text="Aliased with i"),
        sym("everything", "alias", 1, alias_of="*", text="Aliased with *"),
        sym("k", "alias", 1, alias_of="j", text="Aliased with j"),
        sym("p", "par", 1, {("Seattle",): UNDF, ("san-diego",): NA, ("Zürich",): EPS}, domain=["j"]),
        sym("q", "par", 1, {(f"v{n}",): v for n, v in enumerate(
            (INF, -INF, 0.0, 1.0, -1.0, 0.5, 2.0, math.pi, -1e-300, 1e299))}),
        sym("relaxed", "par", 2, {("new-york", "Seattle"): 1.0}, domain=["nowhere", "i"]),
        sym("outside", "par", 1, {("elsewhere",): 1.0}, domain=["i"]),
        sym("scalar", "par", records={(): 42.25}),
        sym("noscalar", "par"),
        sym("empty", "par", 3),
        sym("emptyset", "set", 1),
    ]
    values = (1.5, EPS, -INF, INF, 1.0)
    symbols += [sym(f"v_{t}", "var", 1, {("Seattle",): values, ("san-diego",): (NA, UNDF, 0.0, 100.0, 10.0)},
                    subtype=t) for t in VAR_TYPES]
    symbols += [sym(f"e_{t}", "equ", 0, {(): values}, subtype=t) for t in EQU_TYPES.values()]
    for dim in (2, 5, 20):
        keys = [tuple(f"k{r // 100}" if d < dim - 2 else f"k{r // 7}" if d == dim - 2 else f"k{r}"
                      for d in range(dim)) for r in range(300)]
        symbols.append(sym(f"d{dim}", "par", dim, {k: r * 1.25 for r, k in enumerate(keys)}))
    symbols.append(sym("allzero", "par", 1, {(f"k{r}",): 0.0 for r in range(300)}))
    return symbols


class Temp(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = directory.name
        self.path = os.path.join(self.dir, "t.gdx")

    def write(self, symbols, **kw):
        write_gdx(self.path, symbols, **kw)
        with GdxFile(self.path) as g:
            g.load_all()
        return g

    def raw(self, data):
        with open(self.path, "wb") as f:
            f.write(data)
        return self.path

    def load(self, data):
        with GdxFile(self.raw(data)) as g:
            return g.load_all()


class RoundTripTest(Temp):
    def test_runtime_unload_uses_variable_default_lower_bound(self):
        run_gams("Binary Variable x; Variable y; x.l = 1; y.l = 1; execute_unload 't.gdx', x,y;", base_dir=self.dir)

        with GdxFile(self.path) as file:
            self.assertEqual(file.load("x").records[()][2], 0.0)
            self.assertEqual(file.load("y").records[()][2], -math.inf)

    def test_multidimensional_record_bytes(self):
        records = {
            ("b", "a"): (2.0, -1.0, 0.5, 7.25, -7.25),
            ("a", "b"): (1.0, 0.0, EPS, NA, UNDF),
            ("a", "a"): (INF, -INF, 0.0, EPS, 1.0),
        }
        symbol = sym("x", "var", 2, records, subtype="free")
        for compress in (False, True):
            g = self.write([symbol], uels=["a", "b"], compress=compress)
            self.assertEqual(
                [((a, b), bits(records[a, b])) for a, b in sorted(records)],
                [(key, bits(value)) for key, value in g.symbols["x"].records.items()],
            )
            with GdxFile(self.path) as g:
                position, _, packed, _ = g._info["x"]
                self.assertEqual(
                    b"\x06_DATA_\x02" + struct.pack("<5i", 3, 1, 2, 1, 2)
                    + b"\x01\x00\x00\x02\x03\x05\x04\x06"
                    + b"\x03\x06\x05\x04\x01\x00"
                    + b"\x01\x01\x00\x09\x07\x08" + struct.pack("<BdBd", 10, 7.25, 10, -7.25)
                    + b"\xff",
                    g._region(position, packed, 128),
                )

    def test_every_feature_both_compressions(self):
        for compress in (False, True):
            symbols = sample()
            g = self.write(symbols, compress=compress)
            self.assertEqual(compress, g.compressed)
            self.assertEqual(7, g.version)
            self.assertIn("OpenGAMS", g.producer)
            self.assertEqual([s.name for s in symbols], [s.name for s in g.symbols.values()])
            for before in symbols:
                self.assertEqual(plain(before), plain(g.symbols.find(before.name.upper())))
                self.assertEqual(len(before.records), g.record_count(before.name))

    def test_element_widths(self):
        # byte, word and integer offsets, and deltas around the one-byte limit
        labels = [f"e{n}" for n in range(70000)]
        symbols = [
            sym("steps", "par", 1, {(labels[n],): 3.0 for n in (0, 1, 2, 254, 255, 256, 600)}),
            sym("word", "par", 2, {(labels[n % 3], labels[n]): 3.0 for n in range(0, 3000, 7)}),
            sym("all", "set", 1, {(u,): "" for u in labels}),
            sym("wide", "par", 2, {("e0", "e69999"): 1.0, ("e5", "e3"): 2.0, ("e69999", "e0"): 3.0}),
        ]
        for compress in (False, True):
            g = self.write(symbols, uels=labels, compress=compress)
            self.assertEqual(labels, g.uels)
            for before in symbols:
                self.assertEqual(before.records, g.symbols[before.name].records)

    def test_label_case_blanks_and_uel_order(self):
        symbols = [sym("a", "par", 1, {("Alpha ",): 1.0, ("beta",): 2.0}),
                   sym("b", "par", 1, {("ALPHA",): 3.0, ("gamma",): 4.0})]
        g = self.write(symbols, uels=["gamma", "unused"])
        self.assertEqual(["gamma", "unused", "Alpha", "beta"], g.uels)
        self.assertEqual({("Alpha",): 3.0, ("gamma",): 4.0}, g.symbols["b"].records)

    def test_lazy_loading(self):
        write_gdx(self.path, sample(), compress=True)
        with GdxFile(self.path) as g:
            self.assertEqual(3, g.record_count("I"))
            self.assertFalse(g.symbols["i"].records)
            self.assertIs(g.load("i"), g.load("I"))
            self.assertFalse(g.symbols["q"].records)
            with self.assertRaises(OpenGAMSError):
                g.load("absent")
        with self.assertRaises(OpenGAMSError):
            g.load("q")

    def test_structure(self):
        write_gdx(self.path, [sym("p", "par", 1, {("a",): 7.5, ("b",): 0.0})])
        with open(self.path, "rb") as f:
            data = f.read()
        self.assertEqual(struct.pack("<BHBiBd", 2, 0x1234, 4, 0x12345678, 8, math.pi), data[:17])
        self.assertEqual(b"\x7b\x07GAMSGDX" + struct.pack("<ii", 7, 0), data[17:34])
        at = data.index(struct.pack("<i", 19510624))
        offsets = struct.unpack_from("<6q", data, at + 4)
        for offset, mark in zip(offsets, (b"_SYMB_", b"_UEL_", b"_SETT_", b"_ACRO_", None, b"_DOMS_")):
            if mark:
                self.assertEqual(mark, data[offset + 1:offset + 1 + len(mark)])
        record = (b"\x06_DATA_\x01" + struct.pack("<iii", 2, 1, 2)
                  + b"\x01\x00\x0a" + struct.pack("<d", 7.5) + b"\x02\x05\xff")
        self.assertIn(record, data)
        # compressed: zlib blocks of at most 32 KiB
        big = sym("big", "par", 1, {(f"e{n}",): 1.0 for n in range(30000)})
        write_gdx(self.path, [big], compress=True)
        with GdxFile(self.path) as g:
            position = g._info["big"][0]
            self.assertEqual(30000, len(g.load("big").records))
        with open(self.path, "rb") as f:
            f.seek(position)
            self.assertEqual(1, f.read(1)[0])


class OfficialFileTest(Temp):
    def test_reads_the_official_library(self):
        symbols = self.load(OFFICIAL)
        self.assertEqual(["i", "j", "u", "p", "x", "cost", "r", "big"], [s.name for s in symbols.values()])
        self.assertEqual({("Seattle",): "first city", ("San-Diego",): ""}, symbols["i"].records)
        self.assertEqual(("i", "*"), (symbols["j"].alias_of, symbols["u"].alias_of))
        p = symbols["p"]
        self.assertEqual(["j", "*"], p.domain)
        expect = {("Seattle", "und"): UNDF, ("Seattle", "na"): NA, ("Seattle", "pinf"): INF,
                  ("Seattle", "minf"): -INF, ("Seattle", "eps"): EPS, ("San-Diego", "pi"): math.pi}
        self.assertEqual({k: bits(v) for k, v in expect.items()}, {k: bits(v) for k, v in p.records.items()})
        self.assertEqual(("positive", ["i"]), (symbols["x"].subtype, symbols["x"].domain))
        self.assertEqual({("Seattle",): (50.0, 0.0, 0.0, INF, 1.0)}, symbols["x"].records)
        self.assertEqual(("e", {(): (0.0, 1.0, 90.0, 90.0, 1.0)}), (symbols["cost"].subtype, symbols["cost"].records))
        self.assertEqual(["status"], symbols["r"].domain)
        self.assertEqual(200, len(symbols["big"].records))


class DamagedOgdxTest(Temp):
    def test_one_error_names_file_and_place(self):
        def sets(*elements, domain=("*",)):
            return {"sets": {"t": {"domain": domain, "elements": elements}}}

        def values(*records, domain=("*",)):
            return {"parameters": {"p": {"domain": domain, "values": records}}}

        a = {"key": ["a"], "value": 1}
        for data, message in (
            (sets(["a", "b"], ["c"], domain=["*", "*"]), r"set 't'.elements\[1\]"),
            (sets(["a"], ["a", "b"]), r"set 't'.elements\[1\]"),
            (sets(["a", "b"]), "does not fit the domain"),
            (sets(["a"], ["A"]), "occurs twice"),
            (sets([None]), "is not a label"),
            (sets(domain=["i j"]), "not the name of a set"),
            (values(a, a), r"parameter 'p'.values\[1\]: key .* occurs twice"),
            (values({"key": ["a"]}), "has no 'value'"),
            (values({**a, "valeu": 2}), "unknown entry 'valeu'"),
            (values({**a, "value": 10**400}), "non-numeric"),
            ('{"parameters": {"p": {"domain": [], "values": [{"key": [], "value": 1e999}]}}}', "too large"),
            ('{"sets": {"i": {}, "I": {}}}', "symbol 'I' is given twice"),
            ('{"sets": {"i": {}, "i": {}}}', "'i' is given twice"),
            ({"sets": {"i": {}}, "parameters": {"i": {}}}, "'i' is given twice"),
            ({"sets": {"": {}}}, "not a symbol name"),
            ({"sets": {"i": {"domain": [], "elements": [], "description": None}}}, "must be a string"),
            ({"version": "2.0"}, "version '2.0' is not supported"),
            ({"version": "1.abc"}, "version '1.abc' is not supported"),
            ({"title": 123}, "title must be a string"),
            (sets(["a"], ["a "]), "occurs twice"),
            ({"labels": ["a", "", "A"]}, "labels: 'a' occurs twice"),
            (sets([], domain=[]), "has no label"),
            ('{"sets": {"i": {"domain": [], "elements": [["\\ud800"]]}}}', "surrogates not allowed"),
            ({"sets": {"i": {"domain": ["*"]}}}, "set 'i' has no 'elements'"),
            ({"parameters": {"p": {"domain": ["*"]}}}, "parameter 'p' has no 'values'"),
            ({"variables": {"x": {"domain": ["*"], "type": "free"}}}, "variable 'x' has no 'records'"),
            ({"equations": {"e": {"domain": [], "records": [{"key": [], "level": 1}]}}}, r"records\[0\] has no 'marginal'"),
            ({"sets": {"i": {"domain": ["*"], "elements": [["a"]], "texts": []}}}, "1 elements, but 0 texts"),
            ({"acronyms": ["na"]}, "not those of special values"),
            ({"acronyms": ["1e2"]}, "acronyms must be different names"),
            ('{"sets":' * 100_000, "recursion"),
        ):
            with self.subTest(message=message):
                with open(self.path, "w", encoding="utf-8") as file:
                    file.write(data if isinstance(data, str) else json.dumps(data))
                with self.assertRaisesRegex(OpenGAMSError, "t.gdx.*" + message):
                    run_gams("Set t; Parameter p; execute_load 't.gdx';", base_dir=self.dir)

    def test_special_values_texts_and_acronyms_survive(self):
        values = (NA, UNDF, EPS, INF, -INF, 1e301, 2e301, -5.0)
        keys = [(f"k{n}",) for n in range(len(values))]
        source = [sym("k", "set", 1, {key: text for key, text in zip(keys, ("", "NA", "é", "", "", "", "", ""))}),
                  sym("p", "par", 1, dict(zip(keys, values))), sym("s", "par", records={(): NA})]
        for kind, subtype in (("var", "free"), ("var", "positive"), ("var", "binary"), ("equ", "e"), ("equ", "g")):
            for field in range(5):
                source.append(sym(f"{kind}_{subtype}_{field}", kind, 1, {
                    key: tuple(v if n == field else n + 1.5 for n in range(5)) for key, v in zip(keys, values)}, subtype=subtype))
        write_gdx(self.path, source, acronyms=("red", "blue"))
        declared = "Set known / k0*k7 /; " + " ".join(f"{dict(set='Set', par='Parameter', var='Variable', equ='Equation')[item.kind]} "
                            f"{item.name}{'(*)' if item.dim else ''};" for item in source)
        names = ",".join(item.name for item in source)
        run_gams(f"Acronym red, blue; {declared} execute_load 't.gdx', {names}; execute_unload 'a.json';", base_dir=self.dir)
        run_gams(f"Acronym blue, red; {declared} execute_load 'a.json', {names}; execute_unload 'b.gdx';", base_dir=self.dir)
        with GdxFile(os.path.join(self.dir, "b.gdx")) as g:
            g.acronyms = ("red", "blue")
            got = g.load_all()
        for symbol in source:
            with self.subTest(symbol=symbol.name):
                self.assertEqual({k: bits(v) for k, v in got[symbol.name].records.items()},
                                 {k: bits(v) for k, v in symbol.records.items()})
        with self.assertRaisesRegex(OpenGAMSError, "a.json, symbol p: acronym blue is not declared"):
            run_gams("Acronym red; Parameter p(*); execute_load 'a.json', p;", base_dir=self.dir)

    def test_files_of_older_versions(self):
        records = [{"key": ["a"], "value": None}, {"key": ["b"], "value": "EPS"}, {"key": ["c"], "value": 2e301}]
        with open(self.path, "w", encoding="utf-8") as file:
            json.dump({"format": "ogdx", "version": "1.0", "title": "", "sets": {}, "variables": {}, "equations": {}, "parameters": {
                "p": {"domain": ["*"], "description": "", "is_scalar": False, "values": records}}}, file)
        load = "Set known / a, b, c /; Parameter p(*); execute_load 't.gdx', p;"
        ctx = run_gams("Acronym red, blue; " + load, base_dir=self.dir)  # NA, and the second acronym of the reader
        self.assertEqual([bits(v) for v in ctx.params["p"].values.values()], [bits(v) for v in (NA, EPS, 2e301)])
        with self.assertRaisesRegex(OpenGAMSError, "acronym number 2 is not declared.*do not tell acronyms from numbers"):
            run_gams("Acronym red; " + load, base_dir=self.dir)

    def test_acronyms_keep_their_names(self):
        for name, others in (("blue", "red, blue"), ("red", "red, blue"), ("red", "green, blue, red")):
            run_gams(f"Acronym {name}; Parameter p(*) / a {name} /; execute_unload 'a.json', p;", base_dir=self.dir)
            ctx = run_gams(f"Acronym {others}; Set known / a /; Parameter p(*); execute_load 'a.json', p;", base_dir=self.dir)
            self.assertEqual(ctx.params["p"].values, {("a",): 1e301 * (ctx.acronyms.index(name) + 1)}, name)
        fresh = ExecutionContext()  # takes over the acronyms of the file, as its symbols
        load_ogdx(fresh, os.path.join(self.dir, "a.json"))
        self.assertEqual((fresh.acronyms, fresh.params["p"].values), (["red"], {("a",): 1e301}))
        ctx = ExecutionContext(acronyms=["inf", "red"])
        ctx.params["p"] = ParamSymbol("p", ["*"], values={("a",): 2e301})
        self.assertEqual(context_to_ogdx_dict(ctx)["acronyms"], ["red"])
        ctx.params["p"].values["b",] = 1e301
        with self.assertRaisesRegex(OpenGAMSError, "cannot hold the acronym 'inf'"):
            context_to_ogdx_dict(ctx)

    def test_infinity_literals_and_byte_order_mark(self):
        with open(self.path, "w", encoding="utf-8-sig") as file:
            file.write('{"parameters": {"p": {"domain": ["*"], "values": [{"key": [1], "value": -Infinity}]}}}')
        ctx = run_gams("Set known / 1 /; Parameter p(*); execute_load 't.gdx', p;", base_dir=self.dir)
        self.assertEqual(ctx.params["p"].values, {("1",): -INF})


class ErrorTest(Temp):
    def fails(self, data, pattern=""):
        with self.assertRaisesRegex(OpenGAMSError, pattern):
            self.load(data)

    def test_not_gdx(self):
        missing = os.path.join(self.dir, "none.gdx")
        self.assertFalse(is_gdx(missing))
        self.assertFalse(is_gdx(self.raw(b"")))
        self.assertFalse(is_gdx(self.raw(b"name,value\n" * 10)))
        self.assertTrue(is_gdx(self.raw(OFFICIAL)))
        with self.assertRaisesRegex(OpenGAMSError, "none.gdx"):
            GdxFile(missing)
        self.fails(b"PK\x03\x04" + bytes(100), "t.gdx: not a GDX file")
        self.fails(OFFICIAL[:26] + struct.pack("<i", 6) + OFFICIAL[30:], "version 6")

    def test_hostile_values(self):
        write_gdx(self.path, [sym("p", "par", 1, {("a",): 7.5, ("b",): 8.5})])
        with open(self.path, "rb") as f:
            data = f.read()

        def patch(old, new):
            self.assertIn(old, data)
            return data.replace(old, new, 1)

        head = b"\x06_DATA_\x01" + struct.pack("<iii", 2, 1, 2)
        self.fails(patch(head + b"\x01\x00", head + b"\x01\x63"), "corrupt")  # element out of range
        self.fails(patch(head + b"\x01", head + b"\x00"), "corrupt")  # record code 0
        self.fails(patch(b"\x06_DATA_\x01", b"\x06_DATA_\x02"), "dimension")
        self.fails(patch(b"\x01p" + struct.pack("<q", data.index(head)), b"\x01p" + struct.pack("<q", -5)), "corrupt|outside")
        entry = struct.pack("<qi", data.index(head), 1)
        self.fails(patch(entry, entry[:8] + struct.pack("<i", -1)), "bad symbol")
        self.fails(patch(b"\x05_UEL_" + struct.pack("<i", 2), b"\x05_UEL_" + struct.pack("<i", 2**31 - 1)), "count")
        acronym = patch(struct.pack("<d", 7.5), struct.pack("<d", 3 * 10.0e300))
        self.fails(acronym, "acronym number 3 is not declared")

        self.fails(patch(b"\x01b", b"\x01A"), "symbol p: .*differ only in case")
        self.fails(patch(b"\x01p", b"\x01\x07"), "bad symbol")
        self.fails(patch(struct.pack("<d", 7.5), struct.pack("<d", 1.5e301)), "impossible value")

    def test_shifted_element_numbers(self):
        write_gdx(self.path, [sym("p", "par", 1, {("a",): 7.5, ("b",): 8.5})], uels=("a", "b", "c"))
        with open(self.path, "rb") as f:
            data = f.read()
        self.fails(data.replace(struct.pack("<iii", 2, 1, 2), struct.pack("<iii", 2, 2, 2), 1), "above the declared range")
        records = {("a", "b"): 1.5, ("a", "c"): 2.5, ("b", "b"): 3.5}
        write_gdx(self.path, [sym("p", "par", 2, records)], uels=("a", "b", "c", "d"))
        with open(self.path, "rb") as f:
            data = f.read()
        bounds = struct.pack("<iiii", 1, 2, 2, 3)
        self.assertEqual(self.load(data.replace(bounds, struct.pack("<iiii", 1, 200, 2, 200)))["p"].records, records)
        unsorted = data.replace(b"\x01\x00\x00\x0a", b"\x01\x00\x02\x0a", 1)  # a.b becomes a.d, before a.c
        self.assertNotEqual(unsorted, data)
        self.fails(unsorted, "declared range")
        for damaged in ((1, 1, 2, 3), (1, 2, 2, 2), (1, 2, 3, 3), (2, 2, 2, 3)):
            with self.subTest(bounds=damaged):
                self.fails(data.replace(bounds, struct.pack("<iiii", *damaged)), "declared range")

    def test_offsets_below_the_declared_minimum(self):
        # so many labels that offsets take four bytes, which can be negative
        uels = [f"k{n}" for n in range(1, 65539)]
        for dim in (1, 3):
            write_gdx(self.path, [sym("p", "par", dim, {("k2",) * dim: 11.0, ("k65538",) * dim: 22.0})], uels=uels)
            with open(self.path, "rb") as f:
                data = f.read()
            first = data.index(b"\x06_DATA_") + 8 + 4 + 8 * dim + 1
            for d in range(dim):
                at = first + 4 * d
                self.assertEqual(data[at:at + 4], bytes(4))
                with self.subTest(dim=dim, position=d):
                    self.fails(data[:at] + struct.pack("<i", -1) + data[at + 4:], "outside the declared range")

    def test_unknown_types_and_full_singletons(self):
        for kind, subtype, code in (("equ", "g", 54), ("var", "free", 5), ("set", "singleton", 1)):
            value = "" if kind == "set" else (1.0,) * 5
            write_gdx(self.path, [sym("e", kind, 1, {("a",): value}, subtype=subtype)])
            with open(self.path, "rb") as f:
                data = f.read()
            entry = data.index(struct.pack("<iB", 1, binary._KINDS.index(kind)), data.index(b"_SYMB_")) + 5
            self.assertEqual(data[entry:entry + 4], struct.pack("<i", code))
            with self.subTest(kind=kind):
                self.fails(data[:entry] + struct.pack("<i", 999) + data[entry + 4:], "symbol e has the unknown type 999")
        two = sym("s", "set", 1, {("a",): "", ("b",): ""})
        write_gdx(self.path, [two])
        with open(self.path, "rb") as f:
            data = f.read()
        entry = data.index(struct.pack("<iB", 1, 0), data.index(b"_SYMB_")) + 5
        with open(self.path, "wb") as f:
            f.write(data[:entry] + struct.pack("<i", 1) + data[entry + 4:])
        with GdxFile(self.path) as gdx:  # OpenGAMS 0.4.1 wrote such files
            self.assertEqual(gdx.load("s").records, {("a",): ""})
        two.subtype = "singleton"
        with self.assertRaisesRegex(OpenGAMSError, "at most one element"):
            write_gdx(self.path, [two])

    def test_section_offset_beyond_the_file(self):
        at = OFFICIAL.index(struct.pack("<i", 19510624)) + 4 + 4 * 8  # the fifth offset
        self.fails(OFFICIAL[:at] + struct.pack("<q", 2**62) + OFFICIAL[at + 8:], "t.gdx: corrupt")

    def test_compressed_block_without_its_end(self):
        write_gdx(self.path, [sym("p", "par", 1, {(f"k{n}",): 7.0 for n in range(500)})], compress=True)
        with open(self.path, "rb") as f:
            data = f.read()
        at = data.index(b"\x78\x9c")
        size = struct.unpack(">H", data[at - 2:at])[0]
        self.assertGreater(len(self.load(data)["p"].records), 0)
        cut = zlib.compressobj()
        cut = cut.compress(zlib.decompress(data[at:at + size])) + cut.flush(zlib.Z_SYNC_FLUSH)  # all data, no checksum
        # with the last bytes of the old block, all offsets stay right
        self.fails(data[:at - 3] + struct.pack(">BH", 1, len(cut)) + cut + data[at + len(cut):], "corrupt")

    def test_zlib_bomb(self):
        write_gdx(self.path, [sym("p", "par", 1, {("a",): 7.5})])
        with open(self.path, "rb") as f:
            data = f.read()

        def entry(position, compressed):
            return b"\x01p" + struct.pack("<qiBiiiBBB", position, 1, 1, 0, 1, 0, 0, 0, compressed)

        # point the symbol at one extra block that inflates to 50 MB
        old = entry(data.index(b"\x06_DATA_"), 0)
        self.assertIn(old, data)
        bomb = binary.zlib.compress(bytes(50_000_000))
        block = struct.pack(">BH", 1, len(bomb)) + bomb
        self.fails(data.replace(old, entry(len(data), 1)) + block, "larger than the format allows")

    def test_fuzz(self):
        random.seed(1234)
        write_gdx(self.path, sample()[:8])
        with open(self.path, "rb") as f:
            plain_file = f.read()
        start = time.time()
        for data in (OFFICIAL, plain_file):
            cases = [data[:n] for n in range(0, len(data), 7)]
            for _ in range(600):
                broken = bytearray(data)
                for _ in range(random.choice((1, 1, 2, 8))):
                    at = random.randrange(len(broken))
                    if random.random() < 0.3:
                        broken[at:at + 4] = struct.pack("<i", random.choice((-1, 0, 2**31 - 1, 10**6)))
                    else:
                        broken[at] = random.randrange(256)
                cases.append(bytes(broken))
            for case in cases:
                try:
                    self.load(case)
                except OpenGAMSError:
                    pass
        self.assertLess(time.time() - start, 30)

    def test_old_code_page_text(self):
        self.assertEqual(["é€", "\x81"], [binary._decode(b) for b in (b"\xe9\x80", b"\x81")])

    def test_writer_limits(self):
        for bad in (
            sym("1x", "par"),
            sym("p", "par", 21),
            sym("p", "par", 1, {("a" * 64,): 1.0}),
            sym("p", "par", 1, {("b\x01c",): 1.0}),
            sym("p", "par", 1, {("a'\"",): 1.0}),
            sym("p", "par", 1, {("a", "b"): 1.0}),
            sym("p", "par", 1, {("a",): 1.0, ("A",): 2.0}),
            sym("p", "par", 1, {("a",): 1e301}),
            sym("p", "par", 1, {("a",): "text"}),
            sym("p", "par", text="é" * 128),
            sym("s", "set", 1, {("a",): "x" * 256}),
            sym("v", "var", 1, {("a",): (1.0, 2.0)}),
            sym("v", "var", subtype="nonsense"),
            sym("j", "alias", alias_of="later"),
            sym("p", "par", 1, domain=["a", "b"]),
        ):
            with self.subTest(bad=bad), self.assertRaises(OpenGAMSError):
                write_gdx(self.path, [bad])
        with self.assertRaisesRegex(OpenGAMSError, "twice"):
            write_gdx(self.path, [sym("p", "par"), sym("P", "par")])
        self.assertEqual([], os.listdir(self.dir))

    def test_failed_write_keeps_the_old_file(self):
        self.raw(b"precious")
        with self.assertRaises(OpenGAMSError):
            write_gdx(self.path, [sym("p", "par", records={(): 1.0}), sym("q", "par", records={(): "x"})])
        with mock.patch("os.replace", side_effect=OSError("disk full")), self.assertRaises(OpenGAMSError):
            write_gdx(self.path, [])
        with open(self.path, "rb") as f:
            self.assertEqual(b"precious", f.read())
        self.assertEqual(["t.gdx"], os.listdir(self.dir))


@unittest.skipUnless(os.environ.get("OPENGAMS_MANAGE_WB_DIR"), "OPENGAMS_MANAGE_WB_DIR not set")
class RealDataTest(Temp):
    def test_load_and_round_trip(self):
        files = sorted(glob.glob(os.path.join(os.environ["OPENGAMS_MANAGE_WB_DIR"], "dat", "*.gdx")))
        self.assertTrue(files)
        count = records = 0
        seconds = 0.0
        for file in files:
            start = time.time()
            with GdxFile(file) as g:
                g.load_all()
            seconds += time.time() - start
            for s in g.symbols.values():
                self.assertEqual(g.record_count(s.name), len(s.records))
                count += 1
                records += len(s.records)
            for compress in (False, True):
                h = self.write(g.symbols.values(), uels=g.uels, compress=compress)
                self.assertEqual(g.uels, h.uels)
                self.assertEqual(list(g.symbols), list(h.symbols))
                for name, s in g.symbols.items():
                    self.assertTrue(plain(s) == plain(h.symbols[name]), f"{os.path.basename(file)}: {name}")
        print(f"\n{len(files)} files, {count} symbols, {records} records, loaded in {seconds:.2f} s")


if __name__ == "__main__":
    unittest.main()
