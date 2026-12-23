"""JSON 输出解析器。

从 LLM 响应中提取 JSON 数据，支持：
- 裸 JSON（如 {"key": "value"}）
- ```json 代码块包裹的 JSON
- 多个围栏块时跳过不能解析的块
- 正文里夹带的对象或数组
- 流式增量解析

围栏内容用 JSONDecoder.raw_decode 解码，避免 JSON 字符串内部的三反引号
把块提前截断。闭合围栏必须出现在该值之后。已闭合但不是单个 JSON 值的
json 围栏整段屏蔽，裸扫描不再进入。截断的对象或数组视为未完成，不向内部取子值。
"""
import json
from typing import Any, AsyncIterator, List, Optional, Tuple, Union

from .base import BaseOutputParser
from ..types import AssistantMessage, AssistantMessageChunk


_FENCE = "```"
# 语言标记里常见的字符。空格、换行和左花括号都会结束标记。
_FENCE_LANG_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_+#-"
)
_JSON_WS = set(" \t\n\r")
_JSON_LITERALS = ("true", "false", "null")
# 数字在这些尾巴上还可能被后续 chunk 补全：1. / 1e / 1e+ / 1E-。
_INCOMPLETE_NUMBER_TAILS = frozenset({".", "e", "E", "e+", "e-", "E+", "E-"})


def _skip_ws(text: str, index: int) -> int:
    """跳过 JSON 允许的空白。"""
    length = len(text)
    while index < length and text[index] in _JSON_WS:
        index += 1
    return index


def _is_json_fence_lang(lang: str) -> bool:
    """空标记和 json（大小写不敏感）都按 JSON 围栏处理。"""
    return lang == "" or lang.lower() == "json"


def _closed_token(tail: str) -> Optional[str]:
    """去掉尾部空白后的记号。中间夹了空白就不是被截断的字面量或数字。"""
    core = tail.rstrip(" \t\n\r")
    if any(ch in _JSON_WS for ch in core):
        return None
    return core


def _is_cut_off_literal(core: str) -> bool:
    """core 是 true / false / null 没写完的前缀。"""
    for word in _JSON_LITERALS:
        if word.startswith(core) and len(core) < len(word):
            return True
    return False


def _is_cut_off_number(text: str, pos: int, core: str) -> bool:
    """数字停在 1. / 1e / 1e+ 这类还能补一位的位置。"""
    if core not in _INCOMPLETE_NUMBER_TAILS or pos <= 0:
        return False
    return text[pos - 1].isdigit()


def _is_incomplete_json(text: str, err: json.JSONDecodeError) -> bool:
    """当前缓冲是否只是还没写完的 JSON，而不是已经确定非法。

    截断型错误要整段留下：后面为空、字符串未闭合、转义写到一半、缺收尾符、
    Expecting value 且尾巴是 true/false/null 的前缀，以及未完成的数字
    （- / 1. / 1e / 1e+）。这类失败不能再向容器内部取子值。
    未结束的字符串必须继续等待：字符串里的 ``` 不能当成围栏结束。
    """
    if err.msg.startswith("Unterminated string"):
        return True
    tail = text[err.pos:]
    if tail.strip() == "":
        return True
    if err.msg.startswith("Invalid \\u") or err.msg.startswith("Invalid \\escape"):
        if '"' not in tail and len(tail) <= 6:
            return True
    core = _closed_token(tail)
    if core:
        if err.msg.startswith("Expecting value") and (
            core == "-" or _is_cut_off_literal(core)
        ):
            return True
        if _is_cut_off_number(text, err.pos, core):
            return True
    return False


def _read_fence_opener(
    text: str, pos: int, *, at_end: bool
) -> Tuple[str, str, int]:
    """识别 ``` 开头的围栏。

    返回:
        ("ok", lang, content_start)
        ("wait", "", 0)  标记本身还没写完（例如 ```js 后面还会接成 ```json）
        ("no", "", 0)
    """
    if not text.startswith(_FENCE, pos):
        return ("no", "", 0)

    index = pos + len(_FENCE)
    length = len(text)
    if index >= length:
        if at_end:
            return ("ok", "", index)
        return ("wait", "", 0)

    lang_start = index
    while index < length and text[index] in _FENCE_LANG_CHARS:
        index += 1
    # 缓冲停在标记字符上时，后面还可能补上 json 的剩余字母。
    if index >= length and not at_end:
        return ("wait", "", 0)

    lang = text[lang_start:index]
    while index < length and text[index] in " \t":
        index += 1
    if index >= length and not at_end:
        return ("wait", "", 0)

    if index < length and text[index] == "\r":
        index += 1
        if index >= length and not at_end:
            return ("wait", "", 0)
        if index < length and text[index] == "\n":
            index += 1
    elif index < length and text[index] == "\n":
        index += 1

    return ("ok", lang, index)


def _closer_after_value(text: str, value_end: int) -> Optional[int]:
    """值之后若只隔着空白就有闭合围栏，返回闭合围栏之后的位置。"""
    index = _skip_ws(text, value_end)
    if text.startswith(_FENCE, index):
        return index + len(_FENCE)
    return None


