"""Reproducible OPA loopback benchmark. Run with a private network and an unprivileged user."""
import argparse
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import resource
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from uuid import uuid4

from metrics import summarize
from workload import CLOCK, ROOT, STEP, Service, State, check, cpu, dialogue, endpoints, measure, until

HERE = Path(__file__).resolve().parent
MODEL = ROOT / "models/zh-static-v1"
DRIVERS = 4
WARMUP = 30
MAX_IN_FLIGHT = 32
TIMEOUT = 10


def configuration(quick):
    cases = []
    for case, rate, limit in [("exact", 300, 100), ("keyword", 100, 250),
                              ("semantic", 80, 250), ("relay", 400, 100), ("dialogue", None, 1000)]:
        mixed = case == "dialogue"
        users = 24 if quick else 4000 if mixed else 512
        seconds = 5 if quick else 60 if mixed else 30
        pairs = (12 if quick else 500) if mixed else users // 2
        if quick:
            planned = 12 if mixed else 40
        else:
            planned = pairs * seconds // STEP if mixed else rate * seconds
        cases.append(dict(case=case, users=users, seconds=seconds, planned=planned, pairs=pairs, p95_ms=limit))
    return dict(cases=cases, drivers=DRIVERS, windows=1 if quick else 3, warmup=5 if quick else WARMUP,
                heartbeat_interval=STEP, timeout=TIMEOUT, per_driver_limit=MAX_IN_FLIGHT)


async def issue(case, a, b, inbox, marks):
    if case == "dialogue":
        await dialogue(a, b, inbox, marks)
    elif case == "relay":
        # A unique, opaque 1024-byte JSON document. Require both the HTTP ack and exact delivery.
        body = b'{"id":"' + uuid4().hex.encode() + b'","text":"' + b'x' * 973 + b'"}'
        check(len(body) == 1024, "payload length")
        res = await a.client.post("https:" + a.relay[4:] + "/" + b.route,
                                  content=body, headers={"Content-Type": "application/json"})
        check(res.status_code == 201, "relay status")
        check((await b.ws.recv()).encode() == body, "wrong delivery")
    elif case == "exact":
        await a.find(b)
    elif case == "keyword":
        keyword = b.duty.rsplit(" ", 1)[0] if " " in b.duty else "海淀"
        await a.find(b, filter={"description": keyword})
    elif case == "semantic":
        await a.find(b, text=b.duty)
    else:
        raise ValueError(case)


