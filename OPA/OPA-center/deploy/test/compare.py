"""比较同一环境下两份三窗口基准。运行 python -B compare.py BASELINE.json CANDIDATE.json。"""
from decimal import Decimal
import json
import math
from pathlib import Path
import re
from statistics import median
import sys

CASES = ("exact", "keyword", "semantic", "relay", "dialogue")
METRICS = ("work", "heartbeat")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def metric(m, planned, seconds, name, tail, limit):
    counts = [m[k] for k in ("planned", "sent", "success", "drained")]
    target, sent, success, drained = counts
    require(all(type(v) is int for v in counts) and planned == target >= sent >= success >= drained >= 0,
            f"{name} 计数不符")
    rate = m["goodput_s"]
    require(type(rate) in (float, int) and rate == round((success - drained) / seconds, 3),
            f"{name} 窗口吞吐量不符")
    require(success == planned and rate > 0, f"{name} 未按计划完成")
    require(m["errors"] == m["drops"] == {} and m["invalid"] == m["failures"] == []
            and drained * 20 <= planned and 0 <= m["lag_ms"]["p99"] < 100
            and 0 <= m["scheduled_ms"][tail] < limit, f"{name} 与通过状态矛盾")
    p = [m["latency_ms"][k] for k in ("p50", "p95", "p99")]
    require(all(type(v) in (int, float) and math.isfinite(v) for v in p) and 0 <= p[0] <= p[1] <= p[2],
            f"{name} 分位数不符")
    return Decimal(str(rate)), Decimal(str(p[1]))


def validate(report, baseline):
    require(type(report["schema"]) is int and report["schema"] == 1 and report["profile"] == "baseline",
            "仅支持版本 1 的 baseline 报告")
    for key in ("harness_sha256", "binary_sha256", "site_sha256"):
        require(re.fullmatch("[0-9a-fA-F]{64}", report[key]), f"{key} 格式错误")
    cfg, env, stages = report["config"], report["environment"], report["stages"]
    require(isinstance(cfg, dict) and isinstance(env, dict) and env, "配置或环境信息缺失")
    cases = cfg["cases"]
    require(type(cfg["windows"]) is int and cfg["windows"] == 3 and isinstance(cases, list)
            and [c["case"] for c in cases] == list(CASES), "基准配置不完整")
    require(isinstance(stages, list), "缺少窗口列表")
    if not baseline and report["status"] == "fail":
        return None  # The runner stops at the first failed warm-up or window.
    require(report["status"] == "pass", "基线未通过或候选无效")
    warmups = report["warmups"]
    require(len(stages) == 15 and len(warmups) == 5, "须包含五个场景各一次预热和三个窗口")
    result = {}
    for i, c in enumerate(cases):
        case, seconds, users, work = (c[k] for k in ("case", "seconds", "users", "planned"))
        require(all(type(n) is int and n > 0 for n in (seconds, users, work)), f"{case} 配置错误")
        for w in range(4):
            stage = stages[3 * i + w - 1] if w else warmups[i]
            duration = seconds if w else cfg["warmup"]
            name = f"{case} 窗口 {w}"
            require(stage["case"] == case and type(stage["window"]) is int and stage["window"] == w,
                    f"{name} 缺失或顺序错误")
            require(stage["status"] == "pass" and stage["seconds"] == duration
                    and stage["wss"] == stage["leases"] == users, f"{name} 状态无效")
            for key, planned in zip(METRICS, (work * duration // seconds, users * duration // 30)):
                tail, limit = ("p95", c["p95_ms"]) if key == "work" else ("p99", 1000)
                pair = metric(stage[key], planned, duration, f"{name} {key}", tail, limit)
                if w:
                    result.setdefault((case, key), []).append(pair)
    return result


def compare(base, candidate):
    a, b = validate(base, True), validate(candidate, False)
    for key in ("config", "environment", "harness_sha256", "site_sha256"):
        values = [json.dumps(r[key], sort_keys=True, allow_nan=False) for r in (base, candidate)]
        require(values[0] == values[1], f"{key} 不一致")
    if b is None:
        print("候选未通过，已提前停止")
        return 1
    failed = False
    print("三窗中位数    场景 / 指标    完成量(次/秒)    P95(毫秒)")
    for key, pairs in a.items():
        old_rate, old = map(median, zip(*pairs))
        rate, p95 = map(median, zip(*b[key]))
        regressed = rate * 100 < old_rate * 98 or (p95 * 100 > old * 120 and p95 > old + 5)
        pct = f"{(p95 / old - 1) * 100:+.1f}%" if old else "基线为零"
        latency = f"{old:.3f} → {p95:.3f} ({p95 - old:+.3f} ms, {pct})"
        failed |= regressed
        print(*key, f"{old_rate:.3f} → {rate:.3f} ({(rate / old_rate - 1) * 100:+.1f}%)",
              latency, "回归" if regressed else "")
    print("未通过" if failed else "通过")
    return int(failed)


def main(paths):
    try:
        require(len(paths) == 2, "用法 python -B compare.py BASELINE.json CANDIDATE.json")
        return compare(*(json.loads(Path(path).read_text(encoding="utf-8")) for path in paths))
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        print("不可比", exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
