"""Shared isolated Center, Nginx/Nchan and signed test peers for both load runners."""
import asyncio
from contextlib import contextmanager, closing
import json
import multiprocessing
import os
import ssl
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
from websockets.asyncio.client import connect
from websockets.protocol import State

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from https_acceptance import ROOT, Service
from relay_v3 import Peer, check, encode

CLOCK = time.monotonic
STEP = 30
QUESTION = ("请帮我核对企业续贷申请所需的资料并说明办理流程和预计时间" * 10)[:200]
ANSWER = ("请先准备企业营业执照和财务报表再与客户经理确认续贷办理日期" * 10)[:200]


def duty(i):
    if i == 1:
        return "负责北京海淀区信贷业务"
    cities = "北京 上海 深圳 广州 成都 重庆 厦门 福州 西安 武汉 杭州 郑州 南宁 兰州 天津 青岛 合肥 昆明 长沙 济南".split()
    sectors = "汽车 食品 软件 医疗 银行 餐饮 通信 保险 电力 建筑 物流 旅游 农业 教育 能源 服装 游戏 地产 电子 航空".split()
    tasks = "产品设计 人才招聘 合同审查 客户支持 技术写作 专利检索 财务报销 数据分析 进度跟踪 预算编制 订单管理 采购审批 质量管理 风险评估 培训 项目管理 客户服务 软件开发 平面设计 网络运维".split()
    return f"{cities[i % 20]} {sectors[i // 20 % 20]} {tasks[i // 400]}"


def seed(s, count):
    # Only the disposable database is seeded. CreateSession, WSS and all
    # heartbeats go through the two TLS entry points, including warm-up.
    s.start()
    s.stop()
    with closing(sqlite3.connect(s.db)) as db, db:
        password, = db.execute("SELECT password FROM users WHERE username='admin'").fetchone()
        for i in range(count):
            name = f"peer-{i}"
            db.execute("INSERT INTO users(username,generation,password,display,default_agent,revision)"
                       " VALUES (?,?,?,?,?,?)", (name, name, password, name, name, name))
            db.execute("INSERT INTO agents VALUES (?,?,?,?)", (name,) * 4)
            db.execute("INSERT INTO profiles VALUES (?,?,?,?,'[]',1,1,1,NULL,NULL,?)",
                       (name, name, name, duty(i), name))


@contextmanager
def endpoints(s, count):
    # Mirror the Center reverse proxy and Nchan site, retaining their TLS,
    # Host / SNI, ping, keepalive and message buffering settings.
    seed(s, count)
    backend = 28443
    relay = 29001
    check(s.port not in (backend, relay), "port collision")
    s.config["listen"] = f"127.0.0.1:{backend}"
    s.configure()
    s.process = subprocess.Popen(s.cmd)
    conf = """load_module /usr/lib/nginx/modules/ngx_nchan_module.so;
worker_processes auto;
pid nginx.pid;
events { worker_connections 768; }
http {
    access_log off;
    client_body_temp_path body;
    proxy_temp_path proxy;
    fastcgi_temp_path fastcgi;
    scgi_temp_path scgi;
    uwsgi_temp_path uwsgi;
"""
    for path in [ROOT / "deploy/opa-center.nginx", ROOT.parent / "OPA-relay/opa-relay.conf"]:
        site = path.read_text()
        site = site.replace("listen 9000 ssl;", f"listen 127.0.0.1:{s.port} ssl;")
        site = site.replace("listen 9001 ssl;", f"listen 127.0.0.1:{relay} ssl;")
        site = site.replace("127.0.0.1:18443", f"127.0.0.1:{backend}")
        site = site.replace("opa-ioa.com", "localhost")
        for old, new in (("tls/preview-9000/server.key", "key"), ("tls/preview-9000/server.crt", "ca"),
                         ("tls/loopback.pem", "ca")):
            site = site.replace("/etc/opa-center/" + old, str(s.root / new))
        check(re.findall(r"\blisten\s+(\S+)", site) == [f"127.0.0.1:{s.port if 'center' in path.name else relay}"],
              "unexpected site listener")
        conf += site + "\n"
    (s.root / "nginx.conf").write_text(conf + "}\n")
    proc = subprocess.Popen(["/usr/sbin/nginx", "-p", str(s.root) + "/", "-e", "stderr",
                             "-c", "nginx.conf", "-g", "daemon off;"])
    try:
        for _ in range(600):
            check(proc.poll() is None and s.process.poll() is None, "test service exited")
            with closing(sqlite3.connect(s.db)) as db:
                if db.execute("SELECT count(*) FROM profile_vectors").fetchone()[0] == count:
                    break
            time.sleep(.1)
        else:
            raise TimeoutError("index backlog")
        s.http(None, path="/opa/v1/center/")
        yield SimpleNamespace(url=s.url, relay=f"wss://localhost:{relay}/opa/v1/relay", domain="localhost", nginx=proc.pid)
    finally:
        proc.terminate()
        proc.wait(timeout=10)


