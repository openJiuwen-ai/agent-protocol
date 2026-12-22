"""Anthropic provider adapter — 消息/工具/Streaming 格式转换。"""
import json
import logging
from typing import Dict, List, Optional, Any, Mapping

from ..core.deployment import Deployment
from ..types import AssistantMessageChunk
from ..utils.media import is_data_uri, parse_data_uri
from .base_provider import BaseProviderAdapter

logger = logging.getLogger(__name__)


class AnthropicProviderAdapter(BaseProviderAdapter):

    ANTHROPIC_VERSION = "2023-06-01"
    DEFAULT_MAX_TOKENS = 4096
    THINKING_BUDGET_MARGIN = 1024

    @staticmethod
    def _messages_url(api_base: str) -> str:
        base = str(api_base or "").strip().rstrip("/")
        if base.endswith("/v1/messages"):
            base = base[: -len("/v1/messages")].rstrip("/")
        elif base.endswith("/v1"):
            base = base[: -len("/v1")].rstrip("/")
        return f"{base}/v1/messages"

    def get_api_url(self, deployment: Deployment, stream: bool = False) -> str:
        return self._messages_url(deployment.api_base)

    def get_headers(self, deployment: Deployment) -> Dict[str, str]:
        return {
            "x-api-key": deployment.api_key,
            "anthropic-version": self.ANTHROPIC_VERSION,
            "Content-Type": "application/json",
        }

    def transform_request(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        deployment: Deployment,
        **kwargs,
    ) -> Dict[str, Any]:
        stream = kwargs.pop("stream", False)
        system_blocks, non_system = self._extract_system(messages)
        anthropic_messages = self._convert_messages(non_system)

        body: Dict[str, Any] = {
            "model": model,
            "messages": anthropic_messages,
        }

        if stream:
            body["stream"] = True

        body["max_tokens"] = kwargs.pop("max_tokens", self.DEFAULT_MAX_TOKENS)

        tools = kwargs.pop("tools", None)
        if tools:
            body["tools"] = self._convert_tools(tools)
        tool_choice = kwargs.pop("tool_choice", None)
        if tool_choice:
            body["tool_choice"] = self._convert_tool_choice(tool_choice)

        sampling_params: Dict[str, Any] = {}
        for k, v in kwargs.items():
            if k in ("temperature", "top_p", "top_k"):
                sampling_params[k] = v
            elif k == "stop":
                body["stop_sequences"] = [v] if isinstance(v, str) else v
            elif k == "metadata":
                body["metadata"] = v
            elif k in (
                "thinking",
                "output_config",
                "reasoning_effort",
                "thinking_budget",
                "thinking_strategy",
                "enable_thinking",
                "service_tier",
                "chat_template_kwargs",
            ):
                body[k] = v

        thinking = body.get("thinking")
        if isinstance(thinking, dict):
            budget = thinking.get("budget_tokens")
            if isinstance(budget, int) and body["max_tokens"] <= budget:
                body["max_tokens"] = budget + self.THINKING_BUDGET_MARGIN
        thinking_type = (
            str(thinking.get("type") or "").strip().lower()
            if isinstance(thinking, dict)
            else ""
        )
        if thinking_type not in {"enabled", "adaptive"}:
            if sampling_params.get("temperature") is not None:
                body["temperature"] = sampling_params["temperature"]
            elif sampling_params.get("top_p") is not None and sampling_params.get("top_p") != 1.0:
                body["top_p"] = sampling_params["top_p"]
            if sampling_params.get("top_k") is not None:
                body["top_k"] = sampling_params["top_k"]

        extra_body = kwargs.get("extra_body")
        if isinstance(extra_body, Mapping):
            body.update(extra_body)
        elif extra_body is not None:
            body["extra_body"] = extra_body

        if system_blocks:
            body["system"] = system_blocks

        return body

    def transform_response(
        self,
        raw_response: Dict[str, Any],
        model: str,
        deployment: Deployment,
    ) -> Dict[str, Any]:
        content = []
        reasoning_content = []
        thinking_blocks = []
        tool_calls = []
        raw_blocks = raw_response.get("content") or []
        if not isinstance(raw_blocks, list):
            raw_blocks = []
        for block in raw_blocks:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                content.append(block.get("text", ""))
            elif block_type == "thinking":
                reasoning_content.append(block.get("thinking", ""))
                normalized = self._normalize_thinking_block(block)
                if normalized is not None:
                    thinking_blocks.append(normalized)
            elif block_type == "redacted_thinking":
                normalized = self._normalize_thinking_block(block)
                if normalized is not None:
                    thinking_blocks.append(normalized)
            elif block_type == "tool_use":
                tool_calls.append({
                    "id": block["id"],
                    "type": "function",
                    "function": {
                        "name": block["name"],
                        "arguments": json.dumps(block.get("input", {})),
                    },
                })

        message: Dict[str, Any] = {
            "role": "assistant",
            "content": "".join(content) if content else None,
        }
        if reasoning_content:
            message["reasoning_content"] = "".join(reasoning_content)
        if thinking_blocks:
            message["thinking_blocks"] = thinking_blocks
        if tool_calls:
            message["tool_calls"] = tool_calls

        stop_reason = raw_response.get("stop_reason")
        finish_reason = self.ANTHROPIC_STOP_REASON_MAP.get(stop_reason, "stop")

        result = self._build_completion_response(
            id=raw_response.get("id", ""),
            model=model,
            message=message,
            finish_reason=finish_reason,
            prompt_tokens=0,
            completion_tokens=0,
        )
        result["usage"] = self._usage_to_openai_usage(raw_response.get("usage", {}))
        result["provider_content"] = raw_response
        return result

    def transform_stream_chunk(
        self,
        chunk: Dict[str, Any],
        model: str,
        deployment: Deployment,
    ) -> Optional[Dict[str, Any]]:
        event_type = chunk.get("type")

        if event_type == "message_start":
            msg = chunk.get("message", {})
            usage = msg.get("usage") if isinstance(msg, dict) else None
            return self._with_provider_content(
                self._build_chunk_response(
                    model=model,
                    delta={"role": "assistant"},
                    id=msg.get("id", "") if isinstance(msg, dict) else "",
                    usage=self._usage_to_openai_usage(usage) if usage else None,
                ),
                chunk,
            )
        elif event_type == "content_block_delta":
            block_index = chunk.get("index", 0)
            delta = chunk.get("delta", {})
            if delta.get("type") == "text_delta":
                return self._with_provider_content(
                    self._build_chunk_response(
                        model=model, delta={"content": delta.get("text", "")},
                    ),
                    chunk,
                )
            elif delta.get("type") == "thinking_delta":
                thinking = delta.get("thinking", "")
                if not thinking:
                    return None
                # 文本片段带上内容块 index，回放时才能和同块的 signature 配对。
                fragment = self._with_block_index(
                    {"type": "thinking", "thinking": thinking},
                    chunk,
                )
                return self._with_provider_content(
                    self._build_chunk_response(
                        model=model,
                        delta={
                            "reasoning_content": thinking,
                            "thinking_blocks": [fragment],
                        },
                    ),
                    chunk,
                )
            elif delta.get("type") == "signature_delta":
                # signature 只在这个事件里出现。丢掉之后下一轮无法回放 thinking 块。
                signature = delta.get("signature")
                if not isinstance(signature, str) or not signature:
                    return None
                fragment = self._with_block_index(
                    {"type": "thinking", "thinking": "", "signature": signature},
                    chunk,
                )
                return self._with_provider_content(
                    self._build_chunk_response(
                        model=model,
                        delta={
                            "reasoning_signature": signature,
                            "thinking_blocks": [fragment],
                        },
                    ),
                    chunk,
                )
            elif delta.get("type") == "input_json_delta":
                return self._with_provider_content(
                    self._build_chunk_response(
                        model=model,
                        delta={"tool_calls": [{"index": block_index, "function": {"arguments": delta.get("partial_json", "")}}]},
                    ),
                    chunk,
                )
        elif event_type == "content_block_start":
            block_index = chunk.get("index", 0)
            block = chunk.get("content_block", {})
            if block.get("type") == "tool_use":
                return self._with_provider_content(
                    self._build_chunk_response(
                        model=model,
                        delta={"tool_calls": [{
                            "index": block_index, "id": block.get("id", ""),
                            "type": "function",
                            "function": {"name": block.get("name", ""), "arguments": ""},
                        }]},
                    ),
                    chunk,
                )
            if block.get("type") == "redacted_thinking":
                normalized = self._normalize_thinking_block(block)
                if normalized is None:
                    return None
                return self._with_provider_content(
                    self._build_chunk_response(
                        model=model,
                        delta={
                            "thinking_blocks": [self._with_block_index(normalized, chunk)],
                        },
                    ),
                    chunk,
                )
        elif event_type == "message_delta":
            delta = chunk.get("delta", {})
            stop_reason = delta.get("stop_reason")
            usage = chunk.get("usage", {})
            return self._with_provider_content(
                self._build_chunk_response(
                    model=model,
                    delta={},
                    finish_reason=self.ANTHROPIC_STOP_REASON_MAP.get(stop_reason, "stop"),
                    usage=self._usage_to_openai_usage(usage) if usage else None,
                ),
                chunk,
            )
        elif event_type == "ping":
            return None

        return None

    @staticmethod
    def _with_provider_content(response: Optional[Dict[str, Any]], raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if response is not None:
            response["provider_content"] = raw
        return response

    @staticmethod
    def _usage_to_openai_usage(usage: Any) -> Dict[str, Any]:
        if not isinstance(usage, Mapping):
            usage = {}

        def _int_value(name: str) -> int:
            value = usage.get(name, 0)
            if value is None or isinstance(value, bool):
                return 0
            try:
                return max(int(float(value)), 0)
            except (TypeError, ValueError):
                return 0

        uncached_input = _int_value("input_tokens")
        output_tokens = _int_value("output_tokens")
        cache_read = _int_value("cache_read_input_tokens")
        cache_write = _int_value("cache_creation_input_tokens")
        prompt_tokens = uncached_input + cache_read + cache_write
        cache_miss = uncached_input + cache_write
        result = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": prompt_tokens + output_tokens,
            "cache_tokens": cache_read,
            "cache_read_tokens": cache_read,
            "cache_miss_tokens": cache_miss,
            "cache_write_tokens": cache_write,
            "cache_status": "observed",
            "cache_source": "provider_usage",
            "cache_authoritative": True,
        }
        if "cache_creation_input_tokens" in usage:
            result["cache_creation_input_tokens"] = cache_write
        return result

    def _extract_system(
        self, messages: List[Dict[str, Any]]
    ) -> tuple[List[Dict[str, str]], List[Dict[str, Any]]]:
        """提取 system 消息，返回 (system_blocks, non_system_messages)。"""
        system_msgs, non_system = self._extract_system_messages(messages)
        system_blocks: List[Dict[str, str]] = []
        for msg in system_msgs:
            content = msg.get("content", "")
            if content:
                system_blocks.append({"type": "text", "text": content})
        return system_blocks, non_system

    @staticmethod
    def _normalize_thinking_block(block: Any) -> Optional[Dict[str, Any]]:
        """收成可回放的 thinking / redacted_thinking。

        空 thinking 且没有 signature、或 redacted 没有 data 时返回 None。
        只保留协议字段，不把上游附加字段原样送回去。
        """
        if not isinstance(block, dict):
            return None
        block_type = block.get("type")
        if block_type == "thinking":
            thinking = block.get("thinking", "")
            if not isinstance(thinking, str):
                thinking = "" if thinking is None else str(thinking)
            signature = block.get("signature")
            has_signature = isinstance(signature, str) and bool(signature)
            if not thinking and not has_signature:
                return None
            normalized: Dict[str, Any] = {"type": "thinking", "thinking": thinking}
            if has_signature:
                normalized["signature"] = signature
            return normalized
        if block_type == "redacted_thinking":
            data = block.get("data")
            if isinstance(data, str) and data:
                return {"type": "redacted_thinking", "data": data}
        return None

    @staticmethod
    def _with_block_index(block: Dict[str, Any], chunk: Mapping[str, Any]) -> Dict[str, Any]:
        """给流式片段标上内容块 index。缺 index 或类型不对时不编造 0。"""
        index = chunk.get("index")
        if isinstance(index, bool) or not isinstance(index, int):
            return block
        tagged = dict(block)
        tagged["index"] = index
        return tagged

    @staticmethod
    def _replay_thinking_blocks(msg: Dict[str, Any]) -> List[Dict[str, Any]]:
        """恢复下一轮必须原样带回的 thinking 块。

        流式片段按内容块 index 合成：同一块的文本拼接，signature 配到
        那一块上，redacted 的 data 保留。合成结果去掉 index 再送出。
        没有 thinking 块、只有 reasoning_signature 时，合成块追加在已有
        redacted 块之后，避免把后出现的 thinking 插到最前面。
        单块的 thinking / signature 为空才用 reasoning_content /
        reasoning_signature 填上，已有值不覆盖。
        只有 reasoning_content、没有 signature 时不造块。
        单块可用消息级 reasoning_signature 补齐；补齐之后 signature
        仍不是非空字符串的 thinking 块不回放。redacted_thinking 靠
        data，不因缺少 signature 被丢掉。
        不改调用方传入的对象。
        """
        raw_blocks = msg.get("thinking_blocks")
        merged = AssistantMessageChunk._merge_thinking_blocks(
            raw_blocks if isinstance(raw_blocks, list) else None,
            None,
        ) or []
        replayed: List[Dict[str, Any]] = []
        for block in merged:
            normalized = AnthropicProviderAdapter._normalize_thinking_block(block)
            if normalized is not None:
                replayed.append(normalized)

        reasoning = msg.get("reasoning_content")
        if not isinstance(reasoning, str):
            reasoning = ""
        signature = msg.get("reasoning_signature")
        if not isinstance(signature, str):
            signature = ""

        thinking_indexes = [
            index for index, block in enumerate(replayed) if block.get("type") == "thinking"
        ]
        if len(thinking_indexes) == 1:
            target = replayed[thinking_indexes[0]]
            if not target.get("thinking") and reasoning:
                target["thinking"] = reasoning
            if signature and not target.get("signature"):
                target["signature"] = signature
        elif not thinking_indexes and signature:
            replayed.append({
                "type": "thinking",
                "thinking": reasoning,
                "signature": signature,
            })
        # 多块不能用消息级签名回填。缺签名的 thinking 发给 Messages API
        # 会 400；与「只有文本、没有 signature 就不造块」一致，这里剔除。
        complete: List[Dict[str, Any]] = []
        for block in replayed:
            if block.get("type") == "thinking":
                block_signature = block.get("signature")
                if not isinstance(block_signature, str) or not block_signature:
                    continue
            complete.append(block)
        return complete

    @staticmethod
    def _convert_messages(
        messages: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """将 OpenAI 消息转换为 Anthropic 消息格式。

        关键点：
        - content 字段必须为 list（不能是纯字符串）
        - tool 结果消息映射为 tool_result content block
        - 并行 tool_calls 的多条紧邻 tool 结果合并进同一条 user 消息
          （Anthropic 要求 user/assistant 严格交替）
        """
        result: List[Dict[str, Any]] = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")

            if role == "tool":
                tool_result_block = {
                    "type": "tool_result",
                    "tool_use_id": msg.get("tool_call_id", ""),
                    "content": content if isinstance(content, str) else json.dumps(content),
                }
                # 只有紧邻的 tool 消息才合并：若 result 最后一条已是 user 且
                # 其 content 全部由 tool_result block 组成（即上一条也是 tool
                # 消息），把新的 tool_result block 追加进去；普通 user 文本
                # 消息不与 tool 结果混排。
                last = result[-1] if result else None
                if (
                    last is not None
                    and last["role"] == "user"
                    and last["content"]
                    and all(b.get("type") == "tool_result" for b in last["content"])
                ):
                    last["content"].append(tool_result_block)
                else:
                    result.append({"role": "user", "content": [tool_result_block]})
            elif role == "assistant":
                blocks: List[Dict[str, Any]] = []
                # thinking / redacted_thinking 必须排在 text 和 tool_use 前面。
                blocks.extend(AnthropicProviderAdapter._replay_thinking_blocks(msg))
                if content:
                    blocks.append({"type": "text", "text": content})
                for tc_id, tc_name, tc_input in AnthropicProviderAdapter._iter_tool_call_inputs(
                    msg.get("tool_calls", [])
                ):
                    blocks.append({
                        "type": "tool_use",
                        "id": tc_id,
                        "name": tc_name,
                        "input": tc_input,
                    })
                # Anthropic requires non-empty content array
                if not blocks:
                    blocks.append({"type": "text", "text": ""})
                result.append({"role": "assistant", "content": blocks})
            else:
                # user 消息
                if isinstance(content, str):
                    result.append({"role": "user", "content": [{"type": "text", "text": content}]})
                elif isinstance(content, list):
                    converted: List[Dict[str, Any]] = []
                    for block in content:
                        converted.extend(
                            AnthropicProviderAdapter._convert_content_block(block)
                        )
                    result.append({"role": "user", "content": converted})
                else:
                    result.append({"role": "user", "content": [{"type": "text", "text": str(content)}]})

        return result

    @staticmethod
    def _convert_content_block(block: Dict[str, Any]) -> List[Dict[str, Any]]:
        """将单个 OpenAI 格式 content block 转换为 Anthropic 格式。

        返回列表：正常情况返回 [converted_block]，不支持的类型返回 []（跳过）。
        """
        if not isinstance(block, dict):
            return [{"type": "text", "text": str(block)}]

        block_type = block.get("type", "")

        # text — 透传
        if block_type == "text":
            return [block]

        # image_url → image
        if block_type == "image_url":
            image_url = block.get("image_url", {})
            url = image_url.get("url", "") if isinstance(image_url, dict) else ""
            if is_data_uri(url):
                mime_type, data = parse_data_uri(url)
                return [{"type": "image", "source": {
                    "type": "base64", "media_type": mime_type, "data": data,
                }}]
            else:
                # HTTPS URL 直接用 url source；HTTP 也传过去（Anthropic 会拒绝）
                if url.startswith("http://"):
                    logger.warning(
                        "Anthropic 仅支持 HTTPS 图片 URL，当前为 HTTP: %s", url[:100]
                    )
                return [{"type": "image", "source": {"type": "url", "url": url}}]

        # file → document
        if block_type == "file":
            file_info = block.get("file", {})
            file_data = file_info.get("file_data", "")
            if file_data and is_data_uri(file_data):
                mime_type, data = parse_data_uri(file_data)
                return [{"type": "document", "source": {
                    "type": "base64", "media_type": mime_type, "data": data,
                }}]
            file_id = file_info.get("file_id", "")
            if file_id:
                if file_id.startswith("http"):
                    return [{"type": "document", "source": {"type": "url", "url": file_id}}]
                return [{"type": "document", "source": {"type": "file", "file_id": file_id}}]
            return []

        # input_audio — Anthropic 不支持
        if block_type == "input_audio":
            logger.warning("Anthropic 不支持音频输入，跳过 input_audio block")
            return []

        # video_url — Anthropic 不支持
        if block_type == "video_url":
            logger.warning("Anthropic 不支持视频输入，跳过 video_url block")
            return []

        # 未知类型 — 透传（兼容调用方直接传入 Anthropic 原生格式）
        return [block]

    @staticmethod
    def _convert_tools(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """OpenAI tools -> Anthropic tools"""
        result = []
        for name, description, parameters in AnthropicProviderAdapter._iter_tool_specs(tools):
            result.append({
                "name": name,
                "description": description,
                "input_schema": parameters,
            })
        return result

    @staticmethod
    def _convert_tool_choice(tool_choice: Any) -> Dict[str, Any]:
        """OpenAI tool_choice -> Anthropic tool_choice.

        OpenAI "required"（必须调用至少一个工具）与 "any" 同义，对应 {"type": "any"}。
        """
        if isinstance(tool_choice, str):
            if tool_choice in ("any", "required"):
                return {"type": "any"}
            elif tool_choice == "none":
                return {"type": "none"}
            return {"type": "auto"}
        if isinstance(tool_choice, dict):
            tc_type = tool_choice.get("type", "")
            if tc_type == "function":
                func = tool_choice.get("function", {})
                return {"type": "tool", "name": func.get("name", "")}
            if tc_type in ("any", "required"):
                return {"type": "any"}
            if tc_type in ("auto", "none"):
                return {"type": tc_type}
        return {"type": "auto"}
