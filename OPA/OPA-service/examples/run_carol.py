"""Standalone Carol fixture; listens on loopback using generated test mTLS."""

import argparse
import asyncio
from pathlib import Path
import signal

from .mock_service import MockDirectory, MockOPAService
from .tls_fixtures import TLSFixtures


async def run(args):
    directory = MockDirectory(TLSFixtures(args.tls_dir))
    service = MockOPAService(role='carol', directory=directory, protocol=args.protocol, port=args.port)
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stopped.set)
    try:
        await service.start()
        print(f'Carol Gateway listening: {service.transport.endpoint}', flush=True)
        await stopped.wait()
    finally:
        await service.stop()
        print('Carol OPATransport stopped.', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--protocol', choices=('http', 'websocket'), default='http')
    parser.add_argument('--port', type=int, default=8872)
    parser.add_argument('--tls-dir', default=str(Path(__file__).resolve().parents[1] / '.demo-tls'))
    asyncio.run(run(parser.parse_args()))
