"""Plot measured, error-free use case 2.4 stages from mixed-results.json."""
import json
from pathlib import Path

HERE = Path(__file__).parent


def points(data):
    best = {}
    failed = {(row["users"], row["active"]) for run in data["runs"]
              for row in run["stages"] if not row["passed"]}
    for run in data["runs"]:
        for row in run["stages"]:
            n, a = row["users"], row["active"]
            if (n, a) in failed or not a:
                continue
            assert row["wss"] == row["leases"] == n and not row["errors"]
            assert row["heartbeats"] * data["heartbeat_interval_seconds"] == n * row["duration"]
            assert row["completed"] == row["scheduled"] == a * row["duration"] // (2 * row["interval"])
            assert row["interval"] == 30 and data["body_chars_per_direction"] == 200
            # Break ties by retaining the longer uninterrupted window.
            if n not in best or (a, row["duration"]) > (best[n]["active"], best[n]["duration"]):
                best[n] = row
    result = [best[n] for n in sorted(best)]
    assert len(result) > 1 and result[0]["active"] == result[0]["users"]
    return result


def chart(rows):
    x0, x1, top, bottom = 140, 1010, 132, 438
    lo, hi = rows[0]["users"], rows[-1]["users"]
    ceiling = ((max(row["active"] for row in rows) + 499) // 500) * 500
    coords = [(round(x0 + (row["users"] - lo) * (x1-x0)/(hi-lo)),
               round(bottom - row["active"] * (bottom-top)/ceiling)) for row in rows]
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="1100" height="524" viewBox="0 0 1100 524" role="img">',
           '<title>在线人数与 100% 成功率下的最高实测收发人数</title>',
           '<desc>每个点标注参与收发的总人数和从查找到答复验签的 P95 耗时。</desc>',
           '<rect width="1100" height="524" rx="18" fill="#ffffff"/>',
           '<g font-family="Segoe UI, Microsoft YaHei, PingFang SC, Noto Sans CJK SC, sans-serif" fill="#18384b">',
           '<text x="32" y="42" font-size="24" font-weight="700">100% 成功率下的最高实测收发人数</text>',
           '<text x="1068" y="40" font-size="16" fill="#536977" text-anchor="end">每对每 30 秒一轮 · 请求和答复各 200 字</text>',
           '<g fill="#526c79" font-size="16" text-anchor="middle">',
           *(f'<text x="23" y="{258+i*20}">{c}</text>' for i, c in enumerate("收发人数")),
           '</g>']
    for tick in range(0, ceiling + 1, 500):
        y = round(bottom - tick * (bottom-top)/ceiling)
        svg.append(f'<path d="M{x0} {y}H{x1}" stroke="#dce8e9"/>')
        svg.append(f'<text x="{x0-56}" y="{y+6}" font-size="16" fill="#526c79" text-anchor="end">{tick:,}</text>')
    path = " ".join(f"{x},{y}" for x, y in coords)
    svg += [f'<polygon points="{x0},{bottom} {path} {x1},{bottom}" fill="#e1f4ef"/>',
            f'<polyline points="{path}" stroke="#08796e" stroke-width="4" fill="none" stroke-linejoin="round"/>']
    for i, ((x, y), row) in enumerate(zip(coords, rows)):
        # Clear both line segments under the width of the latency annotation.
        slopes = [(y - v) / abs(x - u) for u, v in coords[max(0, i-1):i+2] if u != x]
        offset = 21 + round(52 * max(0, *slopes))
        n, a, latency = row["users"], row["active"], row["dialogue_ms"]["p95"]
        svg += [f'<g text-anchor="middle" transform="translate({x} 0)">',
                f'<path d="M0 {y}V{bottom}" stroke="#87bab3" stroke-dasharray="4 5"/>',
                f'<circle cy="{y}" r="7" stroke="#08796e" fill="white" stroke-width="4"/>',
                f'<text y="{y-offset-24}" stroke="white" stroke-width="5" paint-order="stroke" font-size="22" font-weight="700" fill="#035f58">{a:,} 人</text>',
                f'<text y="{y-offset}" stroke="white" stroke-width="5" paint-order="stroke" font-size="16" fill="#38566a">P95 {latency:.1f} ms</text>',
                f'<text y="{bottom+30}" font-size="17">{n:,}</text></g>']
    svg += ['<text x="575" y="503" text-anchor="middle" font-size="17" fill="#526c79">在线人数</text>',
            '</g></svg>']
    return "\n".join(svg) + "\n"


if __name__ == "__main__":
    data = json.loads((HERE / "mixed-results.json").read_text(encoding="utf-8"))
    (HERE / "online-capacity.svg").write_text(chart(points(data)), encoding="utf-8", newline="\n")
