"""Run use case 2.4 with independent heartbeat and dialogue clocks on loopback only."""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/test"))
from workload import CLOCK, ROOT, STEP, Service, State, check, dialogue, endpoints, measure, until


def percentiles(values):
    seq = sorted(values)
    return {f"p{p}": round(1000 * seq[math.ceil(p * len(seq) / 100) - 1], 2) for p in (50, 95, 99)} if seq else {}


async def run_stage(users, active, args, shard, t0, inbox):
    # Arrival times remain fixed even when a previous request is slow.
    beats, turns, lag = [], [], []
    errors = Counter()
    busy = set()
    end = t0 + args.seconds

    async def perform(index, due, heartbeat):
        lag.append(CLOCK() - due)
        if not heartbeat and index in busy:
            errors["dropped"] += 1
            return
        try:
            async with asyncio.timeout(10):
                if heartbeat:
                    await users[index].beat()
                    beats.append(CLOCK() - due)
                else:
                    busy.add(index)
                    await dialogue(users[2*index], users[2*index+1], inbox)
                    turns.append(CLOCK() - due)
        except Exception as exc:
            what = str(exc) if type(exc) in (AssertionError, RuntimeError, ValueError) else type(exc).__name__
            errors[("heartbeat:" if heartbeat else "dialogue:") + what[:60]] += 1
        finally:
            if not heartbeat:
                busy.discard(index)

    async def schedule(size, period, heartbeat):
        # Interleave the drivers so no two workers release a batch together.
        async with asyncio.TaskGroup() as group:
            for cycle in range(args.seconds // period):
                for i in range(shard, size, args.drivers):
                    due = t0 + cycle * period + (i + .5) * period / size
                    await until(due)
                    group.create_task(perform(i // args.drivers, due, heartbeat))

    await until(t0)
    client = time.process_time()
    await asyncio.gather(schedule(args.users, STEP, True), schedule(active // 2, args.interval, False), until(end))
    elapsed = CLOCK() - t0
    return {"beats": beats, "turns": turns, "lag": lag, "errors": errors,
            "sockets": sum(u.ws.state == State.OPEN for u in users),
            "elapsed": elapsed, "load_cpu": (time.process_time() - client) / elapsed}


def report(service, args, active, results, core_seconds):
    def combined(key):
        return [v for part in results for v in part[key]]

    beats, turns, lag = (combined(key) for key in ["beats", "turns", "lag"])
    elapsed = max(part["elapsed"] for part in results)
    errors = sum((part["errors"] for part in results), Counter())
    sockets = sum(part["sockets"] for part in results)
    with closing(sqlite3.connect(service.db)) as db:
        leases, = db.execute("SELECT COUNT(*) FROM binding_online WHERE lease_end>?", (time.time_ns()//1000000,)).fetchone()
    planned = active // 2 * (args.seconds // args.interval)
    ok = (leases == sockets == args.users and not errors and len(turns) == planned
          and len(beats) == args.users * args.seconds // STEP
          and percentiles(lag)["p99"] < 100 and percentiles(beats)["p99"] < 1000
          and (not turns or percentiles(turns)["p95"] < 1000))
    print(json.dumps(dict(users=args.users, active=active, duration=args.seconds, interval=args.interval,
                          wss=sockets, leases=leases, heartbeats=len(beats), heartbeat_ms=percentiles(beats),
                          scheduled=planned, completed=len(turns), dialogue_ms=percentiles(turns),
                          start_lag_ms=percentiles(lag), errors=dict(errors), passed=ok,
                          drain_ms=round((elapsed-args.seconds)*1000, 1),
                          center_cores=round(core_seconds/elapsed, 3),
                          driver_cores=[round(part["load_cpu"], 3) for part in results])), flush=True)
    return ok


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--drivers", type=int, default=4)
    parser.add_argument("--users", type=int, required=True)
    parser.add_argument("--active", type=int, nargs="+", required=True, help="even counts including both peers")
    parser.add_argument("--interval", type=int, default=30, help="seconds per pair")
    parser.add_argument("--seconds", type=int, default=120, help="duration per stage")
    args = parser.parse_args()
    if (not 1 <= args.drivers <= 16 or args.users % (args.drivers * 2) or not 2 <= args.users <= 8000 or any(i < 0 or i > args.users or i % 2 for i in args.active)
            or min(args.interval, args.seconds) < 1 or args.seconds % STEP or args.seconds % args.interval):
        parser.error("check user counts and use whole heartbeat and dialogue periods")
    check(os.geteuid() != 0 and {p.name for p in Path("/sys/class/net").iterdir()} == {"lo"},
          "use a non-root private network namespace")
    print("binary", hashlib.sha256(args.binary.read_bytes()).hexdigest(), flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        s = Service(args.binary.resolve(), Path(tmp), ROOT / "models/zh-static-v1")
        try:
            with endpoints(s, args.users) as urls:
                args.windows = args.active
                if not measure(s, urls, args, run_stage, report):
                    raise SystemExit("stage failed acceptance criteria")
        finally:
            s.stop()
