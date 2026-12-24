"""ReliableRouter 把 thinking 签名和 redacted 块交回调用方。

Anthropic 适配器已经把 reasoning_signature / thinking_blocks 写进
OpenAI 格式 dict。类型化 invoke()/stream() 必须原样抄出，否则下一轮
transform_request 找不到签名和 redacted data。
"""
import json

import httpx
import pytest
from httpx import MockTransport, Request, Response

from intelli_router import AssistantMessage, AssistantMessageChunk, ReliableRouter
from intelli_router.core.deployment import Deployment
from intelli_router.provider.anthropic_provider import AnthropicProviderAdapter


class RequestCapture:
    """Captures all requests made through MockTransport."""

    def __init__(self):
        self.requests = []

    def handler(self, request: Request) -> Response:
        self.requests.append(request)
        return self._respond(request)

    def _respond(self, request: Request) -> Response:
        raise NotImplementedError


def _attach(router, capture: RequestCapture) -> None:
    client = httpx.AsyncClient(
        transport=MockTransport(capture.handler),
        timeout=httpx.Timeout(5.0),
    )
    router._clients = {True: client, False: client}
    router._client = client


def _sse(events) -> RequestCapture:
    capture = RequestCapture()
    body = "\n".join("data: " + json.dumps(event) for event in events)

    def respond(_request):
        return Response(200, content=body)

    capture._respond = respond
    return capture


def _anthropic_deployment() -> Deployment:
    return Deployment(
        id="anthropic-1",
        model_name="claude-3-opus",
        api_key="sk-ant-test",
        api_base="https://api.anthropic.com",
        provider="anthropic",
    )


def _openai_deployment() -> Deployment:
    return Deployment(
        id="openai-1",
        model_name="gpt-4o-mini",
        api_key="sk-test",
        api_base="http://test",
        provider="openai",
    )


def _finish(output_tokens=1):
    return {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn"},
        "usage": {"output_tokens": output_tokens},
    }


async def _collect_stream(dep: Deployment, events):
    capture = _sse(events)
    router = ReliableRouter(deployments=[dep])
    _attach(router, capture)
    chunks = []
    async for chunk in router.stream(messages=[{"role": "user", "content": "hi"}]):
        chunks.append(chunk)
    await router.close()
    return chunks


def _accumulate(chunks):
    accumulated = None
    for chunk in chunks:
        accumulated = chunk if accumulated is None else accumulated + chunk
    message = {"role": "assistant", "content": accumulated.content or ""}
    if accumulated.reasoning_content:
        message["reasoning_content"] = accumulated.reasoning_content
    if accumulated.reasoning_signature:
        message["reasoning_signature"] = accumulated.reasoning_signature
    if accumulated.thinking_blocks:
        message["thinking_blocks"] = accumulated.thinking_blocks
    return message


class TestReliableRouterThinkingPassthrough:
    """经路由器的类型化入口后，签名和 redacted data 仍能回放。"""

    @pytest.mark.asyncio
    async def test_invoke_copies_reasoning_signature_and_thinking_blocks(self):
        """统一格式 dict 上的两个字段经 _response_to_message 留在 AssistantMessage。"""
        thinking_blocks = [
            {"type": "thinking", "thinking": "step by step", "signature": "sig_abc"},
            {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
        ]
        capture = RequestCapture()

        def respond(_request):
            return Response(200, json={
                "id": "chatcmpl-think",
                "model": "gpt-4o-mini",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "Answer",
                        "reasoning_content": "step by step",
                        "reasoning_signature": "sig_abc",
                        "thinking_blocks": thinking_blocks,
                    },
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
            })

        capture._respond = respond
        router = ReliableRouter(deployments=[_openai_deployment()])
        _attach(router, capture)
        result = await router.invoke(messages=[{"role": "user", "content": "hi"}])
        await router.close()

        assert isinstance(result, AssistantMessage)
        assert result.content == "Answer"
        assert result.reasoning_content == "step by step"
        assert result.reasoning_signature == "sig_abc"
        assert result.thinking_blocks == thinking_blocks

    @pytest.mark.asyncio
    async def test_invoke_anthropic_keeps_signed_and_redacted_blocks(self):
        """适配器填好的 thinking_blocks 不能在 invoke 转类型时丢掉。"""
        capture = RequestCapture()

        def respond(_request):
            return Response(200, json={
                "id": "msg_think",
                "content": [
                    {"type": "thinking", "thinking": "step by step", "signature": "sig_abc"},
                    {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
                    {"type": "text", "text": "Answer"},
                ],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 3, "output_tokens": 4},
            })

        capture._respond = respond
        router = ReliableRouter(deployments=[_anthropic_deployment()])
        _attach(router, capture)
        result = await router.invoke(messages=[{"role": "user", "content": "hi"}])
        await router.close()

        assert result.reasoning_content == "step by step"
        assert result.thinking_blocks == [
            {"type": "thinking", "thinking": "step by step", "signature": "sig_abc"},
            {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
        ]

    @pytest.mark.asyncio
    async def test_stream_keeps_signature_only_chunk(self):
        """只有 signature_delta 的片段不再被空 chunk 过滤丢掉。"""
        chunks = await _collect_stream(_anthropic_deployment(), [
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "sig_only"},
            },
            _finish(),
        ])

        signature_chunks = [chunk for chunk in chunks if chunk.reasoning_signature]
        assert len(signature_chunks) == 1
        chunk = signature_chunks[0]
        assert isinstance(chunk, AssistantMessageChunk)
        assert chunk.reasoning_signature == "sig_only"
        assert chunk.thinking_blocks == [
            {"type": "thinking", "thinking": "", "signature": "sig_only", "index": 0},
        ]

    @pytest.mark.asyncio
    async def test_stream_keeps_redacted_only_chunk(self):
        """只有 redacted_thinking 的片段不再被空 chunk 过滤丢掉。"""
        chunks = await _collect_stream(_anthropic_deployment(), [
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
            },
            _finish(),
        ])

        redacted = [
            block
            for chunk in chunks
            for block in (chunk.thinking_blocks or [])
            if block.get("type") == "redacted_thinking"
        ]
        assert redacted == [
            {"type": "redacted_thinking", "data": "REDACTED_BLOB", "index": 1},
        ]

    @pytest.mark.asyncio
    async def test_stream_replay_keeps_signed_blocks_in_arrival_order(self):
        """流式输出累加后再交给 transform_request，签名块按到达顺序回放。"""
        chunks = await _collect_stream(_anthropic_deployment(), [
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "thinking_delta", "thinking": "alpha"},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "thinking_delta", "thinking": "-one"},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "signature_delta", "signature": "sig_alpha"},
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "thinking_delta", "thinking": "beta"},
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "signature_delta", "signature": "sig_beta"},
            },
            {
                "type": "content_block_delta",
                "index": 3,
                "delta": {"type": "text_delta", "text": "Answer"},
            },
            _finish(output_tokens=6),
        ])

        adapter = AnthropicProviderAdapter()
        body = adapter.transform_request(
            model="claude-3-opus",
            messages=[
                {"role": "user", "content": "Question"},
                _accumulate(chunks),
            ],
            deployment=_anthropic_deployment(),
        )
        assert body["messages"][1]["content"] == [
            {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
            {"type": "thinking", "thinking": "alpha-one", "signature": "sig_alpha"},
            {"type": "thinking", "thinking": "beta", "signature": "sig_beta"},
            {"type": "text", "text": "Answer"},
        ]
