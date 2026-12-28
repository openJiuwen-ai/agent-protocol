"""Offline capacity report checks. No report files or running services required."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import re
import unittest
from xml.etree import ElementTree

from capacity_report import draw_chart, matrix, unpack, validate, validate_relay
from capacity_suite import bundle

LEVELS = [1, 4, 8, 16, 32, 64, 128, 256]


def metric(n, seconds):
    p = dict(p50=1, p95=2, p99=3)
    return dict(planned=n, sent=n, success=n, drained=0, goodput_s=round(n / seconds, 3),
                latency_ms=p.copy(), scheduled_ms=p.copy(), lag_ms=p.copy(),
                errors={}, drops={}, failures=[], invalid=[])


def fixture(name="exact"):
    durations = dict(warmup=10, closed=15, probe=10, confirm=30)
    users, levels = (4000, [1, 2, 4, 8]) if name == "dialogue" else (512, LEVELS)
    trials = []
    for phase, targets in [("warmup", [8]), ("closed", levels), ("probe", [70]), ("confirm", [70, 70])]:
        t = durations[phase]
        for n in targets:
            rate = 100 if phase in ("closed", "warmup") else n
            trials.append(dict(phase=phase, seconds=t, level=n, peak_by_process=[n],
                               status="pass", reasons=[], driver_max_cpu=.2, wss=users, leases=users,
                               work=metric(t * rate, t), heartbeat=metric(users * t // 30, t)))
    case = dict(case=name, users=users, trials=trials, p95_ms=100,
                bounds=dict(confirmed=70, failed=None, limited=None))
    return dict(schema=1, profile="capacity", status="complete", durations=durations,
                ceilings={name: 70}, cases=[case])


class ReportTests(unittest.TestCase):
    def test_require_complete_collection_or_explicit_single_case(self):
        data = fixture() | dict(binary_sha256="b", environment={"cpus": 16}, processes=8,
                                site_sha256="s", ended="2026-12-25")
        runs = [dict(scenario="exact", data=data)]
        with self.assertRaises(ValueError):
            unpack(bundle(runs))
        self.assertEqual(unpack(bundle(runs, "exact"))["cases"], data["cases"])
        with self.assertRaises(ValueError):
            unpack(bundle(runs + runs, "exact"))

    def test_default_relay_stops_are_not_successful_levels(self):
        data = fixture()
        rows = data["cases"][0]["trials"][1:]
        for r in rows:
            r["truncated"] = False
        relay = dict(profile="relay_limits", status="complete", users=512, trials=rows, confirmed=70)
        validate_relay(relay)
        rows[0].update(truncated=True, elapsed_s=1, status="fail")
        with self.assertRaises(ValueError):
            validate_relay(relay)
        rows[0]["work"].update(before_stop=100, before_stop_qps=100, errors={"HTTP_500": 1})
        validate_relay(relay)
        rows[-1]["status"] = "fail"
        with self.assertRaises(ValueError):
            validate_relay(relay)

    def test_refined_rate_requires_two_new_windows(self):
        rows = fixture()["cases"][0]["trials"][1:]
        for r in rows:
            r["truncated"] = False
        upper = deepcopy(rows[-1])
        upper.update(level=76, truncated=True, elapsed_s=1, status="fail")
        upper["work"].update(before_stop=75, before_stop_qps=75, errors={"HTTP_507": 1})
        rows.insert(-2, upper)
        relay = dict(profile="relay_limits", status="complete", users=512, trials=rows, confirmed=73,
                     refinement=dict(low=70, high=76, offset=len(rows), upper=76))
        mid = deepcopy(rows[-1])
        mid.update(level=73, work=metric(73*30, 30))
        rows.append(mid)
        with self.assertRaises(ValueError):
            validate_relay(relay)
        rows.append(deepcopy(mid))
        validate_relay(relay)
        relay["confirmed"] = 76
        with self.assertRaises(ValueError):
            validate_relay(relay)

    def test_matrix_has_every_closed_level_and_no_other_windows(self):
        for name, levels in [("exact", LEVELS), ("dialogue", [1, 2, 4, 8])]:
            data = fixture(name)
            validate(data)
            with redirect_stdout(StringIO()) as output:
                matrix(data["cases"])
            rows = re.findall(r"^\|\s*(\d+)\s*\|", output.getvalue(), re.M)
            self.assertEqual(list(map(int, rows)), levels)

    def test_invalid_windows(self):
        for change in (lambda rows: rows.pop(4), lambda rows: rows.pop(),
                       lambda rows: rows[2].update(peak_by_process=[3]),
                       lambda rows: rows[4]["work"].update(goodput_s=101),
                       lambda rows: rows[5]["heartbeat"].update(success=0),
                       lambda rows: rows[-1].update(level=69)):
            with self.subTest(change=change):
                data = fixture()
                change(data["cases"][0]["trials"])
                with self.assertRaises(ValueError):
                    validate(data)

    def test_chart_includes_both_measures_and_marks_failed_level(self):
        case = fixture()["cases"][0]
        case["trials"][4]["status"] = "fail"
        image = ElementTree.fromstring(draw_chart([case]))
        points = image.findall(".//{*}circle")
        self.assertEqual(len(points), 2 * len(LEVELS))
        self.assertEqual(sum(p.attrib["fill"] == "white" for p in points), 2)

    def test_driver_limit_is_not_a_service_failure(self):
        data = fixture()
        row = data["cases"][0]["trials"][4]
        row.update(driver_max_cpu=.99, status="limited", reasons=["driver_cpu"])
        validate(data)
        for wrong in ("pass", "fail"):
            row["status"] = wrong
            with self.assertRaises(ValueError):
                validate(data)


if __name__ == "__main__":
    unittest.main()