class User(Peer):
    def __init__(self, number, endpoints, tls):
        name = f"peer-{number}"
        client = httpx.AsyncClient(verify=tls, timeout=10, trust_env=False,
                                   limits=httpx.Limits(keepalive_expiry=60))
        super().__init__(dict.fromkeys(("username", "agent", "profile"), name), endpoints, client)
        self.duty = duty(number)
        self.ws = None

    async def call(self, method, params):
        rid = uuid4().hex
        headers = {"Authorization": "Bearer " + self.token} if self.token else {}
        packet = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        res = await self.client.post(self.url, json=packet, headers=headers)
        check(res.status_code == 200, f"{method} HTTP {res.status_code}")
        data = res.json()
        check(data["id"] == rid and data["jsonrpc"] == "2.0", "bad JSON-RPC response")
        if "error" in data:
            raise RuntimeError(method + " " + data["error"]["data"]["errorCode"])
        return data["result"]

    async def start(self, service):
        login = await self.call("CreateSession", {"username": self.username, "password": service.password})
        self.token = login["accessToken"]
        self.ws = await connect(self.relay, ssl=service.tls, proxy=None, ping_interval=None, close_timeout=2)
        self.route = self.ws.response.headers["OPA-Route"]
        await self.beat(route=self.route, publicKeys=[self.public])

    async def beat(self, **kwargs):
        method = "ReportHeartbeat"
        result = await self.call(method, self.control_params(method, **kwargs))
        self.apply_control(method, result)
        check(self.version == 1 and self.ws.state == State.OPEN, "lost binding or WSS")

    async def find(self, peer, profile=True, **criteria):
        if not criteria:
            criteria = {"filter": {"name": peer.profile if profile else peer.agent}}
        items = (await self.call("Query", {"resource": "profile" if profile else "agent", **criteria}))["items"]
        match, = [item for item in items if item["username"] == peer.username]
        return self.check_row(match, peer, profile)

    async def send(self, peer, payload, route, request=False):
        raw = encode(self.frame(peer, payload))
        result = await self.client.post("https:" + self.relay[4:] + "/" + route,
                                        content=raw, headers={"Content-Type": "application/json"})
        check(result.status_code == 201, f"relay HTTP {result.status_code}")
        text = await peer.ws.recv()
        check(text.encode() == raw, "WSS content mismatch")
        local, remote = await asyncio.gather(peer.find(peer, request), peer.find(self, not request))
        return peer.verify_delivery(self, json.loads(text), local, remote, request)

    async def close(self):
        if self.ws:
            await self.ws.close()
        await self.client.aclose()


async def dialogue(a, b, inbox, marks=None):
    selected = await a.find(b, text=b.duty)
    if marks is not None:
        marks["discovery"] = CLOCK()
    await a.find(a, filter={"agent": a.agent})
    task = {"conversation_id": "cnv_" + uuid4().hex, "task": "tsk_" + uuid4().hex}
    message = a.message(b, selected["name"], task, text=QUESTION)
    rpc = {"jsonrpc": "2.0", "id": uuid4().hex, "method": "opa.send", "params": {"message": message}}
    got, route = await a.send(b, rpc, selected["route"], request=True)
    req = got["params"]["message"]
    # Preserve accepted requests before responding. The unique key rejects duplicates.
    with inbox:
        inbox.execute("INSERT INTO accepted VALUES (?,?)", (req["id"], encode(req)))
    if marks is not None:
        marks["accepted"] = CLOCK()
    receipt = {"jsonrpc": "2.0", "id": got["id"], "result": {"type": "receipt",
               "request_message_id": req["id"], "receipt": "accepted", "task_state": "submitted"}}
    ack, _ = await b.send(a, receipt, route)
    check(ack["id"] == rpc["id"] and ack["result"]["request_message_id"] == message["id"], "bad receipt")
    if marks is not None:
        marks["receipt"] = CLOCK()
    await b.find(b)
    reply = b.message(a, b.profile, task, reply_to=req["id"], text=ANSWER)
    event = {"jsonrpc": "2.0", "method": "opa.event", "params": {
        "type": "message", "peer_seq": 1, "message": reply}}
    answer, _ = await b.send(a, event, route)
    delivered = answer["params"]["message"]
    check(delivered["reply_to"] == message["id"] and all(delivered[k] == v for k, v in task.items()),
          "reply correlation")


