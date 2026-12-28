"""Window accounting for fixed arrivals. Times are monotonic seconds until export."""
from collections import Counter
import math


def percentiles(values):
    seq = sorted(values)
    return {f"p{p}": round(1000 * seq[math.ceil(p * len(seq) / 100) - 1], 3)
            for p in (50, 95, 99)} if seq else {}


def summarize(parts, planned, seconds, limit, tail="p95"):
    samples = [sample for part in parts for sample in part]
    errors = Counter(s["error"] for s in samples if "error" in s)
    drops = Counter(s["drop"] for s in samples if "drop" in s)
    passed = [s for s in samples if "finish" in s]
    sent = sum("start" in s for s in samples)
    drained = sum(s["finish"] >= seconds for s in passed)
    latency = percentiles(s["finish"] - s["start"] for s in passed)
    elapsed = percentiles(s["finish"] - s["due"] for s in passed)
    lag = percentiles(s["lag"] for s in samples)
    milestones = {key: percentiles(s[key] - s["start"] for s in passed)
                  for key in ("discovery", "accepted", "receipt") if passed and key in passed[0]}
    invalid, failures = [], []
    if len(samples) != planned or sent != len(passed) + errors.total() or sent + drops.total() != planned:
        invalid.append("accounting")
    if drops["late"] or lag.get("p99", 0) >= 100:
        invalid.append("injector_lag")
    if errors or drops or len(passed) != planned:
        failures.append("incomplete")
    if drained > planned * .05:
        failures.append("drain")
    if elapsed.get(tail, 0) >= limit:
        failures.append("scheduled_" + tail)
    return dict(planned=planned, sent=sent, success=len(passed), errors=dict(errors), drops=dict(drops),
                drained=drained, goodput_s=round((len(passed)-drained)/seconds, 3),
                latency_ms=latency, scheduled_ms=elapsed, lag_ms=lag, milestones_ms=milestones,
                invalid=invalid, failures=failures)
