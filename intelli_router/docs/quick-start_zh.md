# IntelliRouter 快速开始

> 目标：安装 IntelliRouter，完成一次「定义部署端点 → 创建路由器 → 发起请求」的智能路由调用；再体验无需 API Key 的策略演示与可观测性示例。
>
> English: [quick-start.md](quick-start.md)

## 1. 前置条件

| 依赖 | 要求 |
| --- | --- |
| Python | ≥ 3.9 |
| 其他 | 无——运行时仅依赖 `httpx` |

## 2. 安装

```bash
cd intelli_router
pip install -e .
```

可选附加：`.[metrics]`（Prometheus 指标）、`.[bedrock]`（AWS Bedrock）、`.[test]`（pytest 测试依赖）。

## 3. 发起第一次路由请求

```python
import asyncio
from intelli_router import ReliableRouter, Deployment

# 1. 定义部署端点
dep = Deployment(
    id="openai-1",
    model_name="gpt-4o-mini",
    api_key="sk-...",
    api_base="https://api.openai.com",
    provider="openai",
)

# 2. 创建路由器
router = ReliableRouter(deployments=[dep], strategy="adaptive")

# 3. 调用
async def main():
    resp = await router.completion(
        "gpt-4o-mini",
        [{"role": "user", "content": "你好"}],
    )
    print(resp["choices"][0]["message"]["content"])
    await router.close()

asyncio.run(main())
```

同一 `model_name` 可以挂多个部署端点（可跨 Provider），路由器按策略为每次请求选路，失败时自动重试并转移到其他部署。流式调用用 `stream_completion()`（原始 OpenAI 格式 chunk）或 `stream()`（类型化 `AssistantMessageChunk`）。

## 4. 无需 API Key 的演示

```bash
python demo_adaptive_strategy.py
```

该脚本用模拟部署与状态演示三种策略的选路过程（无网络请求），输出依次为：

1. Token 感知策略：选择 Token 剩余充足的部署；
2. RPM 限流策略：选择 RPM 配额充足的部署；
3. 自适应策略：打印各部署的多维度评分（健康度 / Token / RPM / 延迟加权）与最终选择；
4. 附加场景：Token 耗尽时的无缝切换。

## 5. 可观测性示例

```bash
# Prometheus 指标（默认端口 9091，可用 METRICS_PORT 修改）
pip install prometheus-client
python examples/demo_prometheus.py
curl http://localhost:9091/metrics | grep intelli_router

# Web 指标看板（默认 http://localhost:8080，可用 WEB_PORT 修改）
python examples/demo_web_dashboard.py
```

两者均使用模拟请求，无需真实 API Key。

## 6. 端到端示例（需要真实 API Key）

```bash
export OPENAI_API_KEY=sk-...
python examples/demo_e2e.py
```

演示真实调用与故障转移（含死亡端点进入冷却、全部端点失败时抛出 `RouterError`）；配置 `ANTHROPIC_API_KEY` / `GEMINI_API_KEY` 后追加对应 Provider 场景，无 Key 的场景自动跳过。

## 7. 运行测试

```bash
pip install -e ".[test]"
python3 -m pytest tests/ -v
```

## 常见问题

| 现象 | 原因 / 处理 |
| --- | --- |
| 全部部署失败，抛 `AllDeploymentsFailed` | 检查 `api_key` / `api_base`；失败明细携带在各部署的错误列表里。4xx 请求侧错误不计数冷却，5xx / 超时 / 网络错误会 |
| Bedrock 部署报缺依赖 | 安装 `.[bedrock]`；`api_key` 可为空，走 botocore 默认凭证链 |
| 本地 vLLM / Ollama 报鉴权失败 | 无鉴权端点的 `api_key` 用占位符（如 `no-key`）填充 |

## 进阶阅读

- API 参考（含策略回调契约、流式语义、错误分类）：[intelli_router/API.md](../API.md)
- 路由策略一览：[生态架构说明](../../docs/zh/explanation/architecture.md)
- 构建与测试：[构建与测试指南](../../docs/zh/how-to/build-and-test.md)

---

## 返回导航

- [返回文档首页](../../docs/README.md)
- [组件清单参考](../../docs/zh/reference/component-matrix.md)
- [生态架构说明](../../docs/zh/explanation/architecture.md)
