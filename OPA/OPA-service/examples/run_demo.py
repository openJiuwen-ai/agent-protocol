"""Run local + cross-node flows using real mTLS and mocked business/E2A."""

import argparse
import asyncio
import tempfile

from opa_service.communication import Route
from .mock_e2a import MockE2AEntry, make_tool_event
from .mock_service import ALICE, BOB, CAROL, MockDirectory, MockOPAService, context_for
from .tls_fixtures import TLSFixtures


async def wait_until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


async def run(protocol, pki):
    directory = MockDirectory(pki)
    a = MockOPAService(role='alice', directory=directory, protocol=protocol)
    c = MockOPAService(role='carol', directory=directory, protocol=protocol)
    services = [a, c]
    try:
        await a.start()
        await c.start()
        print(f'[{protocol}] Alice: {a.transport.endpoint}')
        print(f'[{protocol}] Carol: {c.transport.endpoint}')
        local = await a.send(to=BOB, text='同 Gateway 请求', wait_ms=1000)
        assert local['status'] == 'answered' and not a.transport._sessions
        print('PASS: Alice -> Bob uses in-process delivery, zero network requests.')

        event = make_tool_event(to=CAROL, text='跨 Gateway 快速答复', wait_ms=1000)
        ack = await MockE2AEntry(a).handle_tool_event(context=context_for(), event=event)
        assert ack['params']['ok'] and ack['params']['result']['status'] == 'answered'
        assert ack['params']['jsonrpc_id'] == event['id']
        sent = [e for e in a.transport.events if e['event'] == 'send_request' and e['method'] == 'opa.deliver']
        assert any(e['event'] == 'send_response' and e['rpc_id'] == sent[-1]['rpc_id'] for e in c.transport.events)
        assert not a.notifications
        print('PASS: mock opa.call -> Receipt.reply on original RPC -> mock opa.call.ack.')

        c.reply_delay_s = 0.08
        slow = await a.send(to=CAROL, text='慢任务', wait_ms=1)
        assert slow['status'] == 'delivered' and 'reply' not in slow['receipt']
        await wait_until(lambda: len(a.notifications) == 1)
        await a.close_task(ALICE, slow['task'])
        print('PASS: short wait returns accepted; reverse reply arrives once; close ends task.')

        approval = await a.send(to=CAROL, text='[confirm] 等主人确认', wait_ms=1000)
        assert approval['receipt']['state']['status'] == 'waiting'
        c.confirm(approval['task']['id'])
        await wait_until(lambda: len(a.notifications) == 2)
        print('PASS: mock owner confirmation releases wait and later produces a reply.')

        a.routes[CAROL] = Route(a.node)
        moved = await a.send(to=CAROL, text='刷新过期的本地路由', wait_ms=1000)
        assert moved['status'] == 'answered' and directory.refreshes == 1
        print('PASS: not_here refresh switches local delivery to remote delivery once.')

        ref = c.add_file(b'OPA attachment fixture', a.node)
        attachment = await a.transport.get_file(route=directory.resolve(CAROL), ref=ref)
        assert attachment['size'] == 22
        print('PASS: authorized opa.file.get returns attachment metadata and content.')

        await a.stop()
        client = MockOPAService(role='alice', directory=directory, protocol=protocol, listen_enabled=False,
                                config_overrides={'poll_interval_s': 0.02})
        services.append(client)
        await client.start()
        pulled = await client.send(to=CAROL, text='纯客户端补拉', wait_ms=0)
        assert client.transport.endpoint is None
        await wait_until(lambda: len(client.notifications) == 1)
        await client.close_task(ALICE, pulled['task'])
        print('PASS: client-only node obtains slow reply through opa.task.sync, with no listener.')
    finally:
        for service in services:
            await service.stop()
    assert all(not any(service.transport.stats.values()) for service in services)
    print(f'PASS: [{protocol}] all Transport calls, handlers and pollers cleaned up.\n')


async def main(protocol):
    with tempfile.TemporaryDirectory(prefix='opa-demo-tls-') as directory:
        pki = TLSFixtures(directory)
        for binding in ('http', 'websocket') if protocol == 'both' else (protocol,):
            await run(binding, pki)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--protocol', choices=('http', 'websocket', 'both'), default='both')
    asyncio.run(main(parser.parse_args().protocol))
