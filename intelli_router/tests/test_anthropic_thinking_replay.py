"""Anthropic extended thinking must round-trip with its signature.

Messages API 拒绝缺少 signature / redacted data 的后续轮次。
"""
from intelli_router.core.deployment import Deployment
from intelli_router.provider.anthropic_provider import AnthropicProviderAdapter


class TestAnthropicThinkingReplay:
    """Messages API 拒绝缺少 signature / redacted data 的后续轮次。"""

    def setup_method(self):
        self.adapter = AnthropicProviderAdapter()
        self.dep = Deployment(
            id="test-anthropic",
            model_name="claude-3-opus",
            api_key="sk-ant-test",
            api_base="https://api.anthropic.com",
            provider="anthropic",
        )

    def _assistant_blocks(self, message):
        body = self.adapter.transform_request(
            model="claude-3-opus",
            messages=[{"role": "user", "content": "Question"}, message],
            deployment=self.dep,
        )
        assert [item["role"] for item in body["messages"]] == ["user", "assistant"]
        return body["messages"][1]["content"]

    def test_response_keeps_thinking_signature_and_redacted_data(self):
        raw = {
            "id": "msg_think",
            "content": [
                {"type": "thinking", "thinking": "step by step", "signature": "sig_abc"},
                {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
                {"type": "text", "text": "Answer"},
                {"type": "tool_use", "id": "tu_1", "name": "lookup", "input": {"q": "x"}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 3, "output_tokens": 4},
        }
        result = self.adapter.transform_response(raw, "claude-3-opus", self.dep)
        message = result["choices"][0]["message"]
        assert message["content"] == "Answer"
        assert message["reasoning_content"] == "step by step"
        assert message["thinking_blocks"] == [
            {"type": "thinking", "thinking": "step by step", "signature": "sig_abc"},
            {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
        ]
        assert message["tool_calls"][0]["id"] == "tu_1"

    def test_response_message_round_trips_thinking_before_text_and_tools(self):
        raw = {
            "id": "msg_think",
            "content": [
                {"type": "thinking", "thinking": "step by step", "signature": "sig_abc"},
                {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
                {"type": "text", "text": "Answer"},
                {"type": "tool_use", "id": "tu_1", "name": "lookup", "input": {"q": "x"}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 3, "output_tokens": 4},
        }
        message = self.adapter.transform_response(
            raw, "claude-3-opus", self.dep
        )["choices"][0]["message"]

        blocks = self._assistant_blocks(message)
        assert blocks == [
            {"type": "thinking", "thinking": "step by step", "signature": "sig_abc"},
            {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
            {"type": "text", "text": "Answer"},
            {
                "type": "tool_use",
                "id": "tu_1",
                "name": "lookup",
                "input": {"q": "x"},
            },
        ]

    def test_multiple_thinking_blocks_keep_their_own_signatures(self):
        message = {
            "role": "assistant",
            "content": "Done",
            "reasoning_content": "abcd",
            "reasoning_signature": "SHOULD_NOT_OVERWRITE",
            "thinking_blocks": [
                {"type": "thinking", "thinking": "ab", "signature": "s1"},
                {"type": "thinking", "thinking": "cd", "signature": "s2"},
            ],
        }
        blocks = self._assistant_blocks(message)
        assert blocks[:2] == [
            {"type": "thinking", "thinking": "ab", "signature": "s1"},
            {"type": "thinking", "thinking": "cd", "signature": "s2"},
        ]
        assert blocks[2] == {"type": "text", "text": "Done"}

    def test_reasoning_text_and_signature_fill_one_thinking_block_without_mutating_caller(self):
        text_block = {"type": "thinking", "thinking": "", "signature": "sig_on_block"}
        unsigned_block = {"type": "thinking", "thinking": "already written"}
        text_message = {
            "role": "assistant",
            "content": "Answer",
            "reasoning_content": "assembled thought",
            "thinking_blocks": [text_block],
        }
        unsigned_message = {
            "role": "assistant",
            "content": "Answer",
            "reasoning_signature": "sig_from_delta",
            "thinking_blocks": [unsigned_block],
        }

        assert self._assistant_blocks(text_message)[0] == {
            "type": "thinking",
            "thinking": "assembled thought",
            "signature": "sig_on_block",
        }
        assert self._assistant_blocks(unsigned_message)[0] == {
            "type": "thinking",
            "thinking": "already written",
            "signature": "sig_from_delta",
        }
        signed_message = {
            "role": "assistant",
            "content": "Answer",
            "reasoning_content": "SHOULD_NOT_OVERWRITE",
            "reasoning_signature": "SHOULD_NOT_OVERWRITE",
            "thinking_blocks": [
                {"type": "thinking", "thinking": "kept", "signature": "sig_kept"}
            ],
        }
        assert self._assistant_blocks(signed_message)[0] == {
            "type": "thinking",
            "thinking": "kept",
            "signature": "sig_kept",
        }
        assert text_block == {"type": "thinking", "thinking": "", "signature": "sig_on_block"}
        assert unsigned_block == {"type": "thinking", "thinking": "already written"}

    def _assert_no_unsigned_thinking(self, blocks):
        assert not any(
            block.get("type") == "thinking"
            and not (isinstance(block.get("signature"), str) and block["signature"])
            for block in blocks
        )

    def test_partial_unsigned_thinking_blocks_replay_signed_only(self):
        """多块里只有部分缺签名、且没有消息级签名时，只回放有签名的块。"""
        signed_first = {"type": "thinking", "thinking": "one", "signature": "s1"}
        unsigned = {"type": "thinking", "thinking": "gap"}
        redacted = {"type": "redacted_thinking", "data": "BLOB"}
        signed_last = {"type": "thinking", "thinking": "three", "signature": "s3"}
        original = [signed_first, unsigned, redacted, signed_last]
        message = {
            "role": "assistant",
            "content": "Answer",
            "reasoning_content": "one gap three",
            "thinking_blocks": original,
        }

        blocks = self._assistant_blocks(message)

        assert blocks == [
            {"type": "thinking", "thinking": "one", "signature": "s1"},
            {"type": "redacted_thinking", "data": "BLOB"},
            {"type": "thinking", "thinking": "three", "signature": "s3"},
            {"type": "text", "text": "Answer"},
        ]
        self._assert_no_unsigned_thinking(blocks)
        assert message["thinking_blocks"] is original
        assert original == [
            {"type": "thinking", "thinking": "one", "signature": "s1"},
            {"type": "thinking", "thinking": "gap"},
            {"type": "redacted_thinking", "data": "BLOB"},
            {"type": "thinking", "thinking": "three", "signature": "s3"},
        ]

    def test_all_unsigned_thinking_blocks_are_not_replayed(self):
        """多块全部缺签名时不回放 thinking；redacted 仍按 data 保留。"""
        first = {"type": "thinking", "thinking": "one"}
        redacted = {"type": "redacted_thinking", "data": "BLOB"}
        second = {"type": "thinking", "thinking": "two", "signature": ""}
        original = [first, redacted, second]
        message = {
            "role": "assistant",
            "content": "Answer",
            "reasoning_content": "one two",
            "thinking_blocks": original,
        }

        blocks = self._assistant_blocks(message)

        assert blocks == [
            {"type": "redacted_thinking", "data": "BLOB"},
            {"type": "text", "text": "Answer"},
        ]
        self._assert_no_unsigned_thinking(blocks)
        assert message["thinking_blocks"] is original
        assert first == {"type": "thinking", "thinking": "one"}
        assert second == {"type": "thinking", "thinking": "two", "signature": ""}

    def test_single_unsigned_block_uses_message_signature(self):
        """单块缺签名时，消息级 reasoning_signature 仍可补齐后回放。"""
        block = {"type": "thinking", "thinking": "already written"}
        message = {
            "role": "assistant",
            "content": "Answer",
            "reasoning_signature": "sig_from_message",
            "thinking_blocks": [block],
        }

        blocks = self._assistant_blocks(message)

        assert blocks[0] == {
            "type": "thinking",
            "thinking": "already written",
            "signature": "sig_from_message",
        }
        self._assert_no_unsigned_thinking(blocks)
        assert block == {"type": "thinking", "thinking": "already written"}

    def test_reasoning_signature_alone_builds_one_thinking_block(self):
        message = {
            "role": "assistant",
            "content": "Answer",
            "reasoning_content": "assembled thought",
            "reasoning_signature": "sig_from_delta",
        }
        blocks = self._assistant_blocks(message)
        assert blocks == [
            {
                "type": "thinking",
                "thinking": "assembled thought",
                "signature": "sig_from_delta",
            },
            {"type": "text", "text": "Answer"},
        ]

    def test_reasoning_content_without_signature_is_not_sent_as_thinking(self):
        message = {
            "role": "assistant",
            "content": "Answer",
            "reasoning_content": "chain from another provider",
        }
        blocks = self._assistant_blocks(message)
        assert blocks == [{"type": "text", "text": "Answer"}]

    def test_invalid_thinking_blocks_are_skipped(self):
        message = {
            "role": "assistant",
            "content": "Answer",
            "thinking_blocks": [
                "nope",
                {"type": "text", "text": "not thinking"},
                {"type": "redacted_thinking", "data": ""},
                {"type": "redacted_thinking"},
                {"type": "thinking", "thinking": "", "signature": ""},
                {"type": "thinking", "thinking": "kept", "signature": "s"},
                {"type": "redacted_thinking", "data": "blob"},
            ],
        }
        blocks = self._assistant_blocks(message)
        assert blocks == [
            {"type": "thinking", "thinking": "kept", "signature": "s"},
            {"type": "redacted_thinking", "data": "blob"},
            {"type": "text", "text": "Answer"},
        ]

    def test_signature_delta_is_exposed(self):
        chunk = {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "sig_abc"},
        }
        result = self.adapter.transform_stream_chunk(chunk, "claude-3-opus", self.dep)
        assert result is not None
        assert result["choices"][0]["delta"]["reasoning_signature"] == "sig_abc"
        assert result["choices"][0]["delta"]["thinking_blocks"] == [
            {"type": "thinking", "thinking": "", "signature": "sig_abc", "index": 0},
        ]
        assert result["provider_content"] is chunk

    def test_empty_signature_delta_is_skipped(self):
        for signature in ("", None, 12):
            chunk = {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": signature},
            }
            assert self.adapter.transform_stream_chunk(
                chunk, "claude-3-opus", self.dep
            ) is None

    def test_redacted_thinking_start_is_exposed(self):
        chunk = {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
        }
        result = self.adapter.transform_stream_chunk(chunk, "claude-3-opus", self.dep)
        assert result is not None
        assert result["choices"][0]["delta"]["thinking_blocks"] == [
            {"type": "redacted_thinking", "data": "REDACTED_BLOB", "index": 1},
        ]
        assert result["provider_content"] is chunk

    def test_redacted_thinking_start_without_data_is_skipped(self):
        chunk = {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "redacted_thinking", "data": ""},
        }
        assert self.adapter.transform_stream_chunk(chunk, "claude-3-opus", self.dep) is None

    def _accumulate_stream(self, events):
        """按调用方常见方式拼流：文本拼接，签名留最后一个，thinking_blocks 按到达顺序追加。"""
        content_parts = []
        reasoning_parts = []
        signature = None
        thinking_blocks = []
        for event in events:
            result = self.adapter.transform_stream_chunk(event, "claude-3-opus", self.dep)
            if result is None:
                continue
            delta = result["choices"][0]["delta"]
            if delta.get("content"):
                content_parts.append(delta["content"])
            if delta.get("reasoning_content"):
                reasoning_parts.append(delta["reasoning_content"])
            if delta.get("reasoning_signature"):
                signature = delta["reasoning_signature"]
            for block in delta.get("thinking_blocks") or []:
                thinking_blocks.append(block)
        message = {"role": "assistant", "content": "".join(content_parts)}
        if reasoning_parts:
            message["reasoning_content"] = "".join(reasoning_parts)
        if signature:
            message["reasoning_signature"] = signature
        if thinking_blocks:
            message["thinking_blocks"] = thinking_blocks
        return message

    def test_streamed_thinking_blocks_replay_with_their_own_signatures(self):
        events = [
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "alpha"},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "-one"},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "sig_alpha"},
            },
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "thinking", "thinking": ""},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "thinking_delta", "thinking": "beta"},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "signature_delta", "signature": "sig_beta"},
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "text_delta", "text": "Answer"},
            },
        ]
        blocks = self._assistant_blocks(self._accumulate_stream(events))
        assert blocks == [
            {"type": "thinking", "thinking": "alpha-one", "signature": "sig_alpha"},
            {"type": "thinking", "thinking": "beta", "signature": "sig_beta"},
            {"type": "text", "text": "Answer"},
        ]

    def test_streamed_redacted_before_signature_replays_in_arrival_order(self):
        events = [
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
            },
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "thinking", "thinking": ""},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "thinking_delta", "thinking": "after redacted"},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "signature_delta", "signature": "sig_after"},
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "text_delta", "text": "Answer"},
            },
        ]
        blocks = self._assistant_blocks(self._accumulate_stream(events))
        assert blocks == [
            {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
            {"type": "thinking", "thinking": "after redacted", "signature": "sig_after"},
            {"type": "text", "text": "Answer"},
        ]

    def test_streamed_thinking_before_redacted_replays_in_arrival_order(self):
        events = [
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "before redacted"},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "sig_before"},
            },
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "text_delta", "text": "Answer"},
            },
        ]
        blocks = self._assistant_blocks(self._accumulate_stream(events))
        assert blocks == [
            {"type": "thinking", "thinking": "before redacted", "signature": "sig_before"},
            {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
            {"type": "text", "text": "Answer"},
        ]

    def test_scalar_signature_after_redacted_block_is_not_inserted_first(self):
        message = {
            "role": "assistant",
            "content": "Answer",
            "reasoning_content": "after redacted",
            "reasoning_signature": "sig_after",
            "thinking_blocks": [
                {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
            ],
        }
        assert self._assistant_blocks(message) == [
            {"type": "redacted_thinking", "data": "REDACTED_BLOB"},
            {
                "type": "thinking",
                "thinking": "after redacted",
                "signature": "sig_after",
            },
            {"type": "text", "text": "Answer"},
        ]
