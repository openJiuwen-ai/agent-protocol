"""Generate the capacity tables from recorded windows. Only the standard library is needed."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path

from capacity_plan import classify, find_rate

NAMES = dict(exact="精确查询", keyword="关键词查询", semantic="语义查询", relay="Relay 2 GiB", dialogue="完整对话")
STATUS = dict(limited="发压受限", fail="未达标", **{"pass": "通过"})
PHASE = dict(warmup="预热", closed="并发", probe="探测", confirm="复测")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def verify_metric(m, expected, seconds, limit, tail):
    sent, done, drained = [m[key] for key in ("sent", "success", "drained")]
    require(0 <= drained <= done <= sent <= expected == m["planned"], "样本数异常")
    require(sum(m["errors"].values()) == sent-done and sum(m["drops"].values()) == expected-sent,
            "失败或漏发计数异常")
    require(m["goodput_s"] == round((done-drained) / seconds, 3), "窗内完成速率异常")
    for field in ("latency_ms", "scheduled_ms", "lag_ms"):
        if not done and field != "lag_ms":
            continue
        p = m[field]
        require(0 <= p["p50"] <= p["p95"] <= p["p99"] < math.inf, "时延分位数异常")
    passed = done == expected and drained <= expected * .05 and m["scheduled_ms"].get(tail, math.inf) < limit
    require(passed == (not m["failures"]), "样本与门槛不符")


def validate(data):
    require(data["schema"] == 1 and data["profile"] == "capacity" and data["status"] in
            ("complete", "unconfirmed"), "需要完整的容量报告")
    names = [c["case"] for c in data["cases"]]
    require(names == list(NAMES) or (len(names) == 1 and names[0] in NAMES), "缺少场景或场景重复")
    for c in data["cases"]:
        mixed = c["case"] == "dialogue"
        levels = [1, 2, 4, 8] if mixed else [1, 4, 8, 16, 32, 64, 128, 256]
        trials = c["trials"]
        closed = trials[1:1+len(levels)]
        require((trials[0]["phase"], trials[0]["level"]) == ("warmup", 8)
                and [(r["phase"], r["level"]) for r in closed] == [("closed", n) for n in levels],
                "缺少预热或并发档位")
        for r in trials:
            t, level = r["seconds"], r["level"]
            require(data["durations"][r["phase"]] == t > 0 and level > 0, "时长或档位异常")
            fixed = r["phase"] in ("closed", "warmup")
            if fixed:
                require(sum(r["peak_by_process"]) == level and not r["work"]["drops"], "并发未达到目标")
            verify_metric(r["work"], r["work"]["sent"] if fixed else t*level, t, c["p95_ms"], "p95")
            verify_metric(r["heartbeat"], c["users"]*t//30, t, 1000, "p99")
            online = r["wss"] == r["leases"] == c["users"]
            cpu = r["driver_max_cpu"]
            # The runner compares raw CPU before rounding the value to four decimals.
            if cpu == .95 and "driver_cpu" not in r["reasons"]:
                cpu = .94999
            status, reasons = classify([r["work"], r["heartbeat"]], online, cpu)
            require(status == r["status"] and reasons == r["reasons"], "测量结果与判定不符")
        search = find_rate(max(r["work"]["goodput_s"] for r in closed), data["ceilings"][c["case"]])
        status = None
        for r in trials[len(levels)+1:]:
            require(search.send(status) == (r["phase"], r["level"]), "探测顺序或目标速率不符")
            status = r["status"]
        try:
            search.send(status)
        except StopIteration as done:
            require(done.value == c["bounds"], "复测速率与结果不符")
        else:
            raise ValueError("缺少探测或确认窗口")
    require(all(c["bounds"]["confirmed"] for c in data["cases"]) == (data["status"] == "complete"),
            "未完成全部复测")


def table(head, rows):
    print()
    print("| " + " | ".join(head) + " |")
    print("|---|" + "---:|" * (len(head) - 1))
    for row in rows:
        print("| " + " | ".join(map(str, row)) + " |")
    print()


def closed(c):
    return [r for r in c["trials"] if r["phase"] == "closed"]


def matrix(cases):
    def cell(r):
        m = r["work"]
        marker = {"pass": "", "fail": " †", "limited": " ‡"}[r["status"]]
        return f'{m["goodput_s"]:,.1f} / {m["latency_ms"].get("p95", "—")}{marker}'

    singles = [c for c in cases if c["case"] != "dialogue"]
    if singles:
        print("每格为 **每秒完成量 / P95 毫秒**。查询按次计，Relay 按条计。"
              "† 表示未达门槛，‡ 表示发压进程或在途槽位受限。")
        table(["并发数"] + [NAMES[c["case"]] for c in singles],
              [[group[0]["level"], *map(cell, group)] for group in zip(*(closed(c) for c in singles))])
    for c in cases:
        if c["case"] == "dialogue":
            print("**完整对话**　4,000 人在线，从最多 500 对用户中轮转。每完成一轮立即补一轮。")
            table(["并发对话", "轮/秒", "P95（ms）", "P99（ms）", "结果"],
                  [[r["level"], r["work"]["goodput_s"], r["work"]["latency_ms"].get("p95", "—"),
                    r["work"]["latency_ms"].get("p99", "—"), STATUS[r["status"]]] for r in closed(c)])


def detail(r):
    m, hb = r["work"], r["heartbeat"]
    lat = m["latency_ms"]
    return [PHASE[r["phase"]], r["level"], f'{m["success"]:,}/{m["planned"]:,}',
            sum(m["drops"].values()), m["drained"], f'{m["goodput_s"]:,.2f}',
            *(lat.get(k, "—") for k in ("p50", "p95", "p99")), m["scheduled_ms"].get("p95", "—"),
            f'{hb["success"]}/{hb["planned"]}', hb["scheduled_ms"].get("p99", "—"),
            f'{100*r["driver_max_cpu"]:.1f}%', STATUS[r["status"]]]


def draw_chart(cases):
    height = 118 + 142 * len(cases)
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="1080" height="{height}" viewBox="0 0 1080 {height}" role="img">',
           '<title>固定并发下的吞吐量与 P95 时延</title>',
           '<desc>各行纵轴从零起按场景单独缩放，横轴使用等距并发档位。橙色空心点为未通过或发压受限。</desc>',
           '<rect width="100%" height="100%" rx="14" fill="#ffffff"/>',
           '<g font-family="Segoe UI,Microsoft YaHei,PingFang SC,Noto Sans CJK SC,sans-serif" fill="#17344a">']

    def label(x, y, value, size=14, anchor="start", color="#455e70", weight=400):
        out.append(f'<text x="{x}" y="{y}" text-anchor="{anchor}" font-size="{size}" '
                   f'font-weight="{weight}" fill="{color}">{value}</text>')

    label(26, 34, "满载吞吐量与时延", 23, color="#17344a", weight=700)
    label(1052, 33, "横轴为等距排列的并发档位   ·   每档 15 秒   ·   各图纵轴单独缩放", 15, "end")
    label(26, 76, "测试场景", 16, weight=600)
    label(351, 76, "每秒完成量", 17, "middle", "#007666", 700)
    label(840, 76, "P95 时延（毫秒）", 17, "middle", "#2957a5", 700)
    for i, c in enumerate(cases):
        top = 94 + i * 142
        bottom = top + 92
        rows = closed(c)
        name = c["case"]
        out.append(f'<path d="M24 {top-6}H1056" stroke="#d4e0ea"/>')
        label(26, top+46, NAMES[name], 17, color="#17344a", weight=600)
        label(26, top+71, {"dialogue": "轮/秒", "relay": "条/秒"}.get(name, "QPS"))
        for x0, color, series in [
            (211, "#007666", [r["work"]["goodput_s"] for r in rows]),
            (700, "#2957a5", [r["work"]["latency_ms"]["p95"] for r in rows]),
        ]:
            maximum = max(series)
            for fraction in (0, .5, 1):
                y = bottom - int(74*fraction)
                out.append(f'<path d="M{x0} {y}h334" stroke="#e0e9ed"/>')
            label(x0-10, bottom+4, 0, 13, "end")
            label(x0-10, bottom-69, f"{maximum:,.1f}", 13, "end")
            points = [(x0 + round(334*j/(len(rows)-1)), bottom-round(v*74/max(maximum, .001)))
                      for j, v in enumerate(series)]
            line = " ".join(f"{x},{y}" for x, y in points)
            out.append(f'<polyline points="{line}" fill="none" stroke="{color}" stroke-width="2.5"/>')
            for (x, y), v, r in zip(points, series, rows):
                ok = r["status"] == "pass"
                stroke, fill = (color, color) if ok else ("#b55012", "white")
                out.append(f'<circle cx="{x}" cy="{y}" r="4.3" stroke="{stroke}" stroke-width="2" fill="{fill}">'
                           f'<title>并发 {r["level"]} · {v:g} · {STATUS[r["status"]]}</title></circle>')
                label(x, bottom+24, r["level"], 14, "middle")
    label(26, height-14, "实心点为通过，空心点为未达标或发压受限。具体数值和原因见下表。", 14)
    out.append("</g></svg>")
    return "\n".join(out) + "\n"


def validate_relay(data):
    require(data["profile"] == "relay_limits" and data["status"] in ("complete", "unconfirmed"),
            "默认 Relay 运行未完成")
    trials = data["trials"]
    require([r["level"] for r in closed(data)] == [1, 4, 8, 16, 32, 64, 128, 256], "缺少 Relay 并发档")
    for r in trials:
        fixed = r["phase"] == "closed"
        m = r["work"]
        if fixed:
            require(sum(r["peak_by_process"]) == r["level"], "Relay 实际并发不符")
        if r["truncated"]:
            require(r["status"] == "fail" and (m["errors"] or r["heartbeat"]["errors"])
                    and 0 < r["elapsed_s"] <= r["seconds"], "中断原因或时长不符")
            require(0 <= m["before_stop"] <= m["success"] and
                    math.isclose(m["before_stop"]/r["elapsed_s"], m["before_stop_qps"],
                                 rel_tol=.0001, abs_tol=.001), "中断前速率异常")
        else:
            t = r["seconds"]
            verify_metric(m, m["sent"] if fixed else t*r["level"], t, 100, "p95")
            verify_metric(r["heartbeat"], data["users"]*t//30, t, 1000, "p99")
            if r["status"] == "pass":
                require(r["wss"] == r["leases"] == data["users"] and all(
                    not r[k]["failures"] and not r[k]["invalid"] for k in ("work", "heartbeat")),
                    "默认 Relay 通过条件不符")
    if data["confirmed"]:
        def good(row, rate):
            return (row["phase"] == "confirm" and row["seconds"] == 30 and row["level"] == rate
                    and row["status"] == "pass")

        bracket = data.get("refinement")
        n = bracket["offset"] if bracket else len(trials)
        low = bracket["low"] if bracket else data["confirmed"]
        require(10 <= n <= len(trials) and all(good(r, low) for r in trials[n-2:n]),
                "缺少默认 Relay 的两次复测")
        if bracket:
            high = min((r["level"] for r in trials[:n] if r["phase"] != "closed"
                        and r["status"] != "pass" and r["level"] > low), default=low)
            require(high == bracket["high"], "初始区间异常")
            while high-low > max(1, low*.05):
                mid = (low+high)//2
                for _ in range(2):
                    require(n < len(trials) and trials[n]["level"] == mid and trials[n]["phase"] == "confirm"
                            and trials[n]["seconds"] == 30, "细测窗口缺失")
                    n += 1
                    if not good(trials[n-1], mid):
                        high = mid
                        break
                else:
                    low = mid
            require(n == len(trials) and low == data["confirmed"] and high == bracket["upper"],
                    "细测区间与逐窗结果不匹配")


def unpack(doc):
    from capacity_suite import CASES
    require(doc["profile"] == "capacity_suite" and doc["schema"] == 1, "不支持的报告格式")
    runs = doc["runs"]
    first = runs[0]["data"]
    normal, relay, sites, interrupted = {}, None, {}, False
    for part in runs:
        data, scenario = part["data"], part["scenario"]
        require(all(data[k] == first[k] for k in ("binary_sha256", "environment", "processes")),
                "待测程序或机器环境不同")
        site = "control" if scenario == "relay-2g" else "default"
        require(sites.setdefault(site, data["site_sha256"]) == data["site_sha256"], "站点模板不一致")
        if scenario == "relay":
            require(relay is None, "重复的默认 Relay 记录")
            validate_relay(data)
            relay = data
            continue
        cases = data["cases"]
        if data["status"] == "incomplete":
            # Preserve a stopped multi-case run, using only fully measured cases before the abort.
            require(scenario == "queries" and cases[-1]["case"] == "relay" and not cases[-1]["trials"],
                    "不完整的容量报告")
            interrupted = True
            cases = cases[:-1]
        for c in cases:
            name = "relay-2g" if c["case"] == "relay" else c["case"]
            require(name not in normal and (scenario == name or
                    (scenario == "queries" and name in ("exact", "keyword", "semantic"))), "重复或不匹配的场景")
            status = "complete" if c["bounds"]["confirmed"] else "unconfirmed"
            validate(data | dict(cases=[c], status=status))
            normal[name] = c
    selection = doc["selection"]
    expected = set(CASES) if selection == "all" else {selection}
    require(expected == set(normal) | ({"relay"} if relay else set()), "场景不完整")
    if len(sites) == 2:
        require(sites["default"] != sites["control"], "对照模板未变化")
    cases = [normal[k] for k in ("exact", "keyword", "semantic", "relay-2g", "dialogue") if k in normal]
    return first | dict(cases=cases, default_relay=relay, sites=sites, interrupted=interrupted,
                        ended=runs[-1]["data"]["ended"])


def default_table(data):
    print("### Relay · 默认配置\n")
    print("每档重新建立 512 个在线连接，投递 1 KiB 消息。闭环档位为并发数，探测和复测档位为计划条数/秒。"
          "首个操作错误触发停压。中断行只列出停止前成功的消息及短时速度，不能当作持续吞吐量。")
    def values(r):
        m = r["work"]
        errors = {**m["errors"], **r["heartbeat"]["errors"]}
        result = " / ".join(k.replace("HTTP_", "HTTP ") for k in errors) if errors else STATUS[r["status"]]
        lat = m.get("before_stop_ms", m["latency_ms"])
        return [PHASE[r["phase"]], r["level"], f'{r["elapsed_s"]:.3f}', m.get("before_stop", m["success"]),
                f'{m.get("before_stop_qps", m["goodput_s"]):,.2f}', lat.get("p95", "—"), lat.get("p99", "—"),
                result + ("（提前停止）" if r["truncated"] else "")]
    table(["阶段", "档位", "实测秒数", "成功数", "条/秒", "P95（ms）", "P99（ms）", "结果"],
          map(values, data["trials"]))
    if data["confirmed"]:
        rate = data["confirmed"]
        print(f'默认配置下，计划每秒 {rate:,} 条的两个 30 秒复测窗口均通过。')
        higher = [r for r in data["trials"] if r["phase"] != "closed"
                  and r["status"] != "pass" and r["level"] > rate]
        if higher:
            first = min(higher, key=lambda r: r["level"])
            print(f'更高档位中最低的未通过目标是每秒 {first["level"]:,} 条。'
                  '该区间仅适用于本次载荷和窗口时长。')
        print()


def render(data, source, chart=False):
    bundle = data
    data = unpack(bundle)
    cases = data["cases"]
    start, end = [datetime.fromisoformat(data[k]).astimezone(timezone(timedelta(hours=8)))
                  for k in ("started", "ended")]
    print(f'# OPA 并发与吞吐量实测 · {start:%Y-%m-%d}\n')
    print(f'[原始 JSON]({source.name})\n')
    print(f'北京时间 {start:%Y-%m-%d %H:%M:%S} 至 {end:%Y-%m-%d %H:%M:%S}。'
          f'同机回环，{data["processes"]} 个发压进程。各场景独立运行。\n')
    print("## 不同并发数下的满载吞吐量与时延\n")
    if data["default_relay"]:
        default_table(data["default_relay"])
    if "control" in data["sites"]:
        print("### 查询、完整对话与 Relay 对照实验\n")
        print("下图及后续表中的 Relay 仅适用于临时副本将 Nchan 共享内存增至 2 GiB 的对照实验。"
              "正式站点保持原配置。\n")
    if not cases:
        return
    if chart:
        image = source.with_suffix(".svg")
        image.write_text(draw_chart(cases), encoding="utf-8", newline="\n")
        print(f'![满载吞吐量与时延随并发数变化]({image.name})\n')
    matrix(cases)
    print("每档持续 15 秒，保持指定数量的业务操作在途，完成后立即补发。"
          "取本档实际成功完成量除以窗口时长。此处各档只测一次。"
          "单项有 512 名在线用户，心跳另计。时延从实际发起到校验完成。\n")
    print("## 固定到达率复测\n")
    print("确认档为两个 30 秒窗口均通过的计划速率，窗间等待收尾和同步。"
          "表中取两窗中较低的实际完成速率和较高的计划到完成 P95。"
          "确认档是本次验证的下限。发压受限时不能推断服务上限。")
    def bound(c):
        limits = c["bounds"]
        rate = limits["confirmed"]
        slow = max(r["work"]["scheduled_ms"]["p95"] for r in c["trials"][-2:]) if rate else "—"
        goodput = min(r["work"]["goodput_s"] for r in c["trials"][-2:]) if rate else "—"
        return [NAMES[c["case"]], rate or "—", goodput, slow, limits["failed"] or "—", limits["limited"] or "—"]
    table(["场景", "确认档/秒", "窗内完成/秒", "含等待 P95（ms）", "最低未达标档/秒", "最低发压受限档/秒"], map(bound, cases))
    print("## 各档明细\n")
    print("预热和并发阶段的档位为并发数，总数为实际发出量。探测和复测的档位为每秒计划量，总数为全窗计划量。"
          "成功数包含窗外收尾，窗内速率排除收尾。未发出计漏发。全部时延为毫秒。"
          "业务 P50、P95、P99 按实发计，含等待 P95 和心跳 P99 从计划时刻起算。"
          "发压 CPU 取最忙进程占单核的比例。\n")
    for c in cases:
        print(f'### {NAMES[c["case"]]}\n')
        print(f'业务 P95 须低于 {c["p95_ms"]} ms，心跳 P99 须低于 1,000 ms。')
        table(["阶段", "档位", "成功/总数", "漏发", "收尾", "完成量/秒", "P50", "P95", "P99",
               "含等待 P95", "心跳成功/计划", "心跳 P99", "发压 CPU", "结果"], map(detail, c["trials"]))
    print("## 并发档的服务端 CPU 用量\n")
    print("每格为 **Center / Nginx 核数**，用进程累计 CPU 秒数除以窗口秒数估算。"
          "计数包含收尾，所有进程共享 12 核配额。横线表示该并发数未测试。")
    levels = sorted({r["level"] for c in cases for r in closed(c)})
    def usage(c, level):
        for r in closed(c):
            if r["level"] == level:
                return f'{r["center_cpu_s"]/r["seconds"]:.2f} / {r["nginx_cpu_s"]/r["seconds"]:.2f}'
        return "—"
    table(["并发数", *(NAMES[c["case"]] for c in cases)],
          [[level, *(usage(c, level) for c in cases)] for level in levels])
    env = data["environment"]
    print("## 测试环境\n")
    print(f'{env["os"]}，{env["cpus"]} vCPU，Python {env["python"]}，'
          f'{env["nginx"].removeprefix("nginx version: ")}，Nchan {env["nchan"]}。'
          '压测单元共用 12 核和 14 GiB 配额。无公网和大模型推理。\n')
    print(f'- Center SHA-256 为 `{data["binary_sha256"]}`')
    for site, sha in data["sites"].items():
        name = "默认" if site == "default" else "对照"
        print(f'- {name}站点模板 SHA-256 为 `{sha}`')
    print("- 每次测试的程序、模型、脚本与配置摘要见原始 JSON 的 `runs`。")
    if data["interrupted"]:
        print("- 首次合并执行在默认 Relay 预热时中断。保留前三个完整的查询场景，"
              "未完成的预热不计入各档成绩。完整对话和两组 Relay 随后分开运行。")
    for c in cases:
        warm = c["trials"][0]
        if warm["status"] != "pass":
            missed = warm["heartbeat"]["planned"] - warm["heartbeat"]["success"]
            print(f'- {NAMES[c["case"]]}预热未通过，心跳未成功 {missed} 次。'
                  '预热和各并发档独立判定，后续窗口另列。')


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("json", type=Path)
    parser.add_argument("--chart", action="store_true", help="write a sibling SVG for the report")
    args = parser.parse_args()
    render(json.loads(args.json.read_text(encoding="utf-8")), args.json, args.chart)
