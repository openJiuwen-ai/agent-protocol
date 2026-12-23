"""输出解析器单元测试。"""
import pytest
from intelli_router.parser import JsonOutputParser, MarkdownOutputParser
from intelli_router.types import AssistantMessage, AssistantMessageChunk


class TestJsonOutputParser:
    """JsonOutputParser 测试。"""

    @pytest.mark.asyncio
    async def test_parse_bare_json(self):
        parser = JsonOutputParser()
        result = await parser.parse('{"key": "value", "num": 42}')
        assert result == {"key": "value", "num": 42}

    @pytest.mark.asyncio
    async def test_parse_json_codeblock(self):
        parser = JsonOutputParser()
        text = "Some text\n```json\n{\"name\": \"test\"}\n```\nmore text"
        result = await parser.parse(text)
        assert result == {"name": "test"}

    @pytest.mark.asyncio
    async def test_parse_from_assistant_message(self):
        parser = JsonOutputParser()
        msg = AssistantMessage(content='{"hello": "world"}')
        result = await parser.parse(msg)
        assert result == {"hello": "world"}

    @pytest.mark.asyncio
    async def test_parse_invalid_json(self):
        parser = JsonOutputParser()
        result = await parser.parse("not json")
        assert result is None

    @pytest.mark.asyncio
    async def test_parse_empty(self):
        parser = JsonOutputParser()
        assert await parser.parse("") is None
        assert await parser.parse(None) is None

    @pytest.mark.asyncio
    async def test_stream_parse_incremental(self):
        parser = JsonOutputParser()

        async def stream():
            yield AssistantMessageChunk(content='{"key": "val')
            yield AssistantMessageChunk(content='ue"}')

        results = []
        async for r in parser.stream_parse(stream()):
            results.append(r)

        assert len(results) >= 1
        assert results[-1] == {"key": "value"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("chunks", [
        ('{"first":"} ```"}{"second":2}[3]',),
        ('{"first":"} ', '```"}{"sec', 'ond":2}[', '3]'),
    ])
    async def test_stream_parse_drains_every_complete_container(self, chunks):
        async def stream():
            for content in chunks:
                yield AssistantMessageChunk(content=content)

        results = [item async for item in JsonOutputParser().stream_parse(stream())]
        assert results == [{"first": "} ```"}, {"second": 2}, [3]]

    @pytest.mark.asyncio
    async def test_stream_parse_yields_complete_values_before_reading_more(self):
        async def stream():
            yield AssistantMessageChunk(content='intro\n```python\nx = 1\n```')
            yield AssistantMessageChunk(content='```JSON\n{"a":1}\n```{"b":2}{"c":')
            pytest.fail("Complete values must be yielded before requesting another chunk")

        results = JsonOutputParser().stream_parse(stream())
        try:
            assert await results.__anext__() == {"a": 1}
            assert await results.__anext__() == {"b": 2}
        finally:
            await results.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("tail", "expected"), [
        (("[intent] answer: ```js", "on\n[2]\n```"), [{"a": 1}, [2]]),
        (("{note} ```json\n[3]\n```",), [{"a": 1}, [3]]),
        (('{"unfinished":',), [{"a": 1}]),
        (("1", "2"), [{"a": 1}, 12]),
    ])
    async def test_stream_parse_handles_final_tail(self, tail, expected):
        async def stream():
            for content in ('{"a":1}', *tail):
                yield AssistantMessageChunk(content=content)

        assert [item async for item in JsonOutputParser().stream_parse(stream())] == expected

    # ---- PR #358 review fix: ```json 代码块变体 ----

    @pytest.mark.asyncio
    async def test_parse_json_codeblock_same_line(self):
        """```json 标记后不换行（同行）也能提取。"""
        parser = JsonOutputParser()
        result = await parser.parse('```json {"a": 1}```')
        assert result == {"a": 1}

    @pytest.mark.asyncio
    async def test_parse_json_codeblock_uppercase_marker(self):
        """```JSON 大写标记也能提取（大小写不敏感）。"""
        parser = JsonOutputParser()
        result = await parser.parse('```JSON\n{"a": 1}\n```')
        assert result == {"a": 1}

    @pytest.mark.asyncio
    async def test_parse_bare_codeblock_without_marker(self):
        """无语言标记的裸 ``` 块也能提取。"""
        parser = JsonOutputParser()
        result = await parser.parse('```\n{"a": 1}\n```')
        assert result == {"a": 1}

    @pytest.mark.asyncio
    async def test_parse_json_codeblock_with_surrounding_text(self):
        """经典 ```json 块（含前后文本）行为不变。"""
        parser = JsonOutputParser()
        result = await parser.parse('前缀\n```json\n{"a": 1}\n```\n后缀')
        assert result == {"a": 1}

    @pytest.mark.asyncio
    async def test_parse_python_codeblock_not_json(self):
        """```python 等其他语言标记的块不被当作 JSON 解析成功。"""
        parser = JsonOutputParser()
        assert await parser.parse('```python\nx = 1\n```') is None
        assert await parser.parse('```python\ncode\n```') is None
        assert await parser.parse('```python\ndata = {"a": 1}\n```') is None
        assert await parser.parse('```javascript\n{"a": 1}\n```') is None
        assert await parser.parse('```js\n[1, 2]\n```') is None

    # ---- 围栏扫描、字符串内三反引号、正文裸 JSON ----

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text,expected", [
        (
            '```python\nprint("hi")\n```\n```json\n{"a": 1}\n```',
            {"a": 1},
        ),
        (
            '```python\nx = 1\n```\n```\n[1, 2]\n```',
            [1, 2],
        ),
        (
            '```python\ncode\n```\n```JSON\n{"a": 1}\n```',
            {"a": 1},
        ),
        (
            '```python\ncode\r\n```\r\n```json\r\n{"a": 1}\r\n```',
            {"a": 1},
        ),
        (
            '```json\nnot json\n```\n```json\n{"ok": true}\n```',
            {"ok": True},
        ),
        (
            'intro\n```python\ndata = {"x": 1}\n```\nAnswer: {"y": 2}',
            {"y": 2},
        ),
    ])
    async def test_parse_skips_non_json_fences(self, text, expected):
        """前置非 JSON 围栏不会挡住后面的 JSON 围栏或正文对象。"""
        assert await JsonOutputParser().parse(text) == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text,expected", [
        (
            '```json\n{"code": "```py\\npass\\n```"}\n```',
            {"code": "```py\npass\n```"},
        ),
        (
            '```json {"code": "```py\\npass\\n```"}```',
            {"code": "```py\npass\n```"},
        ),
        (
            '```JSON\n{"text": "before ``` after"}\n```',
            {"text": "before ``` after"},
        ),
        (
            '```\n{"code": "```"}\n```',
            {"code": "```"},
        ),
        (
            '```json\n{"first": "} ```", "items": [1, 2]}\n```',
            {"first": "} ```", "items": [1, 2]},
        ),
    ])
    async def test_parse_fence_keeps_backticks_inside_strings(self, text, expected):
        """JSON 字符串内部的三反引号不会截断围栏。"""
        assert await JsonOutputParser().parse(text) == expected

    @pytest.mark.asyncio
    async def test_parse_fenced_null_does_not_fall_through(self):
        """围栏里的 JSON null 是合法值，不能再去扫后面的对象。"""
        text = '```json\nnull\n```{"a": 1}'
        assert await JsonOutputParser().parse(text) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text,expected", [
        ('结果如下：{"status": "ok", "count": 2}，请查收。', {"status": "ok", "count": 2}),
        ("Answer: [1, 2, 3]", [1, 2, 3]),
        ('Answer: {"items": [1, {"k": "v"}]}', {"items": [1, {"k": "v"}]}),
        ("Answer: {}", {}),
        ("Answer: []", []),
        ('hello [world] {"ok": true}', {"ok": True}),
        ('note "{" then {"a": 1}', {"a": 1}),
        ('Answer: {"a": 1} {"b": 2}', {"a": 1}),
        ('  名称：{"名称": "测试"}  ', {"名称": "测试"}),
    ])
    async def test_parse_prose_wrapped_container(self, text, expected):
        """没有围栏时，从正文里提取第一个对象或数组。"""
        parser = JsonOutputParser()
        assert await parser.parse(text) == expected
        assert await parser.parse(AssistantMessage(content=text)) == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", [
        "not json",
        "hello [world]",
        "Answer: 42",
        "   ",
        "```python\ndata = {\"a\": 1}\n```",
        'Answer: {"unfinished":',
    ])
    async def test_parse_without_json_container_returns_none(self, text):
        assert await JsonOutputParser().parse(text) is None

    @pytest.mark.asyncio
    async def test_stream_parse_prose_containers(self):
        parser = JsonOutputParser()

        async def stream():
            yield AssistantMessageChunk(content='Answer: {"a":')
            yield AssistantMessageChunk(content=' 1} tail [2, 3]')

        assert [item async for item in parser.stream_parse(stream())] == [
            {"a": 1},
            [2, 3],
        ]

    @pytest.mark.asyncio
    async def test_stream_parse_prose_yields_before_next_chunk(self):
        async def stream():
            yield AssistantMessageChunk(content='Answer: {"a": 1} then [2]')
            pytest.fail("Complete values must be yielded before requesting another chunk")

        results = JsonOutputParser().stream_parse(stream())
        try:
            assert await results.__anext__() == {"a": 1}
            assert await results.__anext__() == [2]
        finally:
            await results.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("chunks,expected", [
        (('结果如下：{"status": "ok", "count": 2}，请查收。',), [{"status": "ok", "count": 2}]),
        (("Answer: [1, 2, 3]",), [[1, 2, 3]]),
        (('Answer: {"unfinished":',), []),
        (("hello [world]",), []),
        (("not json",), []),
        (
            ('```python\ndata = {"x": 1}\n```\n```json\n{"y": 2}\n```',),
            [{"y": 2}],
        ),
        (
            ('```json\n{"a": 1}\n', '```'),
            [{"a": 1}],
        ),
        (
            ('```json\n{"code": "```', 'py\\npass\\n```"}', '\n```'),
            [{"code": "```py\npass\n```"}],
        ),
        (
            ('```json\nnull\n```{"a": 1}',),
            [None, {"a": 1}],
        ),
    ])
    async def test_stream_parse_prose_and_inner_backticks(self, chunks, expected):
        async def stream():
            for content in chunks:
                yield AssistantMessageChunk(content=content)

        assert [item async for item in JsonOutputParser().stream_parse(stream())] == expected

    @pytest.mark.asyncio
    async def test_stream_parse_waits_for_closing_fence(self):
        """JSON 已经完整但闭合围栏还没到时，不提前产出。"""
        seen_closer = False

        async def stream():
            nonlocal seen_closer
            yield AssistantMessageChunk(content='```json\n{"a": 1}\n')
            seen_closer = True
            yield AssistantMessageChunk(content='```')

        results = JsonOutputParser().stream_parse(stream())
        try:
            assert await results.__anext__() == {"a": 1}
            assert seen_closer is True
        finally:
            await results.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text,expected", [
        ('```json\n{"code": "```py\\npass\\n```"}\n```', [{"code": "```py\npass\n```"}]),
        ('```json {"code": "```"}```', [{"code": "```"}]),
        ('{"first":"} ```"}{"second":2}[3]', [{"first": "} ```"}, {"second": 2}, [3]]),
        ('[intent] answer: ```json\n[2]\n```', [[2]]),
        ('{note} ```json\n[3]\n```', [[3]]),
        ('Answer: {"a": 1}', [{"a": 1}]),
        ('结果如下：{"status": "ok", "count": 2}，请查收。', [{"status": "ok", "count": 2}]),
        ('```python\nprint(1)\n```\n```JSON\n{"a":1}\n```{"b":2}', [{"a": 1}, {"b": 2}]),
        ("12", [12]),
        ('{"a":1}12', [{"a": 1}, 12]),
        ('{"a": [1], "b": true}', [{"a": [1], "b": True}]),
        ('{"a": [1], "b": false}', [{"a": [1], "b": False}]),
        ('{"a": [1], "b": null}', [{"a": [1], "b": None}]),
        ('{"a": [1], "b": 1.5}', [{"a": [1], "b": 1.5}]),
        ('{"a": [1], "b": -2}', [{"a": [1], "b": -2}]),
        ('{"a": [1], "b": 1e2}', [{"a": [1], "b": 100.0}]),
        ('{"a": {"b": 2}}', [{"a": {"b": 2}}]),
        ('{"items": [{"id": 1}, {"id": 2}]}', [{"items": [{"id": 1}, {"id": 2}]}]),
        ('{note} {"ok": 1}', [{"ok": 1}]),
        ('prefix {note} then {"ok": 1}', [{"ok": 1}]),
        ('```json\n{"a": {"b": 2}\n```', []),
        ('```json\n[1, [2]\n```', []),
        ('before ```json\nnot json {"k": 1}\n``` after', []),
        ('```json\n{"a": 1}\n``` extra {"z": 9}', [{"a": 1}, {"z": 9}]),
    ])
    async def test_stream_parse_arbitrary_chunk_splits(self, text, expected):
        """任意切分都不能截断字符串内的围栏，也不能打散裸标量。"""
        parser = JsonOutputParser()
        for size in range(1, len(text) + 1):
            async def stream(split=size):
                for index in range(0, len(text), split):
                    yield AssistantMessageChunk(content=text[index:index + split])

            got = [item async for item in parser.stream_parse(stream())]
            assert got == expected, "split size %s produced %r" % (size, got)

    # ---- MR !491：截断容器不向内取值、非法容器跳过、废弃 json 围栏屏蔽 ----

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text,expected", [
        ('{"a": {"b": 2}', None),
        ('{"items": [{"id": 1}, {"id": 2', None),
        ('{"a": {"b": 1}, "c": tru', None),
        ('{"a": {"b": 1}, "c": fals', None),
        ('{"a": {"b": 1}, "c": nu', None),
        ('{"a": {"b": 1}, "c": t', None),
        ('{"a": {"b": 1}, "c": f', None),
        ('{"a": {"b": 1}, "c": n', None),
        ('{"a": tru', None),
        ('{"a": -', None),
        ('{"a": 1.', None),
        ('{"a": 1e', None),
        ('{"a": 1e+', None),
        ('{"a": 1e-', None),
        ('{"a": 1E', None),
        ('[1, [2]', None),
        ('Answer: {"unfinished":', None),
        ('```json\n{"a": {"b": 2}\n```', None),
        ('```json\n[1, [2]\n```', None),
        ('before ```json\nnot json {"k": 1}\n``` after', None),
        ('```\n{"a": {"b": 2}\n```', None),
        ('```\n[1, [2]\n```', None),
        ('Result: {"a": 1}', {"a": 1}),
        ('text [1, 2] end', [1, 2]),
        ('Here is ```json\n{"x":1}\n```', {"x": 1}),
        ('```python\n{"x": 1}\n```\n```json\n{"y": 2}\n```', {"y": 2}),
        ('prefix {note} then {"ok": 1}', {"ok": 1}),
        ('{note {"inner": 1}} {"ok": 1}', {"ok": 1}),
        ('```json\nnot json {"k": 1}\n``` {"z": 9}', {"z": 9}),
        ('```json\nnot json\n```\n```json\n{"ok": true}\n```', {"ok": True}),
        ('```json\nnull\n```{"a": 1}', None),
    ])
    async def test_parse_truncated_container_and_masked_fence(self, text, expected):
        """截断容器和无效 json 围栏不返回内部子值；后面的合法值仍可取到。"""
        assert await JsonOutputParser().parse(text) == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("chunks,expected", [
        (('{"a": [1], "b": tru', 'e}'), [{"a": [1], "b": True}]),
        (('{"a": [1], "b": fals', 'e}'), [{"a": [1], "b": False}]),
        (('{"a": [1], "b": nu', 'll}'), [{"a": [1], "b": None}]),
        (('{"a": [1], "b": n', 'ull}'), [{"a": [1], "b": None}]),
        (('{"a": [1], "b": t', 'rue}'), [{"a": [1], "b": True}]),
        (('{"a": [1], "b": f', 'alse}'), [{"a": [1], "b": False}]),
        (('{"a": {"b": 2}',), []),
        (('{"items": [{"id": 1}, {"id": 2',), []),
        (('{"a": {"b": 1}, "c": tru',), []),
        (('{"a": {"b": 1}, "c": fals',), []),
        (('{"a": {"b": 1}, "c": nu',), []),
        (('{"a": {"b": 1}, "c": 1.',), []),
        (('{"a": {"b": 1}, "c": -',), []),
        (('{"a": {"b": 1}, "c": 1e',), []),
        (('{"a": {"b": 1}, "c": 1e+',), []),
        (('{"a": [1], "b": 1.', '5}'), [{"a": [1], "b": 1.5}]),
        (('{"a": [1], "b": -', '2}'), [{"a": [1], "b": -2}]),
        (('{"a": [1], "b": 1e', '2}'), [{"a": [1], "b": 100.0}]),
        (('{"a": [1], "b": 1e+', '1}'), [{"a": [1], "b": 10.0}]),
        (('{"a": [1], "b": 1E-', '1}'), [{"a": [1], "b": 0.1}]),
        (('```json\n{"a": {"b": 2}\n```',), []),
        (('```json\n[1, [2]\n```',), []),
        (('before ```json\nnot json {"k": 1}\n``` after',), []),
        (('```\n{"a": {"b": 2}\n```',), []),
        (('```json\nnot json {"k": 1}\n``` {"z": 9}',), [{"z": 9}]),
        (('prefix {note} then {"ok": 1}',), [{"ok": 1}]),
        (('{note} {"ok": 1}',), [{"ok": 1}]),
        (('{note {"inner": 1}} {"ok": 1}',), [{"ok": 1}]),
        (('{"a": ', '1}'), [{"a": 1}]),
        (('Result: {"a"', ': 1}'), [{"a": 1}]),
        (('{"a": 1}{"b":', ' 2}'), [{"a": 1}, {"b": 2}]),
        (('[1, ', '2]'), [[1, 2]]),
        (('```json\n{"a": 1', '}\n```'), [{"a": 1}]),
        (('{"a": 1, "b": "tru', 'nc"}'), [{"a": 1, "b": "trunc"}]),
        (('text {"a": 1', '} more'), [{"a": 1}]),
        (('{"a": 1, "b": nu', 'll}'), [{"a": 1, "b": None}]),
        (('```json\n{"a": 1}\n``` extra {"z": 9}',), [{"a": 1}, {"z": 9}]),
        (('```python\n{"x": 1}\n```\n```json\n{"y": 2}\n```',), [{"y": 2}]),
        (('Here is ```json\n{"x":1}\n```',), [{"x": 1}]),
        (('```json\nnull\n```{"a": 1}',), [None, {"a": 1}]),
    ])
    async def test_stream_parse_truncated_literal_and_masked_fence(self, chunks, expected):
        """字面量分片要等齐顶层值；截断流和废弃 json 围栏不吐出内部子对象。"""
        async def stream():
            for content in chunks:
                yield AssistantMessageChunk(content=content)

        assert [item async for item in JsonOutputParser().stream_parse(stream())] == expected


