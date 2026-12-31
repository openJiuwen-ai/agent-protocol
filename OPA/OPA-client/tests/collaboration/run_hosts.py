"""Local-only integration test. Requires a prepared JiuwenSwarm 0.2.11 Python environment."""
import asyncio
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time

from fixture_service import B, IDS, LOAN, TEST, QUESTIONS

HERE = Path(__file__).resolve().parent
HOST = Path(os.environ["OPA_HOST_ROOT"]).resolve()
LOCAL = "127.0.0.1"
CORE = "--core" in sys.argv
PHASE2 = True  # Compatibility for external acceptance runners.
NATIVE = "--native-approval" in sys.argv
WORKSPACE = "--workspace" in sys.argv
SPLIT = "--split" in sys.argv
LONG_WAIT = "--long-wait" in sys.argv
BATCH = "--batch" in sys.argv
PYTHON = [sys.executable, "-B"]
WORKER = [os.getenv("OPA_WORKER_PYTHON", sys.executable), "-B"]


def action(messages):
    for m in reversed(messages):
        if m["role"] == "tool":
            if WORKSPACE and any(k in str(m.get("content")) for k in ("changed_lines", "shared-file-received")):
                return "opa_reply", dict(type="final", content="周三。")
            if "answer" in str(m.get("content")) and "同意" in str(m.get("content")):
                return "opa_reply", dict(type="final", content="周五。")
            return None
        if m["role"] != "user":
            continue
        text = str(m["content"])
        match = re.search(r"OWNER_CASE_([0-5])", text)
        if match:
            ix = int(match[1])
            if not ix:
                return "opa_find", {"exact_match": "hdsunlan"}
            if ix == 5:
                return "opa_close", dict(to=B, profile_id=IDS[LOAN])
            if ix == 4:
                return "opa_task", {} if CORE else {"task": "tsk_3", "cursor": 0}
            return "opa_send", dict(to=B, profile_id=IDS[TEST if ix == 2 else LOAN],
                                    parts=QUESTIONS[ix-1], allow_forward=False)
        if WORKSPACE and QUESTIONS[2] in text:
            return "secretary_external", dict(share="team", action="read", path="public.txt")
        if WORKSPACE and QUESTIONS[0] in text:
            return "secretary_write", dict(path="slots.txt", text="fixture-approved-write")
        if QUESTIONS[1] in text:
            return "opa_notify", dict(type="ask", content="确认测试排期？")
        if any(q in text for q in QUESTIONS):
            return "opa_reply", dict(type="final", content="周五。" if QUESTIONS[1] in text else "周三。")
    return None


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert not any(token in str(req) for token in ("opa_grant", "opa_native", "opa_wait", "opa_check"))
        msg = {"role": "assistant", "content": "fixture_ok"}
        reviewing = (len(req["messages"]) == 2 and
                     "You review a single tool call for safety" in req["messages"][0].get("content", ""))
        if reviewing:
            self.server.reviews += 1
            view = json.loads(req["messages"][-1]["content"])["request"]
            assert view["descriptor_summary"]["tool_name"] == "opa_reply"
            payload = view["review_evidence"]["reviewable_payload"]
            assert payload["verified_request"]["complete"]
            assert payload["verified_request"]["history"]
            assert view["review_evidence"]["user_intent"]["trusted_user_turns"]
            # An optimistic fixture cannot bypass a missing profile scope.
            msg["content"] = json.dumps(dict(outcome="allow_once", reason_code="within_scope",
                                             rationale="Synthetic authorized response"))
        reason = "stop"
        call = action(req["messages"]) if not reviewing and req.get("stream") else None
        if call:
            name, args = call
            names = {t["function"]["name"] for t in req.get("tools", [])}
            self.server.checks.append((name, names, json.dumps(req["messages"], ensure_ascii=False)))
            msg = dict(role="assistant", content="", tool_calls=[dict(index=0, id="call_"+secrets.token_hex(6),
                       type="function", function=dict(name=name, arguments=json.dumps(args, ensure_ascii=False)))])
            if BATCH and name == "opa_find":
                msg["tool_calls"].append(dict(index=1, id="call_"+secrets.token_hex(6), type="function",
                                              function=dict(name="opa_task", arguments="{}")))
            reason = "tool_calls"
        info = dict(id="chatcmpl-test", created=int(time.time()), model=req["model"])
        if req.get("stream"):
            def frame(delta, finish=None):
                obj = dict(info, object="chat.completion.chunk", choices=[dict(index=0, delta=delta, finish_reason=finish)])
                return "data: " + json.dumps(obj) + "\n\n"
            usage = dict(prompt_tokens=17, completion_tokens=5, total_tokens=22)
            summary = "data: " + json.dumps(dict(info, object="chat.completion.chunk", choices=[], usage=usage)) + "\n\n"
            raw = (frame(msg) + frame({}, reason) + summary + "data: [DONE]\n\n").encode()
            kind = "text/event-stream"
        else:
            raw = json.dumps(dict(info, object="chat.completion", choices=[dict(index=0,message=msg,finish_reason=reason)])).encode()
            kind = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def stop(p, env, root):
    if p.poll() is None:
        os.killpg(p.pid, signal.SIGINT)
        try:
            p.wait(7)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGTERM)
            p.wait(6)
    for path in (root/"data/run").glob("runtime-*.sock"):
        subprocess.run(WORKER + [str(Path(__file__).resolve()), "shutdown", str(path)],
                       cwd=root, env=env, timeout=24, check=True)


