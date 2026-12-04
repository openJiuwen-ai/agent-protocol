# IntelliRouter Quick Start

> Goal: install IntelliRouter, make one intelligent-routing call ("define a deployment → create a router → send a request"), then try the API-key-free strategy demo and the observability examples.
>
> 中文: [quick-start_zh.md](quick-start_zh.md)

## 1. Prerequisites

| Dependency | Requirement |
| --- | --- |
| Python | ≥ 3.9 |
| Other | none — the only runtime dependency is `httpx` |

## 2. Install

```bash
cd intelli_router
pip install -e .
```

Optional extras: `.[metrics]` (Prometheus metrics), `.[bedrock]` (AWS Bedrock), `.[test]` (pytest test dependencies).

## 3. Send your first routed request

```python
import asyncio
from intelli_router import ReliableRouter, Deployment

# 1. Define a deployment endpoint
dep = Deployment(
    id="openai-1",
    model_name="gpt-4o-mini",
    api_key="sk-...",
    api_base="https://api.openai.com",
    provider="openai",
)

# 2. Create the router
router = ReliableRouter(deployments=[dep], strategy="adaptive")

# 3. Call
async def main():
    resp = await router.completion(
        "gpt-4o-mini",
        [{"role": "user", "content": "Hello"}],
    )
    print(resp["choices"][0]["message"]["content"])
    await router.close()

asyncio.run(main())
```

One `model_name` can map to multiple deployment endpoints (across providers); the router selects one per request by strategy and automatically retries and fails over to other deployments. For streaming use `stream_completion()` (raw OpenAI-format chunks) or `stream()` (typed `AssistantMessageChunk`).

## 4. API-key-free demo

```bash
python demo_adaptive_strategy.py
```

Using mocked deployments and state (no network calls), the script prints, in order:

1. Token-aware strategy: picks the deployment with ample remaining tokens;
2. Rate-limit-aware strategy: picks the deployment with ample RPM quota;
3. Adaptive strategy: prints each deployment's multi-dimensional score (weighted health / token / RPM / latency) and the final choice;
4. A bonus scenario: seamless switching when tokens run out.

## 5. Observability examples

```bash
# Prometheus metrics (default port 9091, override with METRICS_PORT)
pip install prometheus-client
python examples/demo_prometheus.py
curl http://localhost:9091/metrics | grep intelli_router

# Web metrics dashboard (default http://localhost:8080, override with WEB_PORT)
python examples/demo_web_dashboard.py
```

Both use simulated requests and need no real API key.

## 6. End-to-end example (requires real API keys)

```bash
export OPENAI_API_KEY=sk-...
python examples/demo_e2e.py
```

This demonstrates real calls and failover (a dead endpoint entering cooldown; `RouterError` when all endpoints fail); setting `ANTHROPIC_API_KEY` / `GEMINI_API_KEY` adds the corresponding provider scenarios, and scenarios without keys are skipped automatically.

## 7. Run the tests

```bash
pip install -e ".[test]"
python3 -m pytest tests/ -v
```

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| All deployments fail with `AllDeploymentsFailed` | Check `api_key` / `api_base`; the failure details are carried in the per-deployment error list. Request-side 4xx errors do not count toward cooldown; 5xx / timeout / network errors do |
| Bedrock deployment reports missing dependencies | Install `.[bedrock]`; `api_key` may be empty and the botocore default credential chain is used |
| Local vLLM / Ollama fails authentication | Fill `api_key` with a placeholder (for example `no-key`) for unauthenticated endpoints |

## Further reading

- API reference (strategy callback contracts, streaming semantics, error classification): [intelli_router/API.md](../API.md)
- Routing strategy overview: [Architecture](../../docs/en/explanation/architecture.md)
- Build and test: [Build and test](../../docs/en/how-to/build-and-test.md)

---

## Navigation

- [Documentation home](../../docs/README_EN.md)
- [Component matrix](../../docs/en/reference/component-matrix.md)
- [Architecture](../../docs/en/explanation/architecture.md)
