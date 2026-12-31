"""The strict comparison and user-visible comparison must remain independent."""

import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

import equivalence
import output_files
from run import before_solve, classify, hashes, with_files

from opengams.gdx.binary import write_gdx
from opengams.gdx.model import GdxSymbol


def case(value=1.0, status=1):
    return {
        "before": {"before": 1.0},
        "solves": [{"model_status": status, "solve_status": 1, "objective": value}],
        "state": {"displays": [{"data": value}]},
    }


def users(left, right, work=None):
    return equivalence.classify(left, right, work, before_solve(left, right))[0]


class UserParityTests(unittest.TestCase):
    def test_numeric_gates_are_independent(self):
        ref = case()
        self.assertEqual(classify(ref, case(1.0000001))[0], "equal")
        self.assertEqual(users(ref, case(1.0000001)), "different")
        self.assertEqual(users(ref, case(1.000000005)), "equal")
        self.assertEqual(users(case(0), case(1e-10)), "equal")
        self.assertEqual(users(case(0), case(1.01e-10)), "different")
        self.assertEqual(users(case(0), case("EPS")), "equal")
        self.assertEqual(users(case(0), case("NA")), "different")
        self.assertEqual(users(ref, case(status=2)), "different")
        wrong = case()
        wrong["solves"][0]["solve_status"] = 2
        self.assertEqual(users(ref, wrong), "different")
        wrong = case()
        wrong["state"]["displays"][0]["data"] = 1.0000005
        self.assertEqual(users(ref, wrong), "different")

    def test_before_and_unsolved_are_exact(self):
        ref, other = case(), case()
        other["before"]["before"] += 1e-12
        self.assertEqual(users(ref, other), "different")
        self.assertEqual(users({"state": [0.0]}, {"state": [-0.0]}), "different")
        self.assertEqual(users({"state": [1.0]}, {"state": [1 + 1e-12]}), "different")
        self.assertEqual(users({"state": ["EPS"]}, {"state": [0]}), "different")
        self.assertEqual(users({"state": [0]}, {"unsupported": {}}), "unsupported")

    def test_sparse_values_use_their_own_default_and_retain_shared_order(self):
        def data(*rows):
            v = case()
            v["state"]["params"] = {"p": {"records": list(rows)}}
            return v

        x, y, z = [["x"], 1.0], [["y"], 1e-12], [["z"], 2.0]
        self.assertEqual(users(data(x, y, z), data(x, z)), "equal")
        self.assertEqual(users(data(x, y, z), data(z, x)), "different")
        self.assertEqual(users(data(x, y, z), data(x, y)), "different")
        self.assertEqual(users(data(x, y, z), data(x, z, z)), "different")

    def test_only_model_instrumentation_is_ignored(self):
        ref, other = case(), case()
        for i, r in enumerate((ref, other)):
            r["state"]["models"] = {"m": {"results": {"iterusd": 2 * i, "nodusd": i}}}
        self.assertEqual(users(ref, other), "equal")
        other["state"]["params"] = {"iterusd": 1.0}
        ref["state"]["params"] = {"iterusd": 2.0}
        self.assertEqual(users(ref, other), "different")

    def test_error_meaning_and_origin(self):
        def error(s, **fields):
            return {
                "error": {
                    "kind": "EvaluationError",
                    "message": s,
                    "line": 3,
                    "file": "a.inc",
                    **fields,
                }
            }

        base = error("Division by zero")
        self.assertEqual(
            users(base, error("Division by zero in equation expression", col=5)),
            "equal",
        )
        for reason in [
            error("Division by zero", file="b.inc"),
            error("Division by zero", line=4),
            error("Division by zero", kind="ParseError"),
            error("Overflow"),
        ]:
            self.assertEqual(users(base, reason), "different")


class FileTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.root = self.work / "results"
        self.root.mkdir()

    def observation(self):
        v = case()
        v["files"] = hashes(self.root)
        output_files.retain(self.work, self.root, v["files"])
        return v

    def test_binary_gdx_records_preserve_labels_and_compare_numbers(self):
        def gdx(number, compress=False, label="A"):
            sym = GdxSymbol("x", "par", 1, records={(label,): number})
            write_gdx(self.root / "x.gdx", [sym], compress=compress)
            return self.observation()

        ref = gdx(1.0)
        packed = gdx(1.0, True)
        self.assertEqual(classify(ref, packed)[0], "different")
        self.assertEqual(users(ref, packed, self.work), "equal")
        self.assertEqual(users(ref, gdx(1 + 1e-9, True), self.work), "equal")
        self.assertEqual(users(ref, gdx(1 + 1e-7, True), self.work), "different")
        self.assertEqual(users(ref, gdx(1.0, True, "a"), self.work), "different")
        ref.pop("solves")
        packed.pop("solves")
        self.assertEqual(users(ref, packed, self.work), "equal")

    def test_workbooks_ignore_only_the_time_of_writing(self):
        def book(time, cell="1", order=1, parts=("docProps/core.xml", "xl/sheet.xml")):
            stamp = f'<dcterms:created xsi:type="W3CDTF">{time}</dcterms:created>'
            with zipfile.ZipFile(self.root / "x.xlsx", "w") as archive:
                for name, text in list(zip(parts, (stamp, cell)))[::order]:
                    archive.writestr(name, text)
            return self.observation()

        ref = book("2026-12-30T03:00:00Z")
        later = book("2026-12-30T04:00:01Z")
        self.assertEqual(classify(ref, later)[0], "different")
        self.assertEqual(users(ref, later, self.work), "equal")
        for other in (
            book("2026-12-30T04:00:01Z", "2"),
            book("2026-12-30T04:00:01Z", order=-1),
            book("unknown"),
        ):
            self.assertEqual(users(ref, other, self.work), "different")
        # The same text in a cell is data.
        a, b = (book("Z", f"<dcterms:created>{t}") for t in (1, 2))
        self.assertEqual(users(a, b, self.work), "different")

    def test_repeated_reference_supplies_only_unrepeatable_files(self):
        ref = {"state": 1, "files": {"a.xlsx": "1", "b.txt": "2"}}
        again = {"state": 1, "files": {"a.xlsx": "3", "b.txt": "2"}}
        self.assertEqual(with_files(ref, again), again)
        for other in (
            {**again, "state": 2},
            {**again, "files": {"a.xlsx": "3", "b.txt": "4"}},
            {**again, "files": {"a.xlsx": "3"}},
            {"failure": "time limit"},
        ):
            self.assertEqual(with_files(ref, other), ref)

    def test_gdx_sparse_parameters_use_implicit_zero_only_after_solving(self):
        def gdx(records, text=""):
            labels = GdxSymbol("i", "set", 1, records={(n,): "" for n in "abcd"})
            p = GdxSymbol("p", "par", 1, text=text, domain=["i"], records=records)
            write_gdx(self.root / "x.gdx", [labels, p])
            return self.observation()

        shared = {("a",): 1.0, ("c",): 2.0}
        ref = gdx({**shared, ("b",): -1e-10})
        other = gdx({**shared, ("d",): 9e-11})
        self.assertEqual(classify(ref, other)[0], "different")
        self.assertEqual(users(ref, other, self.work), "equal")
        self.assertEqual(users(ref, gdx(shared), self.work), "equal")
        for value in (1.01e-10, float("inf"), -0.0, 0.0):
            changed = gdx({**shared, ("d",): value})
            self.assertEqual(users(ref, changed, self.work), "different")
        self.assertEqual(users(ref, gdx(shared, "note"), self.work), "different")
        ref.pop("solves")
        other.pop("solves")
        self.assertEqual(users(ref, other, self.work), "different")

    def test_gdx_sparse_alignment_preserves_shared_order_and_multiplicity(self):
        def matches(x, y):
            return output_files._parameter_records(
                x, y, equivalence.compare, equivalence.close
            )

        a, b, c = [["a"], 1.0], [["b"], 1e-11], [["c"], 2.0]
        self.assertTrue(matches([a, b, c], [a, c]))
        self.assertFalse(matches([a, b, c], [c, a]))
        self.assertFalse(matches([a, b, c], [a, c, c]))
        self.assertFalse(matches([a, b, c], [a, [["c"], 2.1]]))

    def test_numbers_do_not_mask_integer_labels_or_overflows(self):
        for x, y in [
            ("1111111111", "1111111112"),
            ("id000001", "id000002"),
            ("1e400", "2e400"),
            ("007", "7"),
        ]:
            self.assertFalse(output_files._text(x, y, equivalence.close))

    def test_text_metadata_and_unavailable_outputs(self):
        def text(value):
            (self.root / "note.txt").write_bytes(value.encode())
            return self.observation()

        ref = text("ID20  -0.0,1.000000001\n")
        other = text("ID20  0.0,1.000000002\n")
        self.assertEqual(users(ref, other, self.work), "equal")
        for change in [
            "ID21  0.0,1.000000002\n",
            "ID20  0.0,1.0000003\n",
            "ID20  0.0,1.000000002\r\n",
            "ID20  0.0,1.0,0\n",
        ]:
            self.assertEqual(users(ref, text(change), self.work), "different")
        (self.work / "output-cache" / other["files"]["note.txt"]).unlink()
        self.assertEqual(users(ref, other, self.work), "different")