def cpu(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().split()
    return (int(fields[13]) + int(fields[14])) / os.sysconf("SC_CLK_TCK")


async def until(t):
    await asyncio.sleep(max(0, t - CLOCK()))


async def simulate(service, urls, args, inbox, shard, channel, run_stage):
    users, upkeep = [], []
    slots = asyncio.Semaphore(2)
    ready = asyncio.Event()

    async def warm(user):
        due = CLOCK() + STEP
        while not ready.is_set():
            try:
                await asyncio.wait_for(ready.wait(), max(0, due - CLOCK()))
            except TimeoutError:
                await user.beat()
            due += STEP

    async def join(user):
        async with slots:
            await user.start(service)
            upkeep.append(asyncio.create_task(warm(user)))

    try:
        # Keep each pair on one event loop. Their traffic still traverses Nginx.
        for pair in range(shard, args.users // 2, args.drivers):
            for i in [2 * pair, 2 * pair + 1]:
                users.append(User(i, urls, service.tls))
        async with asyncio.TaskGroup() as group:
            for user in users:
                group.create_task(join(user))
        channel.send(("ready", [(u.route, u.kid) for u in users]))
        for window in args.windows:
            start = await asyncio.to_thread(channel.recv)
            if start is None:
                return
            if not ready.is_set():
                ready.set()
                await asyncio.gather(*upkeep)
            measurements = await run_stage(users, window, args, shard, start, inbox)
            channel.send(("result", measurements))
        check(await asyncio.to_thread(channel.recv) is None, "invalid stop")
    finally:
        for task in upkeep:
            task.cancel()
        for i in range(0, len(users), 100):
            await asyncio.gather(*(u.close() for u in users[i:i+100]), return_exceptions=True)


def driver(root, password, urls, args, shard, channel, run_stage):
    tls = ssl.create_default_context(cafile=str(root / "ca"))
    service = SimpleNamespace(tls=tls, password=password)
    with channel, closing(sqlite3.connect(root / f"inbox-{shard}.sqlite")) as inbox:
        inbox.execute("PRAGMA journal_mode=WAL")
        inbox.execute("CREATE TABLE accepted(id TEXT PRIMARY KEY, message BLOB)")
        asyncio.run(simulate(service, urls, args, inbox, shard, channel, run_stage))


def measure(s, urls, args, run_stage, report):
    context = multiprocessing.get_context("spawn")
    processes, channels = [], []

    def collect(kind):
        for channel in channels:
            check(channel.poll(max(300, args.seconds + 60)), "load driver stalled")
            tag, data = channel.recv()
            check(tag == kind, "stage mismatch")
            yield data

    try:
        for shard in range(args.drivers):
            master, worker = context.Pipe()
            proc = context.Process(target=driver, args=(s.root, s.password, urls, args, shard, worker, run_stage))
            proc.start()
            worker.close()
            channels.append(master)
            processes.append(proc)
        pairs = [pair for part in collect("ready") for pair in part]
        check(len({route for route, _ in pairs}) == args.users, "duplicate WSS route")
        check(len({kid for _, kid in pairs}) == args.users, "duplicate key")
        print("ready", len(pairs), flush=True)
        for window in args.windows:
            start = CLOCK() + 1
            for channel in channels:
                channel.send(start)
            before = cpu(s.process.pid)
            results = list(collect("result"))
            success = report(s, args, window, results, cpu(s.process.pid) - before)
            if not success:
                break
        for channel in channels:
            channel.send(None)
        for proc in processes:
            proc.join(45)
            check(proc.exitcode == 0, "load driver failed")
        return success
    finally:
        for channel in channels:
            channel.close()
        for proc in processes:
            if proc.is_alive():
                proc.terminate()
                proc.join(5)
