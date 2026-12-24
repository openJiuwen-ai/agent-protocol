---
id: B_20261224_1142_gemini_usage_counts
title: Gemini 用量缺字段或分散上报时少计 token
type: B
author: dubin
author_email: bin.du@huawei.com
modules:
  - intelli_router/intelli_router/provider
files:
  - intelli_router/intelli_router/provider/gemini_provider.py
  - intelli_router/tests/test_provider_adapters.py
designs: []
design_note: Gemini usageMetadata 到 OpenAI usage 的局部正确性修复，依据合并请求检视意见，不改变公开接口签名。
---

# Gemini 用量缺字段或分散上报时少计 token

## 现象与影响

Gemini 流式 chunk 的 `usageMetadata` 可以是非空但不含计数字段，也可以把 `promptTokenCount`、`candidatesTokenCount`、`thoughtsTokenCount`、`toolUsePromptTokenCount` 拆在不同 chunk 里。转换把缺失计数补成 0 后，路由只保留最后一份非空 usage，并用 `prompt_tokens + completion_tokens` 重算总量，先前的输入 token 被盖掉。非流式路径只读 prompt 与 candidates，不读 thoughts、tool use 和 `totalTokenCount`。带工具调用或推理 token 的请求会被少计，并影响预算扣减。

## 关联设计与当前契约

没有单独的设计文档，也没有 intelli_router 的 usage spec。当前契约以代码为准：`ReliableRouter.stream_completion` 与 `stream` 都取最后一份非空 usage，总量按 prompt 与 completion 相加，不读 usage 里的 `total_tokens`。`AssistantMessageChunk` 的字段合并把 0 当成未上报，但路由记账不走这条合并。

## 根因与修复决策

`_openai_usage_from_metadata` 用 `or 0` 把缺失和 0 混成同一种值，非空但没有已识别计数键时仍返回全 0。流式转换是无状态的，后一个 chunk 的 0 会整份替换前一个 chunk 的有效计数。`toolUsePromptTokenCount` 没有进入 `prompt_tokens`，路由重算总量时也不会把它加回去。非流式 `transform_response` 另写了一套口径，`_build_completion_response` 还会用 prompt+completion 重写 total 并丢掉 reasoning 明细。

修复只留在 Gemini 适配器。已识别计数键缺失与显式 0 分开；五个计数键全部缺失时返回 None。`prompt_tokens` 加上 `toolUsePromptTokenCount`，`completion_tokens` 加上 `thoughtsTokenCount`，有 `totalTokenCount` 时用它，否则回退总和包含 tool use 与 thoughts。非流式写完信封后用同一函数的结果替换 usage。流内合并放在 `iter_stream_events` 的局部变量里：适配器实例按 provider 缓存，不能把累计状态放在实例上。同一字段后来的快照覆盖先前的值，不把两次计数相加；组成字段变化而本 chunk 没有新的 total 时丢掉过期 total。

## 拒绝的方案

只在 OpenAI usage 里省略缺失字段。路由仍整份覆盖最后一份 usage，缺键按 0 读取，先前的 prompt 还是会丢。

改 `ReliableRouter` 做字段级合并。能覆盖所有 provider，但会改共享路由路径，和在途合并请求容易冲突。Gemini 侧输出累计快照后，路由现有的“最后一份 usage”语义已经得到完整计数。

把各 chunk 的计数相加。Gemini 的 usageMetadata 是累计快照，重复上报会被加倍。

非流式继续只取 prompt 与 candidates。同一响应在 stream 与 non-stream 下的 completion、total、reasoning 会不一致。

## 回归证据与适用范围

候选是工作区相对 `c91f0076ef` 的改动。环境是 Linux、Python 3.12.3，intelli_router 的 `.venv`（pytest 9.2.0、httpx 0.29.0），没有真实 Gemini 服务。

```text
cd intelli_router && PYTHONPATH=. .venv/bin/python -m pytest tests/test_provider_adapters.py -q
202 passed, 5 skipped

cd intelli_router && PYTHONPATH=. .venv/bin/python -m pytest tests -q
952 passed, 20 skipped
```

覆盖了：只有 trafficType / promptTokensDetails / cacheTokensDetails 时返回 None；显式 0 仍是 0；同一 metadata 的流式与非流式 usage 一致；prompt 非零且带 tool use、thoughts，有无 totalTokenCount 都覆盖；前一 chunk 只有 prompt、后一 chunk 只有 candidates；工具用量与推理 token 分 chunk；显式 0 的 prompt 不被后一 chunk 丢掉。断言按路由的最后一份 usage 以及 prompt+completion 重算检查。

intelli_router 没有配置 ruff、flake8、pylint、black 或 mypy，按仓规未运行这些工具。

用户文档已核对：`API.md` 没有写 Gemini 计数字段的映射，公开签名和示例没有变化，未改 README 或 API.md。

后续若改了路由的 usage 覆盖方式，或 Gemini 把同一字段改成增量而不是累计快照，需要重跑上述用例。

## 防错模式与资料同步

不新增全仓规则。约束留在转换函数和流内合并：缺失不是 0，tool use 计入输入，流内按字段保留已出现的计数。没有对应 spec 可修订。

## 遗留与后续

路由在 `totalTokenCount` 与 prompt+completion 不一致时仍按后者记账，响应里的 `total_tokens` 保留上报值。`cachedContentTokenCount` 已包含在 `promptTokenCount` 中，不再相加。未改路由其他文件。
