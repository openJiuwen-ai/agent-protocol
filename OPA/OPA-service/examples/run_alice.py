"""Independent Alice process; use the same local test PKI as run_carol."""

import argparse
import asyncio
import json
from pathlib import Path

from opa_service.communication import Route
from .mock_e2a import MockE2AEntry, make_tool_event
from .mock_service import CAROL, MockDirectory, MockOPAService, context_for
from .tls_fixtures import TLSFixtures


async def run(args):
    pki = TLSFixtures(args.tls_dir)
    directory = MockDirectory(pki)
    service = MockOPAService(role='alice', directory=directory, protocol=args.protocol)
    scheme = 'https' if args.protocol == 'http' else 'wss'
    directory.routes[CAROL] = Route('gateway-carol', args.carol_url or f'{scheme}://127.0.0.1:8872/opa/peer',
                                     pki.fingerprints['gateway-carol'])
    try:
        await service.start()
        print(f'Alice Gateway listening: {service.transport.endpoint}', flush=True)
        event = make_tool_event(to=CAROL, text=args.text)
        ack = await MockE2AEntry(service).handle_tool_event(context=context_for(), event=event)
        print(json.dumps(ack, ensure_ascii=False, indent=2))
        if not ack['params']['ok'] or ack['params']['result']['status'] != 'answered':
            raise SystemExit(1)
    finally:
        await service.stop()
        print('Alice OPATransport stopped.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--protocol', choices=('http', 'websocket'), default='http')
    parser.add_argument('--carol-url')
    parser.add_argument('--tls-dir', default=str(Path(__file__).resolve().parents[1] / '.demo-tls'))
    parser.add_argument('--text', default='请确认明天下午是否有空。')
    asyncio.run(run(parser.parse_args()))
