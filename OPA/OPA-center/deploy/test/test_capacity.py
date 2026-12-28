"""Test the capacity search without starting network services."""
import unittest
from capacity_plan import find_rate, classify


class SearchTests(unittest.TestCase):
    def search(self, outcome, peak=100, ceiling=200):
        calls = []

        def trial(phase, rate):
            calls.append((phase, rate))
            return outcome(phase, rate)

        search = find_rate(peak, ceiling)
        status = None
        try:
            while True:
                status = trial(*search.send(status))
        except StopIteration as done:
            return done.value, calls

    def test_confirms_twice_and_brackets_service_failure(self):
        result, calls = self.search(lambda phase, rate: "pass" if rate <= 100 else "fail")
        low = result["confirmed"]
        self.assertTrue(95 <= low <= 100 < result["failed"] <= 106)
        self.assertEqual(calls[-2:], [("confirm", low)] * 2)

    def test_highest_level_can_only_be_a_lower_bound(self):
        result, _ = self.search(lambda phase, rate: "pass")
        self.assertEqual(result["confirmed"], 200)
        self.assertIsNone(result["failed"])

    def test_a_short_pass_is_not_a_confirmed_rate(self):
        result, _ = self.search(lambda phase, rate: "pass" if phase == "probe" or rate <= 90 else "fail")
        self.assertLessEqual(result["confirmed"], 90)
        self.assertGreater(result["confirmed"], 0)

    def test_no_pass_and_injector_limits(self):
        result, _ = self.search(lambda phase, rate: "limited" if rate > 80 else "pass")
        self.assertIsNone(result["failed"])
        self.assertTrue(result["limited"] > 80 >= result["confirmed"] > 0)
        result, _ = self.search(lambda phase, rate: "fail")
        self.assertIsNone(result["confirmed"])

    def test_separate_limit_and_service_failures(self):
        good = dict(invalid=[], failures=[], drops={}, lag_ms={"p99": 1})
        self.assertEqual(classify([good], True, .2)[0], "pass")
        self.assertEqual(classify([good], False, .2)[0], "fail")
        self.assertEqual(classify([good], True, .99)[0], "limited")
        for patch in (dict(drops={"busy": 1}), dict(invalid=["injector_lag"]), dict(lag_ms={"p99": 40})):
            self.assertEqual(classify([good | patch], True, .1)[0], "limited")
        self.assertEqual(classify([good | dict(failures=["drain"])], True, .3)[0], "fail")
        self.assertEqual(classify([good | dict(invalid=["accounting"])], True, .3)[0], "invalid")


if __name__ == "__main__":
    unittest.main()