class TestMarkdownOutputParser:
    """MarkdownOutputParser 测试。"""

    @pytest.mark.asyncio
    async def test_parse_headers(self):
        parser = MarkdownOutputParser()
        md = await parser.parse("# Title\n\n## Section")
        assert md is not None
        assert len(md.headers) == 2
        assert md.headers[0]["level"] == "1"
        assert md.headers[0]["title"] == "Title"

    @pytest.mark.asyncio
    async def test_parse_code_block(self):
        parser = MarkdownOutputParser()
        md = await parser.parse("```python\nprint('hello')\n```")
        assert md is not None
        assert len(md.code_blocks) == 1
        assert md.code_blocks[0]["language"] == "python"
        assert "print" in md.code_blocks[0]["code"]

    @pytest.mark.asyncio
    async def test_parse_links_and_images(self):
        parser = MarkdownOutputParser()
        md = await parser.parse("[link](http://x.com) ![img](http://y.png)")
        assert md is not None
        assert len(md.links) == 1
        assert md.links[0]["url"] == "http://x.com"
        assert len(md.images) == 1
        assert md.images[0]["url"] == "http://y.png"

    @pytest.mark.asyncio
    async def test_parse_empty(self):
        parser = MarkdownOutputParser()
        assert await parser.parse("") is None
        assert await parser.parse(None) is None

    @pytest.mark.asyncio
    async def test_parse_from_assistant_message(self):
        parser = MarkdownOutputParser()
        msg = AssistantMessage(content="# Hello")
        md = await parser.parse(msg)
        assert md is not None
        assert len(md.headers) == 1

    # ---- PR #358 review fix: 行内 code 与围栏块分离 ----

    @pytest.mark.asyncio
    async def test_parse_inline_code(self):
        """普通行内 `code` 进入 inline_codes，不再混入 code_blocks。"""
        parser = MarkdownOutputParser()
        md = await parser.parse("Use `print()` to output.")
        assert md is not None
        assert len(md.inline_codes) == 1
        assert md.inline_codes[0]["code"] == "print()"
        assert md.code_blocks == []

    @pytest.mark.asyncio
    async def test_parse_backticks_inside_fenced_block_not_inline(self):
        """围栏代码块内部的反引号不计为行内 code。"""
        parser = MarkdownOutputParser()
        md = await parser.parse("```python\nx = `y`\n```")
        assert md is not None
        assert len(md.code_blocks) == 1
        assert md.code_blocks[0]["language"] == "python"
        assert md.code_blocks[0]["code"] == "x = `y`"
        assert md.inline_codes == []

    @pytest.mark.asyncio
    async def test_parse_mixed_inline_and_fenced_code(self):
        """围栏外的行内 code 正常提取，围栏内的不提取。"""
        parser = MarkdownOutputParser()
        md = await parser.parse("Run `cmd` first:\n```python\nx = `y`\n```")
        assert md is not None
        assert len(md.code_blocks) == 1
        assert md.code_blocks[0]["language"] == "python"
        assert len(md.inline_codes) == 1
        assert md.inline_codes[0]["code"] == "cmd"
        assert all(cb["language"] != "inline" for cb in md.code_blocks)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("marker,info", [("```", "c++"), ("~~~", "objective-c sample")])
    async def test_fences_preserve_visible_prefix_and_hide_examples(self, marker, info):
        text = f"- item {marker}{info}\n# hidden\n[link](url) ![a](img)\n- hidden\n| x |\n{marker}\n- next"
        md = await MarkdownOutputParser().parse(text)
        assert md.lists == ["- item", "- next"]
        assert not (md.headers or md.links or md.images or md.tables)
        assert len(md.code_blocks) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("newline", ["\n", "\r\n"])
    async def test_partial_stream_fence_hides_example_structures(self, newline):
        async def stream():
            for line in ["```text"] + ["- item | example |"] * 9 + ["```", "- visible"]:
                yield AssistantMessageChunk(content=line + newline)

        frames = [frame async for frame in MarkdownOutputParser().stream_parse(stream())]
        assert len(frames) == 2
        assert not frames[0].lists
        assert all(not frame.tables for frame in frames)
        assert frames[-1].lists == ["- visible"]

    @pytest.mark.asyncio
    async def test_fenced_lists_and_tables_are_not_document_structures(self):
        parser = MarkdownOutputParser()
        text = (
            "```markdown\n"
            "- example item\n"
            "| a | b |\n"
            "|---|---|\n"
            "| 1 | 2 |\n"
            "```\n"
            "\n- actual item\n"
            "\n| left | right |\n"
            "|---|---|\n"
            "| x | y |"
        )

        md = await parser.parse(text)

        assert md is not None
        assert md.lists == ["- actual item"]
        assert len(md.tables) == 1
        assert "left | right" in md.tables[0]
        assert "a | b" not in md.tables[0]
        assert len(md.code_blocks) == 1

    @pytest.mark.asyncio
    async def test_fenced_block_breaks_multiline_list_and_table_runs(self):
        parser = MarkdownOutputParser()
        text = "| before | fence |\n|---|---|\n```text\n- code\n```\n- after"

        md = await parser.parse(text)

        assert md is not None
        assert len(md.tables) == 1
        assert md.tables[0] == "| before | fence |\n|---|---|"
        assert md.lists == ["- after"]
