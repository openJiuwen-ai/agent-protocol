"""Closed-loop saturation by concurrency, then open-loop checks in an isolated namespace."""
import argparse
import asyncio
from collections import deque
from contextlib import closing
from copy import copy
from datetime import datetime, timezone
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import ssl
import sys
import tempfile
import time
from types import SimpleNamespace

from capacity_http import LocalHTTP
from capacity_plan import classify, find_rate
from metrics import summarize
from perf import HERE, MODEL, TIMEOUT, configuration, digest, environment, issue, nginx_cpu
from workload import CLOCK, ROOT, STEP, Service, State, check, endpoints, measure, until

PROCESSES = 8
LEVELS = [1, 4, 8, 16, 32, 64, 128, 256]
CEILINGS = dict(exact=16000, keyword=2000, semantic=2000, relay=48000, dialogue=60)
DURATIONS = dict(warmup=10, closed=15, probe=10, confirm=30)


def trials(settings):
    name = settings["case"]
    levels = [1, 2, 4, 8] if name == "dialogue" else LEVELS
    yield "warmup", min(8, levels[-1])
    peak = 0
    for level in levels:
        row = yield "closed", level
        peak = max(peak, row["work"]["goodput_s"])
    search = find_rate(peak, CEILINGS[name])
    status = None
    while True:
        try:
            next_trial = search.send(status)
        except StopIteration as done:
            return done.value
        row = yield next_trial
        status = row["status"]


def attach_client(sender, tls):
    # Business traffic has a dedicated TLS stream. Heartbeats retain the original httpx client.
    proxy = copy(sender)
    proxy.client = LocalHTTP(tls)
    close = sender.close

    async def close_both():
        try:
            await proxy.client.aclose()
        finally:
            await close()

    sender.close = close_both
    return proxy


