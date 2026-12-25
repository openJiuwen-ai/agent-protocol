"""Gemini provider adapter — 消息/工具/Streaming 格式转换。"""
import json
import uuid
from typing import AsyncIterator, Dict, List, Optional, Any

from ..core.deployment import Deployment
from ..utils.media import is_data_uri, parse_data_uri
from .base_provider import BaseProviderAdapter


class GeminiProviderAdapter(BaseProviderAdapter):

    FINISH_REASON_MAP = {
        "STOP": "stop",
        "MAX_TOKENS": "length",
        "SAFETY": "content_filter",
        "RECITATION": "content_filter",
        "BLOCKLIST": "content_filter",
        "OTHER": "stop",
        "FINISH_REASON_UNSPECIFIED": "stop",
    }

    # OpenAI "required"（必须调用至少一个工具）与 "any" 同义，对应 Gemini ANY。
    TOOL_CHOICE_MODE_MAP = {"auto": "AUTO", "any": "ANY", "none": "NONE", "required": "ANY"}

    # 参与 OpenAI usage 的组成计数。cachedContentTokenCount 已含在
    # promptTokenCount 中，不在此列，避免把缓存命中再加一遍。
    _COMPONENT_COUNT_KEYS = (
        "promptTokenCount",
        "candidatesTokenCount",
        "thoughtsTokenCount",
        "toolUsePromptTokenCount",
    )
    _TOTAL_COUNT_KEY = "totalTokenCount"

    def get_api_url(self, deployment: Deployment, stream: bool = False) -> str:
        base = deployment.api_base.rstrip("/")
        action = "streamGenerateContent" if stream else "generateContent"
        url = f"{base}/v1beta/models/{deployment.model_name}:{action}"
        if stream:
            url += "?alt=sse"
        return url

    def get_headers(self, deployment: Deployment) -> Dict[str, str]:
        return {
            "x-goog-api-key": deployment.api_key,
            "Content-Type": "application/json",
        }

    def transform_request(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        deployment: Deployment,
        **kwargs,
    ) -> Dict[str, Any]:
        system_content, non_system = self._extract_system(messages)
        contents = self._convert_contents(non_system)

        body: Dict[str, Any] = {"contents": contents}
        if system_content:
            body["system_instruction"] = {"parts": [{"text": system_content}]}

        tools = kwargs.pop("tools", None)
        if tools:
            body["tools"] = self._convert_tools(tools)
        tool_choice = kwargs.pop("tool_choice", None)
        if tool_choice:
            body["tool_config"] = self._convert_tool_choice(tool_choice)

        gen_config: Dict[str, Any] = {}
        for k, v in kwargs.items():
            if k == "temperature":
                gen_config["temperature"] = v
            elif k == "max_tokens":
                gen_config["maxOutputTokens"] = v
            elif k == "top_p":
                gen_config["topP"] = v
            elif k == "stop":
                gen_config["stopSequences"] = [v] if isinstance(v, str) else v
            elif k == "top_k":
                gen_config["topK"] = v
            elif k == "seed":
                gen_config["seed"] = v
            elif k == "frequency_penalty":
                gen_config["frequencyPenalty"] = v
            elif k == "presence_penalty":
                gen_config["presencePenalty"] = v
        if gen_config:
            body["generationConfig"] = gen_config

        return body

    def transform_response(
        self,
        raw_response: Dict[str, Any],
        model: str,
        deployment: Deployment,
    ) -> Dict[str, Any]:
        candidate = (raw_response.get("candidates") or [{}])[0]
        content_block = candidate.get("content", {})
        parts = content_block.get("parts", [])
        role = content_block.get("role", "model")

        text_parts: List[str] = []
        tool_calls: List[Dict[str, Any]] = []
        for part in parts:
            if "text" in part:
                text_parts.append(part["text"])
            if "functionCall" in part:
                fc = part["functionCall"]
                tool_calls.append({
                    "id": f"call_{uuid.uuid4().hex[:8]}",
                    "type": "function",
                    "function": {
                        "name": fc.get("name", ""),
                        "arguments": json.dumps(fc.get("args", {})),
                    },
                })

        finish_reason = self.FINISH_REASON_MAP.get(candidate.get("finishReason"), "stop")

        message: Dict[str, Any] = {
            "role": "assistant" if role == "model" else role,
            "content": "".join(text_parts) if text_parts else None,
        }
        if tool_calls:
            message["tool_calls"] = tool_calls

        usage = self._openai_usage_from_metadata(raw_response.get("usageMetadata"))
        # _build_completion_response 会用 prompt+completion 重写 total，并丢掉
        # completion_tokens_details。有可识别计数时，最终 usage 换成和流式相同
        # 的转换结果。没有可识别计数时保留信封里的零值 usage：
        # transform_response 必须带 usage.completion_tokens。流式仍由
        # _openai_usage_from_metadata 返回 None，避免全 0 覆盖真实用量。
        result = self._build_completion_response(
            id=f"gemini-{model}",
            model=model,
            message=message,
            finish_reason=finish_reason,
            prompt_tokens=usage["prompt_tokens"] if usage else 0,
            completion_tokens=usage["completion_tokens"] if usage else 0,
        )
        if usage is not None:
            result["usage"] = usage
        return result

    def transform_stream_chunk(
        self,
        chunk: Dict[str, Any],
        model: str,
        deployment: Deployment,
    ) -> Optional[Dict[str, Any]]:
        usage = self._openai_usage_from_metadata(chunk.get("usageMetadata"))
        candidates = chunk.get("candidates") or []
        if not candidates:
            # 用量经常单独出现在没有 candidates 的最后一个 chunk 上。
            if usage is None:
                return None
            return self._build_chunk_response(model=model, delta={}, usage=usage)

        candidate = candidates[0]
        parts = (candidate.get("content") or {}).get("parts", [])
        finish = candidate.get("finishReason")

        text = ""
        tool_calls_delta: List[Dict[str, Any]] = []
        for idx, part in enumerate(parts):
            if "text" in part:
                text += part["text"]
            if "functionCall" in part:
                fc = part["functionCall"]
                tool_calls_delta.append({
                    "index": idx,
                    "id": f"call_{uuid.uuid4().hex[:8]}",
                    "type": "function",
                    "function": {
                        "name": fc.get("name", ""),
                        "arguments": json.dumps(fc.get("args", {})),
                    },
                })

        if not text and not tool_calls_delta and not finish and usage is None:
            return None

        delta: Dict[str, Any] = {}
        if text:
            delta["content"] = text
        if tool_calls_delta:
            delta["tool_calls"] = tool_calls_delta

        return self._build_chunk_response(
            model=model,
            delta=delta,
            finish_reason=self.FINISH_REASON_MAP.get(finish, None),
            usage=usage,
        )

    async def iter_stream_events(
        self,
        response: "httpx.Response",
    ) -> AsyncIterator[Dict[str, Any]]:
        """合并同一条流里分散出现的 usageMetadata，再交给转换。

        ReliableRouter 只保留最后一份非空 usage，并用 prompt_tokens 与
        completion_tokens 重算总量；缺了的计数字段若先补成 0，后一个 chunk
        会把前面 chunk 的有效值整份盖掉。适配器实例按 provider 缓存、跨请求
        复用，累计状态只能放在这一次流的局部变量里。
        """
        accumulated: Dict[str, int] = {}
        count_keys = self._COMPONENT_COUNT_KEYS + (self._TOTAL_COUNT_KEY,)
        async for chunk in super().iter_stream_events(response):
            if isinstance(chunk, dict):
                meta = chunk.get("usageMetadata")
                if isinstance(meta, dict) and meta:
                    accumulated = self._merge_usage_counts(accumulated, meta)
                    if accumulated:
                        rewritten_meta = {
                            key: value
                            for key, value in meta.items()
                            if key not in count_keys
                        }
                        rewritten_meta.update(accumulated)
                        chunk = {**chunk, "usageMetadata": rewritten_meta}
            yield chunk

    @staticmethod
    def _usage_count(usage_metadata: Dict[str, Any], key: str) -> Optional[int]:
        """读取一个计数字段。键不存在或无法解析时返回 None，显式 0 返回 0。"""
        if key not in usage_metadata:
            return None
        value = usage_metadata[key]
        # bool 是 int 的子类，不能把 true 当成 1。
        if value is None or isinstance(value, bool):
            return None
        try:
            return max(int(value), 0)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _merge_usage_counts(
        accumulated: Dict[str, int],
        incoming: Dict[str, Any],
    ) -> Dict[str, int]:
        """把本 chunk 实际提供的计数合并进已见过的计数。

        Gemini 流式 usageMetadata 是累计快照：同一字段后来的值覆盖先前的值，
        不把两次计数相加。没有出现的键保持原样。组成字段有变化、但本 chunk
        没有 totalTokenCount 时丢掉旧总量，回退总和才能计入新字段。
        """
        merged = dict(accumulated)
        component_changed = False
        for key in GeminiProviderAdapter._COMPONENT_COUNT_KEYS:
            value = GeminiProviderAdapter._usage_count(incoming, key)
            if value is None:
                continue
            if accumulated.get(key) != value:
                component_changed = True
            merged[key] = value
        total_key = GeminiProviderAdapter._TOTAL_COUNT_KEY
        total = GeminiProviderAdapter._usage_count(incoming, total_key)
        if total is not None:
            merged[total_key] = total
        elif component_changed:
            merged.pop(total_key, None)
        return merged

    @staticmethod
    def _openai_usage_from_metadata(usage_metadata: Any) -> Optional[Dict[str, Any]]:
        """把 Gemini usageMetadata 转成 OpenAI usage。没有已识别计数时返回 None。

        已识别的计数键是 promptTokenCount、candidatesTokenCount、
        thoughtsTokenCount、toolUsePromptTokenCount、totalTokenCount。
        键缺失是 None，显式 0 仍是 0。这些键全部缺失时（例如只有
        trafficType、promptTokensDetails、cacheTokensDetails）返回 None，
        不制造全 0 的 usage。

        candidatesTokenCount 只计候选正文，不含 thoughtsTokenCount。
        toolUsePromptTokenCount 是工具结果回传的输入 token，计入 prompt_tokens。
        cachedContentTokenCount 已包含在 promptTokenCount 里，不再相加。
        官方 totalTokenCount = prompt + candidates + toolUsePrompt + thoughts。
        OpenAI 的 completion_tokens 含推理 token，所以把 thoughts 加进
        completion，并写入 completion_tokens_details.reasoning_tokens。
        totalTokenCount 存在时优先使用；缺失时回退为
        prompt_tokens + completion_tokens（含 tool use 与 thoughts）。
        路由按 prompt_tokens 与 completion_tokens 重算总量，因此 tool use
        必须进 prompt_tokens，否则输入和总量都会少计。
        """
        if not isinstance(usage_metadata, dict) or not usage_metadata:
            return None

        counts = {
            key: GeminiProviderAdapter._usage_count(usage_metadata, key)
            for key in GeminiProviderAdapter._COMPONENT_COUNT_KEYS
        }
        total_raw = GeminiProviderAdapter._usage_count(
            usage_metadata, GeminiProviderAdapter._TOTAL_COUNT_KEY,
        )
        if all(value is None for value in counts.values()) and total_raw is None:
            return None

        prompt_tokens = (counts["promptTokenCount"] or 0) + (counts["toolUsePromptTokenCount"] or 0)
        candidates_tokens = counts["candidatesTokenCount"] or 0
        thoughts_tokens = counts["thoughtsTokenCount"] or 0
        completion_tokens = candidates_tokens + thoughts_tokens
        total_tokens = prompt_tokens + completion_tokens if total_raw is None else total_raw

        usage: Dict[str, Any] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }
        if thoughts_tokens:
            usage["completion_tokens_details"] = {"reasoning_tokens": thoughts_tokens}
        return usage

    def _extract_system(
        self,
        messages: List[Dict[str, Any]],
    ) -> tuple[Optional[str], List[Dict[str, Any]]]:
        """提取 system 消息，返回 (system_text, non_system_messages)。"""
        system_msgs, non_system = self._extract_system_messages(messages)
        system_texts: List[str] = []
        for msg in system_msgs:
            content = msg.get("content", "")
            if content:
                system_texts.append(content if isinstance(content, str) else json.dumps(content))
        return "\n".join(system_texts) if system_texts else None, non_system

    @staticmethod
    def _convert_contents(
        messages: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """转换消息为 Gemini contents[] 格式。"""
        # 先收集 tool_call_id -> function.name 映射（来自 assistant 消息的
        # tool_calls）。OpenAI 规范的 tool 消息只带 role/tool_call_id/content、
        # 不带 name，而 Gemini 要求 functionResponse.name 与对应 functionCall
        # 的名称一致，否则 400。
        tool_call_names: Dict[str, str] = {}
        for msg in messages:
            if msg.get("role") != "assistant":
                continue
            for tc_id, tc_name, _tc_args in GeminiProviderAdapter._iter_tool_call_inputs(
                msg.get("tool_calls", [])
            ):
                tool_call_names[tc_id] = tc_name

        contents: List[Dict[str, Any]] = []
        for msg in messages:
            role = msg.get("role", "user")
            gemini_role = "model" if role == "assistant" else "user"
            content = msg.get("content", "")

            if role == "tool":
                # 工具结果 → functionResponse（name 从 tool_call_id 映射解析，
                # 不能静默写 unknown_tool——Gemini 会因名称不匹配返回 400）
                tool_call_id = msg.get("tool_call_id", "")
                if tool_call_id not in tool_call_names:
                    raise ValueError(
                        f"Tool result message references tool_call_id "
                        f"{tool_call_id!r} with no matching assistant tool_call; "
                        f"cannot resolve the functionResponse.name required by Gemini."
                    )
                fn_name = tool_call_names[tool_call_id]
                parts = [{
                    "functionResponse": {
                        "name": fn_name,
                        "response": {
                            "name": fn_name,
                            "content": content if isinstance(content, str) else json.dumps(content),
                        },
                    },
                }]
                contents.append({"role": "user", "parts": parts})
                continue

            if content is None:
                # 纯 tool_calls 的 assistant 消息（content=None 典型形态）不产生
                # text part，避免出现 {"text": "None"}
                parts = []
            elif isinstance(content, str):
                parts = [{"text": content}]
            elif isinstance(content, list):
                # Convert OpenAI multipart format to Gemini parts format
                parts = []
                for item in content:
                    if isinstance(item, dict):
                        if item.get("type") == "text":
                            # text 缺失或为 None 一律归一化为 ""：
                            # {"type":"text"} 经 get(text, "") 得 ""，
                            # 但 {"type":"text","text":None} 会得到 None、
                            # 产出 {"text": null}（Gemini 以 400 拒绝）。
                            # 空文本块由下方统一过滤。
                            parts.append({"text": item.get("text") or ""})
                        elif item.get("type") == "image_url":
                            image_url = item.get("image_url", {})
                            url = image_url.get("url", "") if isinstance(image_url, dict) else ""
                            if is_data_uri(url):
                                mime_type, data = parse_data_uri(url)
                                # Gemini REST 请求体使用 proto JSON 命名（camelCase）
                                parts.append({"inlineData": {"mimeType": mime_type, "data": data}})
                            else:
                                # URL 形式无法从 OpenAI 格式推断 mime，默认 image/jpeg
                                parts.append({"fileData": {"mimeType": "image/jpeg", "fileUri": url}})
                        else:
                            # Unknown type, pass text representation
                            parts.append({"text": str(item)})
                    else:
                        parts.append({"text": str(item)})
            else:
                parts = [{"text": str(content)}]

            # 处理 assistant 消息中的 tool_calls
            if role == "assistant":
                for _tc_id, tc_name, tc_args in GeminiProviderAdapter._iter_tool_call_inputs(
                    msg.get("tool_calls", [])
                ):
                    parts.append({
                        "functionCall": {
                            "name": tc_name,
                            "args": tc_args,
                        },
                    })

            # 过滤空文本 part：content="" 或 multipart 的
            # {"type": "text", "text": ""} 会产出 {"text": ""}，Gemini 以
            # 400 拒绝空 text part（empty text parameter）。仅剔除"text 键
            # 存在且值为空/None"的单键块（须显式检查 "text" in p——
            # inlineData 等单键 part 的 get("text") 恰为 None，不可误删），
            # functionCall/inlineData 等其他 part 不受影响。
            parts = [
                p for p in parts
                if not (
                    isinstance(p, dict) and len(p) == 1
                    and "text" in p and p["text"] in ("", None)
                )
            ]

            # 空 parts 消息（如 content=None 且无 tool_calls 的 assistant
            # 消息，推理模型多轮对话常见形态）不携带任何信息：直接跳过，
            # 不产出 {"parts": []}——Anthropic/Bedrock 适配器对空 blocks
            # 均有防御（补空文本块），此处对齐，避免向 API 发送空内容块。
            if not parts:
                continue

            # 连续同角色合并
            if contents and contents[-1]["role"] == gemini_role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": gemini_role, "parts": parts})

        return contents

    @staticmethod
    def _convert_tools(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """OpenAI tools -> Gemini functionDeclarations"""
        funcs = []
        for name, description, parameters in GeminiProviderAdapter._iter_tool_specs(tools):
            funcs.append({
                "name": name,
                "description": description,
                "parameters": parameters,
            })
        return [{"functionDeclarations": funcs}]

    @classmethod
    def _convert_tool_choice(cls, tool_choice: Any) -> Dict[str, Any]:
        """OpenAI tool_choice -> Gemini tool_config"""
        if isinstance(tool_choice, str):
            return {"functionCallingConfig": {"mode": cls.TOOL_CHOICE_MODE_MAP.get(tool_choice, "AUTO")}}
        if isinstance(tool_choice, dict):
            tc_type = tool_choice.get("type", "auto")
            config: Dict[str, Any] = {
                "functionCallingConfig": {"mode": cls.TOOL_CHOICE_MODE_MAP.get(tc_type, "AUTO")}
            }
            if tc_type == "function":
                func = tool_choice.get("function", {})
                config["functionCallingConfig"]["allowedFunctionNames"] = [func.get("name", "")]
            return config
        return {"functionCallingConfig": {"mode": "AUTO"}}
