"""Rate selection and validity rules shared by the runner and offline tests."""
import math


def classify(metrics, online, cpu):
    reasons = []
    limited = False
    if cpu >= .95:
        reasons.append("driver_cpu")
        limited = True
    if not online:
        reasons.append("offline")
    for key, m in zip(("work", "heartbeat"), metrics):
        if "accounting" in m["invalid"]:
            return "invalid", [key + ".accounting"]
        if m["invalid"] or m["drops"] or m["lag_ms"].get("p99", 0) >= 25:
            limited = True
            reasons.append(key + ".injector_or_slots")
        reasons.extend(key + "." + why for why in m["failures"])
    return ("limited" if limited else "fail" if reasons else "pass"), reasons


def find_rate(peak, ceiling):
    """Probe around observed saturation. A generator limit never counts as a service failure."""
    low, high = 0, None
    failed, limited = [], []
    candidate = min(ceiling, max(1, int(peak * .7)))
    confirmed = None
    fallback = False
    for _ in range(24):
        status = yield "probe", candidate
        if status == "pass":
            low = candidate
            if high is None and low < ceiling:
                candidate = min(ceiling, math.ceil(low * 1.4))
                continue
        else:
            (limited if status == "limited" else failed).append(candidate)
            high = candidate
        if high is not None and (not low or not fallback) and high - low > max(1, .05 * low):
            candidate = (low + high) // 2
            continue
        if not low:
            break
        for _ in range(2):
            status = yield "confirm", low
            if status != "pass":
                (limited if status == "limited" else failed).append(low)
                high = low
                # A failed confirmation invalidates the provisional lower bound.
                candidate, low = int(low * .9), 0
                fallback = True
                break
        else:
            confirmed = low
            break
        if candidate < 1:
            break
    return dict(confirmed=confirmed, failed=min(failed, default=None), limited=min(limited, default=None))
