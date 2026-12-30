"""The scheduler records availability without transferring a solution."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from grid_clock import record


class GridClockTests(unittest.TestCase):
    def test_wakeup_poll_and_resubmit(self):
        grid = SimpleNamespace(
            status=Mock(side_effect=[0, 1, 2, 1]),
            ready=Mock(side_effect=[5, 0, 0]),
            resubmit=Mock(return_value=0),
            jobs={1: SimpleNamespace(done=False), 2: SimpleNamespace(done=True)},
        )
        events = []
        record(grid, events)
        self.assertEqual(grid.status(99), 0)
        self.assertEqual(grid.status(1), 1)
        self.assertEqual(grid.ready([1], 0), 5)
        self.assertEqual(grid.ready([1, 2], 1), 0)
        self.assertEqual(grid.ready([2], 1), 0)
        self.assertEqual(grid.status(2), 2)
        self.assertEqual(grid.resubmit(2), 0)
        self.assertEqual(grid.status(2), 1)
        self.assertEqual(
            events,
            [
                ["grid.poll.1", 0],
                ["grid.wait", 0],
                ["grid.wait", 2],
                ["grid.poll.2", 0],
            ],
        )

    def test_failed_and_successful_jobs_emit_the_same_event(self):
        for state in (2, 3):
            grid = SimpleNamespace(
                status=Mock(return_value=state), ready=None, resubmit=None
            )
            events = []
            record(grid, events)
            self.assertEqual(grid.status(7), state)
            self.assertEqual(events, [["grid.poll.7", 1]])
