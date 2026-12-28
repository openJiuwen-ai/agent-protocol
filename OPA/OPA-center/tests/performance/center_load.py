"""Measure concurrent HTTPS Query and renewal on an isolated directory, never a live site."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import math
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from https_acceptance import ROOT, Service


def bench(s, count, levels, rounds):
    s.start()
    s.stop()
    with sqlite3.connect(s.db) as db:
        db.execute("INSERT INTO agents VALUES ('work','admin','工作助手','a1')")
        db.execute("UPDATE users SET default_agent='work'")
        db.executemany("INSERT INTO profiles VALUES (?, 'work', ?, ?, '[]',1,1,1,NULL,NULL,?)",
                       [(f"card{i}", f"信贷{i}", "负责北京海淀区信贷业务", str(i)) for i in range(count)])
    s.start()
    auth = s.login("admin")
    key, pub = s.key()
    result = s.call("ReportHeartbeat", {"route": "r-" + "a"*32, "seq": 1, "publicKeys": [pub]}, auth)
    kid = result["kids"][0]
    for _ in range(100):
        with sqlite3.connect(s.db) as db:
            if db.execute("SELECT count(*) FROM profile_vectors").fetchone()[0] == count:
                break
        time.sleep(.2)
    else:
        raise TimeoutError("index backlog")

    headers = {"Content-Type": "application/json", **auth}
    route = "r-" + "a"*32
    names = {f"card{i}" for i in range(count)}

    def query(conn, params, i):
        req = {"method": "Query", "id": i, "jsonrpc": "2.0", "params": {"resource": "profile", **params}}
        conn.request("POST", "/opa/v1/center", json.dumps(req).encode(), headers)
        response = conn.getresponse()
        body = json.loads(response.read())
        items = body["result"]["items"]
        found = {item["name"] for item in items}
        exact = params.get("filter", {}).get("name")
        return (response.status == 200 and body["id"] == i and body["jsonrpc"] == "2.0"
                and "error" not in body and len(items) == len(found)
                and (found == {exact} if exact else len(found) == 5 and found <= names)
                and all(item["route"] == route for item in items))

    def worker(params):
        nonlocal active, peak
        conn = http.client.HTTPSConnection("localhost", s.port, context=s.tls, timeout=15)
        samples = []
        try:
            if not query(conn, {"filter": {"name": "card1"}}, 0) or conn.sock is None:
                raise RuntimeError("HTTPS warmup failed")
            barrier.wait()
            for i in range(rounds):
                with lock:
                    active += 1
                    peak = max(peak, active)
                t0 = time.perf_counter()
                try:
                    if query(conn, params, i+1):
                        samples.append(1000 * (time.perf_counter()-t0))
                except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
                    conn.close()
                finally:
                    with lock:
                        active -= 1
            return samples, time.perf_counter()
        except BaseException:
            barrier.abort()
            raise
        finally:
            conn.close()

    cases = [("exact", {"filter": {"name": "card1"}}),
             ("keyword", {"filter": {"description": "海淀"}}),
             ("vector", {"text": "负责北京海淀区信贷业务"})]
    lock = threading.Lock()
    errors = 0
    seq = 1
    for workers in levels:
        for label, params in cases:
            active = peak = 0
            ready = []
            barrier = threading.Barrier(workers+1, action=lambda: ready.append(time.perf_counter()), timeout=45)
            with ThreadPoolExecutor(workers) as pool:
                futures = [pool.submit(worker, params) for _ in range(workers)]
                barrier.wait()
                seq += 1
                if s.call("ReportHeartbeat", s.signed(auth, seq, kid, key), auth)["bindingVersion"] != 1:
                    raise RuntimeError("binding changed during benchmark")
                results = [f.result() for f in futures]
            elapsed = max(end for _, end in results) - ready[0]
            samples = sorted(v for values, _ in results for v in values)
            total = workers * rounds
            failed = total - len(samples)
            errors += failed
            p50, p95 = (samples[math.ceil(len(samples)*p)-1] if samples else math.nan for p in (.50, .95))
            print(f"{label} profiles={count} clients={workers} peak_inflight={peak} "
                  f"errors={failed}/{total} rps={len(samples)/elapsed:.1f} "
                  f"p50={p50:.1f}ms p95={p95:.1f}ms", flush=True)
    if errors:
        raise SystemExit(f"{errors} failed queries")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("--profiles", type=int, default=500)
    parser.add_argument("--workers", type=int, nargs="+", default=[8])
    parser.add_argument("--rounds", type=int, default=20)
    args = parser.parse_args()
    if args.profiles < 5 or min(args.workers) < 1 or args.rounds < 1:
        parser.error("require at least five profiles and positive workers and rounds")
    with tempfile.TemporaryDirectory() as tmp:
        s = Service(args.binary.resolve(), Path(tmp), ROOT / "models/zh-static-v1")
        try:
            bench(s, args.profiles, args.workers, args.rounds)
        finally:
            s.stop()
