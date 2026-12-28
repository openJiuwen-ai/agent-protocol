"""Exercise accounting boundaries without starting either service."""
import unittest

from metrics import summarize


def ok(due=1, start=1.002, finish=1.005):
    return dict(due=due, start=start, lag=start-due, finish=finish)


class MetricsTests(unittest.TestCase):
    def test_combine_drivers_before_percentiles_and_exclude_drain_from_rate(self):
        slow = ok(9.98, 9.99, 10.0)
        data = summarize([[ok()] * 19, [slow]], 20, 10, 100)
        self.assertEqual((data["goodput_s"], data["drained"], data["success"]), (1.9, 1, 20))
        self.assertEqual(data["latency_ms"], {"p50": 3, "p95": 3, "p99": 10})
        self.assertEqual(data["scheduled_ms"]["p99"], 20)
        self.assertFalse(data["failures"] or data["invalid"])
        self.assertIn("drain", summarize([[slow]], 1, 10, 100)["failures"])

    def test_distinguish_dropped_timeout_and_bad_delivery(self):
        rows = [ok(), dict(lag=.001, drop="busy"), dict(lag=.001, start=1, error="TimeoutError"),
                dict(lag=.001, start=1, error="AssertionError")]
        data = summarize([rows], 4, 10, 100)
        self.assertEqual((data["sent"], data["success"]), (3, 1))
        self.assertEqual(data["errors"], {"TimeoutError": 1, "AssertionError": 1})
        self.assertEqual(data["drops"], {"busy": 1})
        self.assertIn("incomplete", data["failures"])
        self.assertFalse(data["invalid"])

    def test_incomplete_or_lagged_driver_invalidates_results(self):
        self.assertIn("accounting", summarize([[ok()]], 2, 10, 100)["invalid"])
        late = summarize([[dict(lag=.1, drop="late")]], 1, 10, 100)
        self.assertIn("injector_lag", late["invalid"])
        self.assertEqual(late["latency_ms"], {})
        self.assertEqual(late["goodput_s"], 0)

    def test_due_time_gate_and_milestones(self):
        sample = dict(ok(0, .02, .10), discovery=.03, accepted=.05, receipt=.08)
        data = summarize([[sample]], 1, 10, 100)
        self.assertEqual(data["latency_ms"]["p95"], 80)
        self.assertEqual(data["milestones_ms"]["receipt"]["p95"], 60)
        self.assertIn("scheduled_p95", data["failures"])
        self.assertIn("scheduled_p99", summarize([[sample]], 1, 10, 100, "p99")["failures"])


if __name__ == "__main__":
    unittest.main()
