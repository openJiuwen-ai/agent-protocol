"""Print a Markdown report from a passing v1 baseline. Save next to the source JSON."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from statistics import median

from compare import validate

NAMES = dict(exact="精确查询", keyword="关键词查询", semantic="语义查询", relay="Relay 投递", dialogue="完整对话")


def table(head, rows):
    print()
    print("| " + " | ".join(head) + " |")
    print("|---|" + "---:|" * (len(head) - 1))
    for row in rows:
        print("| " + " | ".join(map(str, row)) + " |")
    print()


def row(s):
    m, h = s["work"], s["heartbeat"]
    return [NAMES[s["case"]], s["window"], s["seconds"], f'{s["wss"]:,}',
            f'{m["success"]:,}', m["drained"], f'{m["goodput_s"]:.3f}',
            *(f'{m["latency_ms"][k]:.3f}' for k in ("p50", "p95", "p99")),
            f'{h["success"]:,}', f'{h["latency_ms"]["p99"]:.3f}']


def render(data, source):
    validate(data, True)
    stages = data["stages"]
    start, end = [datetime.fromisoformat(data[k]).astimezone(timezone(timedelta(hours=8)))
                  for k in ("started", "ended")]
    print(f'# OPA 性能基线 · {start:%Y-%m-%d}\n')
    links = f'[原始 JSON]({source.name})'
    if source.resolve().parent == Path(__file__).resolve().parent / "results":
        links += ' · [负载、通过条件与复跑方法](../README.md)'
    print(links + '\n')
    print(f'北京时间 {start:%Y-%m-%d %H:%M:%S} 至 {end:%Y-%m-%d %H:%M:%S}。'
          '5 个场景、15 个正式窗口均通过，预热另列。每窗 WSS 和有效租约数均等于计划在线人数。')
    print()
    work, hb = [sum(s[k]["success"] for s in stages) for k in ("work", "heartbeat")]
    print(f'正式窗口共完成 {work:,} 次业务操作、{hb:,} 次签名心跳，失败和漏发均为 0。'
          '下表吞吐量只计窗内完成。时延单位为毫秒，业务耗时默认从实际发起算起。\n')
    late_work, late_hb = [sum(s[k]["drained"] for s in stages) for k in ("work", "heartbeat")]
    print(f'其中 {late_work} 次业务操作和 {late_hb} 次心跳在收尾阶段完成，计入成功数和时延。\n')
    print('## 三个窗口的中位数\n')
    print('每列分别取三个窗口的中位数。完整对话按轮计，Relay 按条计，查询按次计。')
    summary = []
    for case, label in NAMES.items():
        group = [s for s in stages if s["case"] == case]
        numbers = [[s["work"]["goodput_s"], *(s["work"]["latency_ms"][k] for k in ("p50", "p95", "p99")),
                    s["heartbeat"]["latency_ms"]["p99"]] for s in group]
        summary.append([label, f'{sum(s["work"]["success"] for s in group):,}',
                        *(f"{median(col):.3f}" for col in zip(*numbers))])
    table(["场景", "成功总数", "完成量/秒", "P50", "P95", "P99", "心跳 P99"], summary)
    print("## 完整对话的累计时延\n")
    print("从发起方开始语义查询起算。请求受理包含收件方查公钥、验签和落库，回执和答复均含发起方验签。"
          "每行是同一窗口内各阶段的 P95，各阶段分位数不能相加。")
    dialogues = [s for s in stages if s["case"] == "dialogue"]
    table(["窗口", "找到对端", "请求受理", "收到回执", "收到答复", "含调度等待的整轮"],
          [[s["window"], *(s["work"]["milestones_ms"][k]["p95"] for k in ("discovery", "accepted", "receipt")),
            s["work"]["latency_ms"]["p95"], s["work"]["scheduled_ms"]["p95"]] for s in dialogues])
    head = ["场景", "窗", "秒", "在线", "成功", "收尾", "完成量/秒", "P50", "P95", "P99", "心跳成功", "心跳 P99"]
    print("## 正式窗口\n")
    print("每行的成功数等于计划数。收尾指窗口结束后才成功的业务操作，已计入成功总数。")
    table(head, map(row, stages))
    print("## 调度与资源\n")
    print("业务和心跳分别列出计划时刻至实际开始的 P99。CPU 用量为各组进程累计 CPU 秒，包含收尾。"
          "在途峰值取四个发压进程中最高的单进程值，配置上限为 32。")
    table(["场景", "窗", "业务调度", "心跳调度", "在途峰值", "Center CPU", "Nginx CPU", "发压 CPU"],
          [[NAMES[s["case"]], s["window"], s["work"]["lag_ms"]["p99"], s["heartbeat"]["lag_ms"]["p99"],
            max(r["peak_in_flight_per_driver"]), r["center_cpu_s"], r["nginx_cpu_s"], f'{sum(r["driver_cpu_s"]):.3f}']
           for s in stages for r in [s["resources"]]])
    print("## 预热窗口")
    table(head, map(row, data["warmups"]))
    env = data["environment"]
    print("## 环境与版本\n")
    print(f'{env["os"]}，内核 {env["kernel"]}，{env["cpus"]} vCPU。'
          f'Python {env["python"]}，{env["nginx"].removeprefix("nginx version: ")}，Nchan {env["nchan"]}。'
          '各依赖版本、模型摘要和资源配额见 JSON 的 `environment`。\n')
    for key, label in [("binary", "Center 程序"), ("site", "站点模板"), ("harness", "压测脚本与夹具")]:
        print(f'- {label} SHA-256 为 `{data[key + "_sha256"]}`')


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("json", type=Path)
    args = parser.parse_args()
    render(json.loads(args.json.read_text(encoding="utf-8")), args.json)
