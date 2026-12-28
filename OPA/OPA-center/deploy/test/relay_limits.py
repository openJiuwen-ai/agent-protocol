"""Probe unmodified Relay instances. The first operation error stops new traffic on all drivers."""
import argparse
import asyncio
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import ssl
import tempfile
import time
from types import SimpleNamespace

from capacity import LEVELS, PROCESSES, aggregate, attach_client
from metrics import percentiles
from perf import HERE, MODEL, TIMEOUT, digest, environment, issue, nginx_cpu
from workload import CLOCK, ROOT, STEP, Service, State, endpoints, measure, until


def sender(user, tls):
    proxy = attach_client(user, tls)
    post = proxy.client.post

    async def checked(*args, **kwargs):
        response = await post(*args, **kwargs)
        if response.status_code != 201:
            raise RuntimeError(f"HTTP_{response.status_code}")
        return response

    proxy.client.post = checked
    return proxy


async def drive(users, window, args, shard, origin, inbox):
    tls = ssl.create_default_context(cafile=args.ca)
    slots = deque((sender(a, tls), b) for a, b in zip(users[::2], users[1::2]))
    count = len(slots)
    samples, beats = [], []
    seconds, concurrency, amount = args.command
    end = origin + seconds
    cutoff = args.stop.get_obj()
    peak = 0

    async def execute(due, user=None):
        nonlocal peak
        if cutoff.value:
            return
        start = CLOCK() - origin
        row = dict(due=due, lag=start-due)
        if user is None:
            samples.append(row)
            if not slots or start - due >= .1:
                row["drop"] = "busy" if not slots else "late"
                return
            pair = slots.popleft()
            peak = max(peak, count - len(slots))
        else:
            beats.append(row)
        row["start"] = start
        try:
            async with asyncio.timeout(TIMEOUT):
                if user is None:
                    await issue("relay", *pair, inbox, {})
                else:
                    await user.beat()
            row["finish"] = CLOCK() - origin
        except Exception as exc:
            # Synchronized first writer, cheap shared-memory poll on every dispatch.
            with args.stop.get_lock():
                if not cutoff.value:
                    cutoff.value = CLOCK() - origin
            row["error"] = str(exc) if str(exc).startswith("HTTP_") else type(exc).__name__
        finally:
            if user is None:
                slots.append(pair)

    async def closed():
        while not cutoff.value and (now := CLOCK()) < end:
            await execute(now - origin)

    async def arrivals(n, beat=False):
        async with asyncio.TaskGroup() as group:
            for i in range(shard, n, PROCESSES):
                if cutoff.value:
                    break
                due = i * seconds / n
                if CLOCK() < origin + due:
                    await until(origin + due)
                user = users[i // PROCESSES] if beat else None
                group.create_task(execute(due, user))

    await until(origin)
    before = time.process_time()
    tasks = ([closed() for _ in range(shard, concurrency, PROCESSES)] if concurrency
             else [arrivals(amount)])
    await asyncio.gather(*tasks, arrivals(args.users * seconds // STEP, True))
    if not cutoff.value:
        await until(end)
    elapsed = CLOCK() - origin
    return dict(work=samples, heartbeat=beats, peak=peak, elapsed=elapsed,
                cpu=(time.process_time()-before)/elapsed, wss=sum(u.ws.state == State.OPEN for u in users))


def trial(binary, phase, level):
    seconds = 30 if phase == "confirm" else 15
    fixed = phase == "closed"
    args = SimpleNamespace(users=512, drivers=PROCESSES, seconds=seconds, p95_ms=100, windows=[0],
                           command=(seconds, level if fixed else 0, 0 if fixed else seconds*level),
                           stop=multiprocessing.get_context("spawn").Value("d", 0))
    row = {}

    def record(service, args, window, parts, core_seconds):
        with closing(sqlite3.connect(service.db)) as db:
            leases, = db.execute("SELECT COUNT(*) FROM binding_online WHERE lease_end>?",
                                 (time.time_ns() // 1000000,)).fetchone()
        row.update(aggregate(args, phase, level, parts, core_seconds, nginx_cpu(urls.nginx)-cpu, leases))
        duration = min(seconds, args.stop.value or seconds)
        row.update(elapsed_s=round(duration, 6), truncated=bool(args.stop.value))
        if args.stop.value:
            row.update(status="fail", reasons=["abort_on_error"])
            for key in ("work", "heartbeat"):
                times = [s["finish"]-s["start"] for p in parts for s in p[key]
                         if "finish" in s and s["finish"] < duration]
                row[key].update(before_stop=len(times), before_stop_qps=round(len(times)/duration, 3),
                                before_stop_ms=percentiles(times))
        return False

    # A new Nchan shared-memory zone, temporary database and user sessions per level.
    with tempfile.TemporaryDirectory() as tmp:
        s = Service(binary, Path(tmp), MODEL)
        args.ca = str(s.root / "ca")
        try:
            with endpoints(s, args.users) as urls:
                cpu = nginx_cpu(urls.nginx)
                measure(s, urls, args, drive, record)
        finally:
            s.stop()
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    opts = parser.parse_args()
    if os.geteuid() == 0 or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}:
        parser.error("use an unprivileged private network namespace")
    binary = opts.binary.resolve(strict=True)
    files = [HERE / name for name in ("relay_limits.py", "capacity.py", "capacity_plan.py", "capacity_http.py",
                                      "perf.py", "metrics.py", "workload.py")]
    files += [ROOT / "tests" / name for name in ("https_acceptance.py", "relay_v3.py")]
    data = dict(schema=1, profile="relay_limits", started=datetime.now(timezone.utc).isoformat(),
                users=512, processes=PROCESSES, environment=environment(), trials=[], confirmed=None,
                binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(), harness_sha256=digest(files),
                site_sha256=digest([ROOT / "deploy/opa-center.nginx", ROOT.parent / "OPA-relay/opa-relay.conf"]),
                status="incomplete")
    with opts.output.open("x", encoding="utf-8") as file:
        def save():
            file.seek(0)
            json.dump(data, file, ensure_ascii=False, allow_nan=False, indent=2)
            file.truncate()
            file.flush()

        def run(phase, level):
            print("start", phase, level, flush=True)
            row = trial(binary, phase, level)
            data["trials"].append(row)
            save()
            m = row["work"]
            print(phase, level, row["status"], row["elapsed_s"], m.get("before_stop_qps", m["goodput_s"]),
                  m.get("before_stop_ms", m["latency_ms"]), m["errors"], m["drops"], flush=True)
            return row["status"] == "pass"

        try:
            for n in LEVELS:
                run("closed", n)
            best = 400
            for rate in (800, 1600, 3200, 6400, 12800, 25600):
                if not run("probe", rate):
                    break
                best = rate
            while best:
                if run("confirm", best) and run("confirm", best):
                    break
                best //= 2
            data.update(confirmed=best or None, status="complete" if best else "unconfirmed")
        finally:
            data["ended"] = datetime.now(timezone.utc).isoformat()
            save()
    return int(not data["confirmed"])


if __name__ == "__main__":
    raise SystemExit(main())