class AlternateOptimaTests(unittest.TestCase):
    def test_a_claim_needs_reverification_on_the_reference_model(self):
        from reference import observe

        job = {
            "source": "positive variables x,y; variable z; equations f,g; f.. z=e=x+y; g.. x+y=g=1; model m/all/; option lp=simplex; solve m using lp min z;"
        }
        ref, _ = observe(job)
        record = ref["solves"][0]
        self.assertEqual(record["model_status"], 1)
        self.assertEqual([x[0] for x in record["columns"]], ["z", "x", "y"])

        def other(point):
            return {**ref, "solves": [{**record, "primal": point}]}

        p = [1.0, 0.25, 0.75]
        self.assertEqual(equivalence.alternate_candidate(ref, other(p), ""), p)
        self.assertIsNone(
            equivalence.alternate_candidate(ref, other(p), "pre-solve difference")
        )
        for candidate, valid in [
            (p, True),
            ([1.0, 0.0, 0.0], False),
            ([2.0, 1.0, 1.0], False),
        ]:
            check, _ = observe({**job, "verify_alternative": candidate})
            self.assertEqual(check["alternative_verified"], valid)

    def test_a_different_optimum_is_never_an_equal_program(self):
        from run import summary_row

        row = summary_row(
            "cases",
            [
                {"status": "different", "user": "alternate", "claims": {"wrong": []}},
                {"status": "equal", "user": "equal", "claims": {"wrong": []}},
                {"status": "different", "user": "different", "claims": {"wrong": [1]}},
                {"status": "unsupported", "user": "unsupported", "claims": None},
            ],
        )
        self.assertEqual(row, ["cases", 4, 1, 2, 1, 1, 1, "1/3", "—"])

    def test_a_known_answer_decides_what_a_confirmation_alone_does_not(self):
        from run import contradicts

        only_here = {"claims": {"wrong": [1]}}
        for entry in ({}, {"analytic": None}, {"known": {"rust": {"base": 3}}}):
            self.assertFalse(contradicts({**only_here, **entry}))
        for entry in (
            {"analytic": {"rust": "wrong"}},
            {"known": {"rust": {"elsewhere": 1}}},
        ):
            self.assertTrue(contradicts({**only_here, **entry}))
