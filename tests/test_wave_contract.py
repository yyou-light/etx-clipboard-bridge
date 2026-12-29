"""Offline client/Worker contract tests using synthetic signal names."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"etx"))
from wave_queries import (WaveQueryError, requires_wave_batch, validate_wait_seconds,
                          validate_wave_queries)


def query(action, **args):
    return {"action": action, "args": args}


class QueryContractTests(unittest.TestCase):
    def test_legacy_boundary(self):
        q = query("scope.roots")
        self.assertFalse(requires_wave_batch(validate_wave_queries([q] * 4)))
        self.assertTrue(requires_wave_batch(validate_wave_queries([q] * 16)))
        with self.assertRaises(WaveQueryError):
            validate_wave_queries([q] * 17)

    def test_no_arbitrary_commands(self):
        for q in (query("session.close"), query("scope.roots", source="rtl"),
                  query("value.at", signal="top.a", time="1ns", path="ignored")):
            with self.subTest(q=q), self.assertRaises(WaveQueryError):
                validate_wave_queries([q])

    def test_no_duplicate_physical_times(self):
        with self.assertRaises(WaveQueryError):
            validate_wave_queries([query("value.at", signal="top.a", times=["1ns", "1000ps"])])

    def test_signal_budget(self):
        signals = ["top.a" + str(n) for n in range(32)]
        q = query("value.at", signals=signals, times=["1ns", "2ns"])
        self.assertEqual(len(validate_wave_queries([q, q])), 2)
        with self.assertRaises(WaveQueryError):
            validate_wave_queries([q, q, query("value.at", signal="top.b", time="3ns")])

    def test_change_window(self):
        def window(end):
            return query("signal.changes", signal="top.a", time_range={"begin": "0ns", "end": end})
        self.assertEqual(len(validate_wave_queries([window("1us")])), 1)
        for end in ("1000001ps", "1", "-1ns"):
            with self.subTest(end=end), self.assertRaises(WaveQueryError):
                validate_wave_queries([window(end)])

    def test_no_boolean_or_unbounded_wait(self):
        for wait in (True, 61, -1):
            with self.subTest(wait=wait), self.assertRaises(WaveQueryError):
                validate_wait_seconds(wait)
        for wait in (0, 60):
            validate_wait_seconds(wait)