def _inspect_fence(
    text: str,
    fence_at: int,
    decoder: json.JSONDecoder,
    *,
    at_end: bool,
) -> Tuple[Any, ...]:
    """查看 fence_at 处的围栏。

    返回:
        ("value", value, end_index)  完整 JSON 围栏
        ("skip", end_index, mask)    跳过已闭合、但不是单个 JSON 值的围栏。
                                     mask 为 True 时，裸 JSON 扫描不再进入该区间
                                     （其他语言的代码块，以及无效的 json 围栏）。
        ("wait",)                    流里还没写完
        ("miss",)                    这个 opener 不消耗，从后面继续找
    """
    kind, lang, content_start = _read_fence_opener(text, fence_at, at_end=at_end)
    if kind == "wait":
        return ("wait",)
    if kind != "ok":
        return ("miss",)

    if not _is_json_fence_lang(lang):
        close = text.find(_FENCE, content_start)
        if close < 0:
            if at_end:
                return ("skip", len(text), True)
            return ("wait",)
        return ("skip", close + len(_FENCE), True)

    if content_start >= len(text):
        return ("miss",) if at_end else ("wait",)

    json_start = _skip_ws(text, content_start)
    if json_start >= len(text):
        return ("miss",) if at_end else ("wait",)

    try:
        value, value_end = decoder.raw_decode(text, json_start)
    except json.JSONDecodeError as exc:
        # 字符串还没结束时不能去找 ```，它可能就在字符串里面。
        if not at_end and _is_incomplete_json(text, exc):
            return ("wait",)
        close = text.find(_FENCE, content_start)
        if close < 0:
            return ("miss",) if at_end else ("wait",)
        # 围栏已经闭合，但里面不是一个 JSON 值：整段屏蔽，避免裸扫描捞到内部对象。
        return ("skip", close + len(_FENCE), True)

    closer_end = _closer_after_value(text, value_end)
    if closer_end is not None:
        return ("value", value, closer_end)

    # JSON 值已经完整，但闭合围栏还没出现：流式场景继续等。
    if _skip_ws(text, value_end) >= len(text):
        return ("miss",) if at_end else ("wait",)

    close = text.find(_FENCE, value_end)
    if close < 0:
        return ("miss",) if at_end else ("wait",)
    # 值后面还有别的内容，围栏不是单个 JSON 值，同样整段屏蔽。
    return ("skip", close + len(_FENCE), True)


def _first_fenced_json(
    text: str, decoder: json.JSONDecoder
) -> Tuple[bool, Any, List[Tuple[int, int]]]:
    """按顺序返回第一个可解析的 JSON 围栏。

    同时收集被屏蔽的已闭合围栏，避免裸扫描进入代码块或无效 json 围栏。
    """
    spans: List[Tuple[int, int]] = []
    pos = 0
    length = len(text)
    while pos < length:
        fence_at = text.find(_FENCE, pos)
        if fence_at < 0:
            break
        result = _inspect_fence(text, fence_at, decoder, at_end=True)
        kind = result[0]
        if kind == "value":
            return True, result[1], spans
        if kind == "skip":
            end = result[1]
            if end <= fence_at:
                end = fence_at + len(_FENCE)
            if result[2]:
                spans.append((fence_at, end))
            pos = end
            continue
        pos = fence_at + len(_FENCE)
    return False, None, spans


def _covered(index: int, spans: List[Tuple[int, int]]) -> bool:
    for start, end in spans:
        if start <= index < end:
            return True
    return False


def _failed_container_resume(text: str, start: int, *, at_end: bool) -> Optional[int]:
    """确定非法的容器从哪里继续扫。

    按字符串和括号深度跳过配好的 {...} / [...]，避免从它内部捞子对象。
    括号还没配对时：流未结束就返回 None（继续等），流结束则只前进一步。
    中途遇到对不上的收尾符时无法确认区间，同样只前进一步。
    """
    if start >= len(text) or text[start] not in "{[":
        return start + 1
    stack = ["}" if text[start] == "{" else "]"]
    in_string = False
    escape = False
    index = start + 1
    length = len(text)
    while index < length:
        ch = text[index]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in "}]":
            if ch != stack[-1]:
                return start + 1
            stack.pop()
            if not stack:
                return index + 1
        index += 1
    if not at_end:
        return None
    return start + 1


def _first_bare_container(
    text: str,
    decoder: json.JSONDecoder,
    spans: List[Tuple[int, int]],
) -> Any:
    """从正文里取第一个合法的 JSON 对象或数组。

    截断的对象或数组直接放弃，不再向里面找子节点。已经确定非法的容器
    跳过自身区间，以便后面的合法对象仍能被取到。
    """
    index = 0
    length = len(text)
    while index < length:
        if text[index] in "{[" and not _covered(index, spans):
            try:
                value, _end = decoder.raw_decode(text, index)
            except json.JSONDecodeError as exc:
                if _is_incomplete_json(text, exc):
                    return None
                resume = _failed_container_resume(text, index, at_end=True)
                index = index + 1 if resume is None or resume <= index else resume
                continue
            return value
        index += 1
    return None


