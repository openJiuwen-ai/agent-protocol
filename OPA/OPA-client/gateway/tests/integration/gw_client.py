# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
"""Mock upstream client: send chat.send through the /tui route and print events."""

import asyncio
import json
import sys

from websockets.legacy.client import connect


async def main() -> None:
    async with connect(sys.argv[1], open_timeout=10) as ws:
        await ws.send(
            json.dumps(
                {
                    "type": "req",
                    "id": "req-chat",
                    "method": "chat.send",
                    "params": {"session_id": "sess_test", "content": "Find Bob", "mode": "agent"},
                }
            )
        )
        async with asyncio.timeout(35):
            while True:
                frame = json.loads(await ws.recv())
                print("RECV", json.dumps(frame, ensure_ascii=False)[:400], flush=True)
                if frame.get("type") == "res" and frame.get("id") == "req-chat" and not frame.get("ok"):
                    raise RuntimeError("Gateway rejected the smoke request")
                if frame.get("event") == "chat.error":
                    raise RuntimeError("Gateway reported an error for the smoke request")
                if frame.get("event") == "chat.final":
                    payload = frame.get("payload", {})
                    if payload.get("session_id") == "sess_test" and payload.get("content") == "Hello Alice":
                        return


asyncio.run(main())
