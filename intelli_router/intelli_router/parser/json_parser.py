"""JSON 输出解析器。

从 LLM 响应中提取 JSON 数据，支持：
- 裸 JSON（如 {"key": "value"}）
- ```json 代码块包裹的 JSON
- 流式增量解析
"""
import json
import re
from typing import Any, AsyncIterator, Union

from .base import BaseOutputParser
from ..types import AssistantMessage, AssistantMessageChunk


# Regex to extract content from ```json ... ``` code blocks.
# 兼容常见变体：```json 后不换行（同行）、大写 ```JSON、无语言标记的裸 ``` 块；
# [ \t]*\r?\n? 允许标记后跟空格 / CRLF / LF / 无换行。
# 注意：```python 等其他语言标记的块虽可能被当作"裸块"匹配到，
# 但其内容不是合法 JSON，json.loads 失败后会返回 None，不会被误解析。
_JSON_CODE_BLOCK_RE = re.compile(
    r"```(?:json)?[ \t]*\r?\n?(.*?)```", re.DOTALL | re.IGNORECASE
)


class JsonOutputParser(BaseOutputParser):
    """JSON 输出解析器。"""

    async def parse(self, llm_output: Union[str, AssistantMessage]) -> Any:
        """解析 LLM 输出中的 JSON。

        Args:
            llm_output: AssistantMessage 或 content 字符串

        Returns:
            解析后的 JSON 数据，解析失败返回 None
        """
        text = self._extract_content(llm_output)
        if not text:
            return None

        # 尝试提取 ```json 代码块
        match = _JSON_CODE_BLOCK_RE.search(text)
        if match:
            json_str = match.group(1).strip()
        else:
            json_str = text.strip()

        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            return None

    async def stream_parse(
        self, streaming_inputs: AsyncIterator
    ) -> AsyncIterator[Any]:
        """流式解析 JSON。

        逐个提取完整对象、数组或围栏块，保留未完成的尾部。
        裸标量在流结束时解析，以免过早截断分片中的数字。

        Args:
            streaming_inputs: AsyncIterator[AssistantMessageChunk]

        Yields:
            解析出的 JSON 值。
        """
        buffer = ""
        decoder = json.JSONDecoder()

        async for chunk in streaming_inputs:
            if not isinstance(chunk, AssistantMessageChunk) or not chunk.content:
                continue
            buffer += chunk.content

            while buffer:
                buffer = buffer.lstrip()
                if buffer.startswith(("{", "[")):
                    try:
                        value, end = decoder.raw_decode(buffer)
                    except json.JSONDecodeError:
                        # A bracketed prose prefix may precede a complete JSON fence.
                        pass
                    else:
                        buffer = buffer[end:]
                        yield value
                        continue

                match = _JSON_CODE_BLOCK_RE.search(buffer)
                if not match:
                    break
                buffer = buffer[match.end():]
                try:
                    value = decoder.decode(match.group(1).strip())
                except json.JSONDecodeError:
                    continue
                yield value

        if buffer:
            try:
                yield decoder.decode(buffer.strip())
            except json.JSONDecodeError:
                pass
