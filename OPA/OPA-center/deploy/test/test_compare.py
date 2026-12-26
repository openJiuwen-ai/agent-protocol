"""Offline tests for compare.py. Run with python -B test_compare.py."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from compare import main


def report():
    cases = [{"case": name, "users": 512, "seconds": 30, "planned": 9000, "p95_ms": 100}
             for name in ("exact", "keyword", "semantic", "relay", "dialogue")]

    def metric(n):
        return dict(planned=n, sent=n, success=n, drained=0, goodput_s=round(n / 30, 3),
                    errors={}, drops={}, failures=[], invalid=[], lag_ms={"p99": 1},
                    scheduled_ms={"p95": 91, "p99": 102}, latency_ms={"p50": 5, "p95": 30, "p99": 100})

    def stage(c, w):
        return dict(case=c["case"], window=w, seconds=30, status="pass", wss=512, leases=512,
                    work=metric(9000), heartbeat=metric(512))

    return dict(schema=1, profile="baseline", status="pass", harness_sha256="b" * 64,
                binary_sha256="a" * 64, site_sha256="d" * 64, environment={"cpus": 16},
                config={"cases": cases, "windows": 3, "warmup": 30},
                warmups=[stage(c, 0) for c in cases], stages=[stage(c, w) for c in cases for w in range(1, 4)])


class CompareTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = [Path(tmp.name, name) for name in ("base.json", "new.json")]
        self.base = report()
        self.new = deepcopy(self.base)
        self.new["binary_sha256"] = "c" * 64

    def check(self, code, candidate=None):
        for path, data in zip(self.paths, (self.base, self.new if candidate is None else candidate)):
            path.write_text(json.dumps(data), encoding="utf-8")
        stream = StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            actual = main(self.paths)
        self.assertEqual(actual, code, stream.getvalue())
        return stream.getvalue()

    def test_compare_three_windows_and_allow_binary_change(self):
        self.new["stages"][0]["work"]["latency_ms"]["p95"] = 90
        out = self.check(0)
        self.assertEqual(out.count("heartbeat"), 5)
        self.assertEqual(out.count("work"), 5)
        self.assertIn("30.000 → 30.000", out)

    def test_latency_requires_both_strict_thresholds(self):
        for old, new, result in [(25.15, 30.18, 0), (10, 15, 0), (10, 16, 1), (50, 59, 0), (30, 37, 1)]:
            with self.subTest(old=old, new=new):
                for i in (-1, -2, -3):
                    self.base["stages"][i]["heartbeat"]["latency_ms"]["p95"] = old
                    self.new["stages"][i]["heartbeat"]["latency_ms"]["p95"] = new
                self.check(result)

    def test_window_throughput_excludes_drained_successes(self):
        for drained, code in ((180, 0), (181, 1), (451, 2)):
            for stage in self.new["stages"][6:8]:
                stage["work"].update(drained=drained, goodput_s=round((9000 - drained) / 30, 3))
            self.check(code)

    def test_stop_after_failed_warmup_or_window(self):
        self.new["status"] = "fail"
        self.new["stages"] = self.new["stages"][:1]
        self.new["stages"][0]["status"] = "fail"
        self.check(1)
        self.new.update(stages=[], warmups=[{"status": "fail"}])
        self.check(1)
        self.new["status"] = "invalid"
        self.check(2)
        self.base["status"] = "fail"
        self.check(2, report())

    def test_invalid_or_incompatible_reports(self):
        for change in ({"schema": True}, {"profile": "quick"}, {"status": "invalid"}, {"environment": {}},
                       {"environment": {"cpus": 8}}, {"harness_sha256": "c" * 64}, {"binary_sha256": "bad"},
                       {"site_sha256": "e" * 64}, {"warmups": []},
                       {"stages": self.new["stages"][:-1]}, {"stages": self.new["stages"][::-1]}):
            with self.subTest(key=next(iter(change))):
                self.check(2, self.new | change)
        self.new["config"]["cases"][0]["users"] += 1
        self.check(2)

    def test_refuse_tampered_measurements(self):
        for key in ("work", "heartbeat"):
            for patch in ({"planned": 1}, {"sent": 0}, {"success": 0}, {"drained": -1},
                          {"goodput_s": 0}, {"latency_ms": {}}, {"errors": {"TimeoutError": 1}},
                          {"lag_ms": {"p99": 100}}, {"scheduled_ms": {"p95": 100, "p99": 1000}},
                          {"latency_ms": {"p50": 1, "p95": float("inf"), "p99": float("inf")}},
                          {"latency_ms": {"p50": 10, "p95": 8, "p99": 11}}):
                with self.subTest(metric=key, field=next(iter(patch))):
                    candidate = deepcopy(self.new)
                    candidate["stages"][8][key].update(patch)
                    self.check(2, candidate)
        for patch in ({"window": 2}, {"case": "relay"}, {"status": "fail"}, {"status": "invalid"},
                      {"wss": 510}, {"leases": 0}, {"seconds": 20}):
            candidate = deepcopy(self.new)
            candidate["stages"][0].update(patch)
            self.check(2, candidate)


if __name__ == "__main__":
    unittest.main()