async def drive(users, window, args, shard, origin, inbox):
    if not window:
        tls = ssl.create_default_context(cafile=args.ca)
        args.pairs_local = deque()
        for i in range(len(range(shard, args.pairs, PROCESSES))):
            a, b = users[2*i:2*i+2]
            if args.case != "dialogue":
                a = attach_client(a, tls)
            args.pairs_local.append((a, b))
        args.cursor = 0
    slots = args.pairs_local
    # The parent publishes a new command before releasing each synchronized window.
    seconds, concurrency, amount = args.command[:]
    samples, beats = [], []
    total_slots = len(slots)
    peak = errors = 0
    end = origin + seconds

    async def execute(due, user=None):
        nonlocal peak, errors
        start = CLOCK() - origin
        row = dict(start=start, due=due, lag=start-due)
        if user is None:
            samples.append(row)
            if not slots or start - due >= .1:
                del row["start"]
                row["drop"] = "busy" if not slots else "late"
                return
            pair = slots.popleft()
            peak = max(peak, total_slots - len(slots))
        else:
            beats.append(row)
        try:
            async with asyncio.timeout(TIMEOUT):
                if user is not None:
                    await user.beat()
                else:
                    await issue(args.case, *pair, inbox, {})
            row["finish"] = CLOCK() - origin
        except Exception as exc:
            row["error"] = type(exc).__name__
            errors += 1
            check(errors < 100, "too many failures in one load process")
        finally:
            if user is None:
                slots.append(pair)

    async def closed():
        # One outstanding transaction per lane. Replace each completed transaction immediately.
        while (now := CLOCK()) < end:
            await execute(now - origin)

    async def arrivals(n, heartbeats):
        async with asyncio.TaskGroup() as group:
            for i in range(shard, n, PROCESSES):
                due = i * seconds / n
                if origin + due > CLOCK():
                    await until(origin + due)
                user = None
                if heartbeats:
                    user = users[args.cursor % len(users)]
                    args.cursor += 1
                group.create_task(execute(due, user))

    await until(origin)
    before = time.process_time()
    tasks = ([closed() for _ in range(shard, concurrency, PROCESSES)] if concurrency
             else [arrivals(amount, False)])
    await asyncio.gather(*tasks, arrivals(args.users * seconds // STEP, True), until(end))
    elapsed = CLOCK() - origin
    return dict(work=samples, heartbeat=beats, peak=peak, elapsed=elapsed,
                cpu=(time.process_time()-before)/elapsed, wss=sum(u.ws.state == State.OPEN for u in users))


def aggregate(args, phase, level, results, core_seconds, proxy_seconds, leases):
    seconds, concurrency, amount = args.command[:]
    metrics = {}
    for key in ("work", "heartbeat"):
        parts = [r[key] for r in results]
        target = (sum(map(len, parts)) if concurrency else amount) if key == "work" else args.users * seconds // STEP
        limit, tail = (args.p95_ms, "p95") if key == "work" else (1000, "p99")
        m = summarize(parts, target, seconds, limit, tail)
        m["late_starts"] = sum(row.get("start", 0) >= seconds for part in parts for row in part)
        metrics[key] = m
    wss = sum(r["wss"] for r in results)
    cpu = max(r["cpu"] for r in results)
    status, reasons = classify(metrics.values(), wss == leases == args.users, cpu)
    if not metrics["work"]["sent"] or (concurrency and sum(r["peak"] for r in results) != concurrency):
        status = "invalid"
        reasons.append("incomplete_load")
    return dict(phase=phase, level=level, seconds=seconds, status=status, reasons=reasons,
                wss=wss, leases=leases, peak_by_process=[r["peak"] for r in results],
                driver_max_cpu=round(cpu, 4), center_cpu_s=round(core_seconds, 3),
                nginx_cpu_s=round(proxy_seconds, 3), **metrics)


def run_case(binary, settings, section, save):
    plan = trials(settings)
    command = multiprocessing.get_context("spawn").RawArray("i", 3)
    args = SimpleNamespace(case=settings["case"], users=settings["users"], pairs=settings["pairs"],
                           p95_ms=settings["p95_ms"], seconds=30, windows=range(100),
                           command=command, drivers=PROCESSES)

    def advance(row):
        nonlocal phase, level
        try:
            phase, level = plan.send(row)
        except StopIteration as done:
            section["bounds"] = done.value
            return False
        seconds = DURATIONS[phase]
        closed = phase in ("closed", "warmup")
        command[:] = (seconds, level if closed else 0, 0 if closed else seconds*level)
        return True

    def record(service, args, window, results, core_seconds):
        nonlocal previous
        with closing(sqlite3.connect(service.db)) as db:
            leases, = db.execute("SELECT COUNT(*) FROM binding_online WHERE lease_end>?",
                                 (time.time_ns() // 1000000,)).fetchone()
        current = nginx_cpu(urls.nginx)
        row = aggregate(args, phase, level, results, core_seconds, current-previous, leases)
        previous = current
        section["trials"].append(row)
        m = row["work"]
        print("stage", args.case, phase, level, row["status"], m["goodput_s"], m["latency_ms"],
              m["errors"], m["drops"], row["reasons"], flush=True)
        save()
        check(row["status"] != "invalid", "invalid driver results")
        return advance(row)

    phase, level = None, None
    advance(None)
    with tempfile.TemporaryDirectory() as tmp:
        service = Service(binary, Path(tmp), MODEL)
        args.ca = str(service.root / "ca")
        try:
            with endpoints(service, args.users) as urls:
                previous = nginx_cpu(urls.nginx)
                measure(service, urls, args, drive, record)
        finally:
            service.stop()
    check("bounds" in section, "incomplete search")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", choices=CEILINGS)
    args = parser.parse_args()
    if os.geteuid() == 0 or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}:
        parser.error("use an unprivileged private network namespace")
    binary = args.binary.resolve(strict=True)
    cases = [c for c in configuration(False)["cases"] if args.case in (None, c["case"])]
    files = [HERE / name for name in ("capacity.py", "capacity_plan.py", "capacity_http.py",
                                      "perf.py", "metrics.py", "workload.py")]
    files += [ROOT / "tests" / name for name in ("https_acceptance.py", "relay_v3.py")]
    files.append(ROOT.parent / "OPA-relay/docs/frame.schema.json")
    data = dict(schema=1, profile="capacity", started=datetime.now(timezone.utc).isoformat(),
                environment=environment(), processes=PROCESSES, durations=DURATIONS, ceilings=CEILINGS,
                binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(), harness_sha256=digest(files),
                site_sha256=digest([ROOT / "deploy/opa-center.nginx", ROOT.parent / "OPA-relay/opa-relay.conf"]),
                cases=[], status="incomplete")
    with args.output.open("x", encoding="utf-8") as file:
        def save():
            file.seek(0)
            json.dump(data, file, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            file.write("\n")
            file.truncate()
            file.flush()

        try:
            for case in cases:
                section = {k: case[k] for k in ("case", "users", "pairs", "p95_ms")}
                section["trials"] = []
                data["cases"].append(section)
                run_case(binary, case, section, save)
                save()
            data["status"] = "complete" if all(c["bounds"]["confirmed"] for c in data["cases"]) else "unconfirmed"
        finally:
            data["ended"] = datetime.now(timezone.utc).isoformat()
            save()
    return int(data["status"] != "complete")


if __name__ == "__main__":
    sys.exit(main())