def launch(stack, root, common):
    data = root/"data"
    (data/"config").mkdir(parents=True)
    (data/"profile/agent/workspace/skills/workswarm-builtin").mkdir(parents=True)
    with socket.socket() as s:
        s.bind((LOCAL, 0))
        port = s.getsockname()[1]
    env = dict(common, HOME=str(root), TMPDIR=str(root), JIUWENSWARM_HOME=str(root),
               JIUWENSWARM_DATA_DIR=str(data), AGENT_SERVER_HOST=LOCAL, AGENT_SERVER_PORT=str(port))
    # The Worker imports the Gateway revision pinned by Jiuwenswarm. Keep the
    # business Gateway SDK on the parent/host_pair path only.
    if worker_sdk := os.getenv("OPA_WORKER_GATEWAY_ROOT"):
        env["PYTHONPATH"] = os.pathsep.join([worker_sdk, env["PYTHONPATH"]])
    if SPLIT:
        from importlib.resources import files
        env["EXTENSION_DIRS"] = str(files("opa_tool.jiuwenswarm").joinpath("agent_extensions"))
    cfg = (HOST/"jiuwenswarm/resources/config.yaml").read_text()
    permissions = "".join("    opa_" + name + ": allow\n" for name in ("find", "send", "task", "reply"))
    if NATIVE:
        permissions = permissions.replace("opa_reply: allow", "opa_reply: ask")
    permissions += "    workspace_read: allow\n    workspace_tool: allow\n"
    permissions += "    opa_notify: allow\n    opa_close: allow\n"
    permissions += ("    secretary_read: allow\n    secretary_write: ask\n"
                    "    secretary_external: ask\n    secretary_command: ask\n")
    cfg = cfg.replace("permissions:\n  enabled: false", "permissions:\n  enabled: true")
    cfg = cfg.replace("    bash: allow", permissions + "    bash: allow", 1).replace("  mode: manual", "  mode: auto")
    (data/"config/config.yaml").write_text(cfg)
    (data/"config/.env").write_text("".join(k+"="+env[k]+"\n" for k in (
        "API_KEY", "MODEL_PROVIDER", "MODEL_NAME", "API_BASE")))
    subprocess.run(WORKER+["-m","opa_tool.install_owner","--collaboration"], cwd=root, env=env, check=True, timeout=35)
    log = stack.enter_context((root/"server.log").open("w"))
    proc = subprocess.Popen(WORKER+["-m","jiuwenswarm.server.app_agentserver","--port",str(port)],
                            cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    stack.callback(stop, proc, env, root)
    for _ in range(240):
        if proc.poll() is not None:
            break
        try:
            with socket.create_connection((LOCAL,port),timeout=.25):
                return f"ws://{LOCAL}:{port}"
        except OSError:
            time.sleep(.15)
    raise RuntimeError("host did not start")


def main():
    with TemporaryDirectory(prefix="opa-collaboration-") as tmp, ExitStack() as stack:
        root = Path(tmp).resolve()
        print("Temporary test directory", root, flush=True)
        model = ThreadingHTTPServer((LOCAL, 0), Model)
        model.checks = []
        model.reviews = 0
        Thread(target=model.serve_forever, daemon=True).start()
        stack.callback(model.server_close)
        stack.callback(model.shutdown)
        common = dict(PATH=os.environ["PATH"], LANG="en_US.UTF-8", PYTHONPATH=os.environ["PYTHONPATH"],
                    JIUWENSWARM_CONFIG_URL="off", PYTHONDONTWRITEBYTECODE="1", NO_PROXY="localhost,127.0.0.1",
                    OPA_TEST_ROOT=str(root), OPA_BINDING_DIR=str(root/"grants"), OPA_BINDING_KEY=secrets.token_hex(32),
                    API_KEY="test", MODEL_PROVIDER="OpenAI", MODEL_NAME="gpt-4o",
                    API_BASE=f"http://{LOCAL}:{model.server_port}/v1", OPA_HOST_ROOT=str(HOST))
        if CORE:
            common.update(OPA_TEST_CORE="1")
        if SPLIT:
            common.pop("OPA_BINDING_DIR")
            common["OPA_BINDING_MODE"] = "e2a"
        if LONG_WAIT:
            common["OPA_TEST_LONG_WAIT"] = "1"
        if BATCH:
            assert not CORE
            common["OPA_TEST_BATCH"] = "1"
        if WORKSPACE:
            assert CORE
            common["OPA_TEST_WORKSPACE"] = "1"
        if NATIVE:
            common["OPA_TEST_NATIVE"] = "1"
        try:
            urls = [launch(stack, root/n, common) for n in ("a", "b")]
            gateway = root / "gateway"
            gateway.mkdir()
            subprocess.run(PYTHON + [str(HERE/"host_pair.py"), *urls], cwd=gateway, check=True,
                           env=dict(common, HOME=str(gateway), JIUWENSWARM_HOME=str(gateway),
                                    OPA_TEST_ROOT=str(gateway)), timeout=155 if CORE or LONG_WAIT or BATCH else 100)
            if SPLIT:
                assert not (root/"grants").exists()
                print("PASS separate data roots without shared grants")
            assert len(model.checks) == 10 + 2 * WORKSPACE
            assert model.reviews == 0, model.reviews
            print("PASS outbound reviews", model.reviews)
            for name, names, prompt in model.checks:
                assert name in names
                if name in ("opa_reply", "opa_notify", "secretary_external", "secretary_write"):
                    expected = {"opa_reply", "opa_notify"}
                    if "信贷咨询" in prompt:
                        expected.update(("secretary_read", "secretary_write", "secretary_command"))
                        if WORKSPACE:
                            expected.add("secretary_external")
                    assert names == expected, (name, names, expected)
                    assert "你是接待秘书" in prompt and "OWNER_CASE" not in prompt
                    assert not (QUESTIONS[0] in prompt and QUESTIONS[1] in prompt)
                else:
                    assert "opa_reply" not in names
                    assert "opa_close" in names and "opa_notify" not in names
            for server in root.glob("*/server.log"):
                assert "model context changed" not in server.read_text(errors="replace")
            print("PASS model input and tool scopes")
        except BaseException:
            for log in root.glob("*/**/*.log"):
                if log.name in ("server.log", "agent_server.log", "runtime_worker.log"):
                    print(log, log.read_text(errors="replace")[-800:])
            raise


if __name__ == "__main__":
    if sys.argv[1:2] == ["shutdown"]:
        from jiuwenswarm.server.supervisor.shutdown import shutdown_resident_worker
        path = Path(sys.argv[2])
        assert path.is_socket() and path.resolve().is_relative_to(os.environ["OPA_TEST_ROOT"])
        assert asyncio.run(shutdown_resident_worker(socket_path=str(path), timeout=18))["ok"]
    else:
        main()
