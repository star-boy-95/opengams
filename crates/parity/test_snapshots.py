"""Sharing equal parts must never hide a difference."""

import json
import unittest

from snapshots import identical, loads


def observation(before, state):
    kinds = [
        {"params": {"p": {"records": r}}, "labels": ["a"]} for r in (before, state)
    ]
    return [{"before": kinds[0], "state": kinds[1], "solves": [{"x": 1.5}]}, 2.0]


class Sharing(unittest.TestCase):
    def test_every_layout_decodes_as_json_does(self):
        rows = [[["a", 'é\\"'], -0.0], [["b"], 1e-07], [[], "EPS"], [["c"], None]]
        for data in (
            observation(rows, rows[:-1]),
            [{}, 0],
            [{"error": {"line": 3}}, 1],
        ):
            for text in (
                json.dumps(data),
                json.dumps(data, separators=(",", ":"), ensure_ascii=False),
                json.dumps(data, indent=1),
            ):
                for like in (None, data):
                    out = loads(text, like)
                    self.assertTrue(identical(out, data))
                    self.assertEqual(json.dumps(out), json.dumps(data))

    def test_equal_parts_are_shared_and_close_values_are_not(self):
        rows = [[["a"], 0.0], [["b"], 1.0]]
        first = loads(json.dumps(observation(rows, rows)))
        records = lambda o, k: o[0][k]["params"]["p"]["records"]
        self.assertIs(records(first, "before"), records(first, "state"))
        for changed in (
            [[["a"], -0.0], [["b"], 1.0]],
            [[["a"], 0.0], [["b"], 1]],
            [[["a"], 0.0], [["b"], 1.0000000000000002]],
            [[["b"], 1.0], [["a"], 0.0]],
        ):
            other = loads(json.dumps(observation(rows, changed)), first)
            self.assertIs(records(other, "before"), records(first, "before"))
            self.assertIsNot(records(other, "state"), records(first, "state"))
            self.assertEqual(repr(records(other, "state")), repr(changed))

    def test_a_shared_prefix_is_not_a_shared_number(self):
        for a, b in ((1, 12), (12, 1), (1, 1.5)):
            data = observation(a, b)
            self.assertEqual(loads(json.dumps(data)), data)

    def test_damaged_text(self):
        for text in ("[{}, 1] x", "[{", '[{"a": }, 1]'):
            with self.assertRaises((ValueError, IndexError)):
                loads(text)


if __name__ == "__main__":
    unittest.main()