def counts(args, window):
    seconds = args.seconds if window else args.warmup
    return seconds, {"work": args.planned * seconds // args.seconds,
                     "heartbeat": args.users * seconds // STEP}


async def window_load(users, window, args, shard, origin, inbox):
    seconds, totals = counts(args, window)
    samples = {key: [] for key in totals}
    busy = set()
    peak = 0

    async def perform(kind, index, due):
        nonlocal peak
        start = CLOCK() - origin
        sample = dict(due=due, lag=start-due)
        samples[kind].append(sample)
        key = (kind, index)
        if start >= seconds or start - due >= .1:
            sample["drop"] = "late"
            return
        if key in busy or len(busy) >= MAX_IN_FLIGHT:
            sample["drop"] = "busy"
            return
        busy.add(key)
        peak = max(peak, len(busy))
        sample["start"] = start
        marks = {}
        try:
            async with asyncio.timeout(TIMEOUT):
                if kind == "heartbeat":
                    await users[index].beat()
                else:
                    await issue(args.case, users[2*index], users[2*index+1], inbox, marks)
            sample["finish"] = CLOCK() - origin
            sample.update({k: v - origin for k, v in marks.items()})
        except Exception as exc:
            sample["error"] = type(exc).__name__
        finally:
            busy.remove(key)

    async def schedule(kind, total):
        slots = (args.users if kind == "heartbeat" else args.pairs) // DRIVERS
        async with asyncio.TaskGroup() as group:
            for i in range(shard, total, DRIVERS):
                due = i * seconds / total
                await until(origin + due)
                group.create_task(perform(kind, (i // DRIVERS) % slots, due))

    await until(origin)
    before = time.process_time()
    await asyncio.gather(*(schedule(k, n) for k, n in totals.items()), until(origin + seconds))
    return dict(**samples, peak=peak, driver_cpu=time.process_time()-before,
                elapsed=CLOCK()-origin, wss=sum(u.ws.state == State.OPEN for u in users))


def nginx_cpu(pid):
    children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
    return sum(cpu(child) for child in children) + cpu(pid)


def run_case(binary, settings, report):
    config = report["config"]
    args = SimpleNamespace(**settings, drivers=DRIVERS, warmup=config["warmup"],
                           windows=range(config["windows"] + 1))

    def record(service, args, window, results, core_seconds):
        nonlocal previous
        duration, targets = counts(args, window)
        wss = sum(r["wss"] for r in results)
        with closing(sqlite3.connect(service.db)) as db:
            leases, = db.execute("SELECT COUNT(*) FROM binding_online WHERE lease_end>?",
                                 (time.time_ns() // 1000000,)).fetchone()
        metrics = {}
        invalid, failed = [], []
        for key, planned in targets.items():
            limit, tail = (args.p95_ms, "p95") if key == "work" else (1000, "p99")
            m = summarize([r[key] for r in results], planned, duration, limit, tail)
            invalid.extend(key + "." + reason for reason in m["invalid"])
            failed.extend(key + "." + reason for reason in m["failures"])
            metrics[key] = m
        if wss != args.users or leases != args.users:
            failed.append("offline")
        current = nginx_cpu(urls.nginx)
        resources = dict(center_cpu_s=round(core_seconds, 3), nginx_cpu_s=round(current-previous, 3),
                         driver_cpu_s=[round(r["driver_cpu"], 3) for r in results],
                         peak_in_flight_per_driver=[r["peak"] for r in results])
        previous = current
        status = "invalid" if invalid else "fail" if failed else "pass"
        stage = dict(case=args.case, window=window, seconds=duration, wss=wss, leases=leases,
                     drain_ms=round((max(r["elapsed"] for r in results)-duration)*1000, 3),
                     resources=resources, status=status, reasons=invalid+failed, **metrics)
        report["stages" if window else "warmups"].append(stage)
        print(args.case, window, status, metrics["work"]["success"], metrics["work"]["latency_ms"],
              "heartbeat", metrics["heartbeat"]["success"], "reasons", stage["reasons"], flush=True)
        return status == "pass"

    with tempfile.TemporaryDirectory() as tmp:
        service = Service(binary, Path(tmp), MODEL)
        try:
            with endpoints(service, args.users) as urls:
                previous = nginx_cpu(urls.nginx)
                return measure(service, urls, args, window_load, record)
        finally:
            service.stop()


def digest(files):
    h = hashlib.sha256()
    for path in files:
        h.update(path.name.encode() + b"\0" + hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).digest())
    return h.hexdigest()


def environment():
    cgroup = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().strip().split("::/")[-1]
    model = next(line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                 if line.startswith("model name"))
    return dict(os=platform.freedesktop_os_release()["PRETTY_NAME"], kernel=platform.release(),
                cpu=model, cpus=len(os.sched_getaffinity(0)), nice=os.nice(0),
                nofile=resource.getrlimit(resource.RLIMIT_NOFILE)[0],
                cgroup={k: (cgroup/k).read_text().strip() for k in ("cpu.max", "memory.max", "pids.max")},
                python=platform.python_version(), dependencies={p: version(p) for p in
                    ("httpx", "httpcore", "websockets", "cryptography", "jsonschema", "pyyaml")},
                nginx=subprocess.check_output(["/usr/sbin/nginx", "-v"], stderr=subprocess.STDOUT, text=True).strip(),
                nchan=subprocess.check_output(["dpkg-query", "-W", "-f=${Version}", "libnginx-mod-nchan"], text=True),
                model_sha256=hashlib.sha256((MODEL / "vectors.bin").read_bytes()).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--profile", choices=["quick", "baseline"], required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if os.geteuid() == 0 or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}:
        parser.error("use an unprivileged private network namespace")
    binary = args.binary.resolve(strict=True)
    files = [HERE / name for name in ("perf.py", "metrics.py", "workload.py")]
    files += [ROOT / "tests" / name for name in ("https_acceptance.py", "relay_v3.py")]
    files.append(ROOT.parent / "OPA-relay/docs/frame.schema.json")
    report = dict(schema=1, profile=args.profile, config=configuration(args.profile == "quick"),
                  started=datetime.now(timezone.utc).isoformat(), environment=environment(),
                  harness_sha256=digest(files), binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                  site_sha256=digest([ROOT / "deploy/opa-center.nginx", ROOT.parent / "OPA-relay/opa-relay.conf"]),
                  warmups=[], stages=[], status="invalid")
    try:
        output = args.output.open("x", encoding="utf-8")
    except OSError as exc:
        parser.error(str(exc))
    with output as file:
        try:
            for case in report["config"]["cases"]:
                print("starting", case, flush=True)
                if not run_case(binary, case, report):
                    report["status"] = next(s["status"] for s in report["warmups"] + report["stages"]
                                            if s["status"] != "pass")
                    break
            else:
                report["status"] = "pass"
        except Exception as exc:
            report["error"] = type(exc).__name__
            print("invalid run:", type(exc).__name__, file=sys.stderr)
        report["ended"] = datetime.now(timezone.utc).isoformat()
        json.dump(report, file, ensure_ascii=False, indent=2, allow_nan=False)
        file.write("\n")
    return {"pass": 0, "fail": 1, "invalid": 2}[report["status"]]


if __name__ == "__main__":
    sys.exit(main())
