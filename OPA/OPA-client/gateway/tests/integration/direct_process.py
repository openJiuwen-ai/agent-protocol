"""A real extension host, with only the agent execution replaced by a gated reply."""
import asyncio
from dataclasses import replace
import json
import logging
import os
from pathlib import Path
import sys


async def main():
    output, sys.stdout = sys.stdout, sys.stderr
    import agent_gateway
    from agent_gateway.extensions.manager import ExtensionManager
    from agent_gateway.extensions.registry import ExtensionRegistry
    from opa_service import Context

    assert Path(agent_gateway.__file__).resolve().parents[1] == Path(os.environ["OPA_GATEWAY_ROOT"]).resolve()
    registry = ExtensionRegistry.create_instance(None, {}, logging.getLogger(), callback_framework_factory=lambda: None)
    manager = ExtensionManager(registry)
    gate = asyncio.Event()
    executions = []
    outbound = None
    target = sys.argv[1]

    def respond(value):
        print("RESULT " + json.dumps(value), file=output, flush=True)

    try:
        await manager.load_all_extensions()
        service = registry.get_application_plugin("opa").service
        port = service.transport.port
        agent, = service.center.accounts.values()
        login = dict(type="login", credentials=dict(username=agent.split("/")[0], password="test-only"))
        await service.dispatch(login, Context("login", connection="web"))
        await service.dispatch(dict(type="ready"), Context("gateway", agent, "e2a"))

        async def reply(ctx, message):
            executions.append(ctx.request_id)
            await gate.wait()
            await service.dispatch(dict(type="tool", tool="opa_reply", arguments={"content": "answer"}),
                                   replace(ctx, call="reply-" + ctx.request_id))

        service.host.run = reply
        service.host.authorize = lambda ctx, recipient, content: recipient == target

        def status():
            assert not any(k in sys.modules for k in ("gateway_peer.nchan", "agent_gateway.peer.nchan"))
            return dict(pid=os.getpid(), route=service.center.route, identity=port.actor(agent).subject,
                        links={k: x.generation for k, x in port.links.links.items() if x.live},
                        denied=sorted(port.links.driver.rejected), counts=port.counts, pending=len(port.pending.items), rejected=port.rejected,
                        executions=executions, tasks=[r["state"] for r in service.db.rows("out")])

        respond(status())
        while line := await asyncio.to_thread(sys.stdin.buffer.readline):
            data = json.loads(line)
            op = data["op"]
            if op == "status":
                respond(status())
            elif op == "ping":
                address = data.get("agent", target)
                card = await service.center.resolve(agent, address, False)
                respond((await service.transport.ping(card, agent))["node"])
            elif op == "opa_send":
                args = dict(to=target, profile_id="work", parts="hello")
                outbound = asyncio.create_task(service.dispatch(
                    dict(type="tool", tool="opa_send", arguments=args),
                    Context("e2a", agent, "e2a", "chat", "owner", "send")))
                respond(True)
            elif op == "check_frame_rejection":
                write = port.links.driver.write

                async def probe(socket, body):
                    port.links.driver.write = write
                    invalid = json.loads(body)
                    sig = invalid["sig"]["value"]
                    invalid["sig"]["value"] = ("A" if sig[0] != "A" else "B") + sig[1:]
                    await write(socket, json.dumps(invalid).encode())
                    await write(socket, body)
                    await write(socket, body)

                port.links.driver.write = probe
                respond(True)
            elif op == "lose_next_event":
                write = port.links.driver.write

                async def drop(socket, body):
                    if json.loads(body)["payload"].get("method") == "opa.event":
                        port.links.driver.write = write
                        return
                    await write(socket, body)

                port.links.driver.write = drop
                respond(True)
            elif op == "sync":
                task, = service.db.rows("out")
                respond(await service.dispatch(
                    dict(type="tool", tool="opa_task", arguments=dict(task=task["task"])),
                    Context("e2a", agent, "e2a", "chat", "owner", "query")))
            elif op == "release":
                gate.set()
                respond(True)
            elif op == "result":
                respond(await outbound)
            elif op == "disconnect":
                await port.links.links[data["node"]].socket.close()
                respond(True)
            else:
                raise ValueError(op)
    finally:
        if outbound is not None:
            outbound.cancel()
            await asyncio.gather(outbound, return_exceptions=True)
        await manager.shutdown_all_extensions()
        await registry.aclose()


if __name__ == "__main__":
    asyncio.run(main())