def _find_container(text: str, start: int) -> int:
    obj = text.find("{", start)
    arr = text.find("[", start)
    if obj < 0:
        return arr
    if arr < 0:
        return obj
    return obj if obj < arr else arr


def _next_stream_value(
    buffer: str,
    decoder: json.JSONDecoder,
    *,
    at_end: bool,
) -> Tuple[Any, ...]:
    """从当前缓冲取出下一个完整值。

    返回 ("yield", value, rest)、("skip", rest) 或 ("wait",)。
    裸标量不在这里解析，留给流结束时一次性解码，避免把分片数字截断。
    截断的对象或数组即使流已经结束也整段留下，不向内部取子值。
    """
    if not buffer:
        return ("wait",)

    index = 0
    if buffer[0] in "{[":
        try:
            value, end = decoder.raw_decode(buffer)
        except json.JSONDecodeError as exc:
            # 未写完的对象/数组要整段留下。此时不能再向后找围栏或子节点，
            # 否则字符串内部的 ``` 会被当成代码块，截断流也会吐出内部对象。
            if _is_incomplete_json(buffer, exc):
                return ("wait",)
            resume = _failed_container_resume(buffer, 0, at_end=at_end)
            if resume is None:
                return ("wait",)
            index = resume
        else:
            return ("yield", value, buffer[end:])

    length = len(buffer)
    while index < length:
        fence_at = buffer.find(_FENCE, index)
        brace_at = _find_container(buffer, index)
        if fence_at < 0 and brace_at < 0:
            return ("wait",)

        if fence_at >= 0 and (brace_at < 0 or fence_at <= brace_at):
            result = _inspect_fence(buffer, fence_at, decoder, at_end=at_end)
            kind = result[0]
            if kind == "wait":
                return ("wait",)
            if kind == "value":
                return ("yield", result[1], buffer[result[2]:])
            if kind == "skip":
                return ("skip", buffer[result[1]:])
            index = fence_at + len(_FENCE)
            continue

        try:
            value, end = decoder.raw_decode(buffer, brace_at)
        except json.JSONDecodeError as exc:
            if _is_incomplete_json(buffer, exc):
                return ("wait",)
            resume = _failed_container_resume(buffer, brace_at, at_end=at_end)
            if resume is None:
                return ("wait",)
            index = brace_at + 1 if resume <= brace_at else resume
            continue
        return ("yield", value, buffer[end:])

    return ("wait",)


def _drain(
    buffer: str,
    decoder: json.JSONDecoder,
    *,
    at_end: bool,
) -> Tuple[str, List[Any]]:
    """尽可能取出缓冲中已经完整的值，返回剩余文本和值列表。"""
    values: List[Any] = []
    while buffer:
        stripped = buffer.lstrip()
        if not stripped:
            return "", values
        action = _next_stream_value(stripped, decoder, at_end=at_end)
        kind = action[0]
        if kind == "wait":
            return stripped, values
        if kind == "yield":
            new_buffer = action[2]
            if len(new_buffer) >= len(stripped):
                return stripped, values
            values.append(action[1])
            buffer = new_buffer
            continue
        if kind == "skip":
            new_buffer = action[1]
            if len(new_buffer) >= len(stripped):
                return stripped, values
            buffer = new_buffer
            continue
        return stripped, values
    return "", values


class JsonOutputParser(BaseOutputParser):
    """JSON 输出解析器。"""

    async def parse(self, llm_output: Union[str, AssistantMessage]) -> Any:
        """解析 LLM 输出中的 JSON。

        先尝试把全文当作 JSON。失败后按顺序检查围栏代码块，跳过不能解析的块，
        返回第一个合法 JSON 值。仍没有时，再从正文里扫描第一个对象或数组。

        Args:
            llm_output: AssistantMessage 或 content 字符串

        Returns:
            解析后的 JSON 数据，解析失败返回 None
        """
        text = self._extract_content(llm_output)
        if not text:
            return None
        stripped = text.strip()
        if not stripped:
            return None

        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            pass

        decoder = json.JSONDecoder()
        found, value, spans = _first_fenced_json(text, decoder)
        if found:
            return value
        return _first_bare_container(text, decoder, spans)

    async def stream_parse(
        self, streaming_inputs: AsyncIterator
    ) -> AsyncIterator[Any]:
        """流式解析 JSON。

        逐个提取完整对象、数组或围栏块，保留未完成的尾部。
        裸标量在流结束时解析，以免过早截断分片中的数字。
        正文中的对象和数组不要求包在围栏里。围栏内的 JSON 字符串可以包含三反引号；
        闭合围栏尚未到达时不产出该值。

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
            buffer, values = _drain(buffer, decoder, at_end=False)
            for value in values:
                yield value

        buffer, values = _drain(buffer, decoder, at_end=True)
        for value in values:
            yield value

        tail = buffer.strip()
        if tail:
            try:
                yield decoder.decode(tail)
            except json.JSONDecodeError:
                pass
