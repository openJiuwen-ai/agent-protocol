# A2X Registry 快速开始

> 目标：在本地启动 A2X Registry，完成一次「注册服务 → 查询 → 注销」闭环；再了解如何配置 LLM 启用 A2X 语义搜索。
>
> English: [quick-start.md](quick-start.md)

## 1. 前置条件

| 依赖 | 要求 |
| --- | --- |
| 操作系统 | Linux / macOS / Windows |
| Python | ≥ 3.10 |
| 端口 | `8000` 未被占用 |
| LLM 配置 | 仅 A2X 搜索、Traditional 搜索与能力目录构建需要；注册 / 查询 / 注销等基础操作不需要 |

## 2. 安装

```bash
cd AgentRegistry
pip install -e '.[full]'
```

- `.[full]` 安装全部可选依赖；只做基础注册管理时，`pip install -e .` 即可（Agent Team 精简模式）。
- 安装后注册的命令行入口包括 `a2x-registry`、`a2x-build`、`a2x-register` 等。

## 3. 启动注册中心

```bash
a2x-registry
```

默认监听 `http://127.0.0.1:8000`：

- Swagger 文档：`http://127.0.0.1:8000/docs`
- 数据根目录默认为 `~/.a2x_registry/`（数据库、`llm_apikey.json` 等都放在这里，可用 `A2X_REGISTRY_HOME` 覆盖）

看到 Uvicorn / FastAPI 的启动日志即就绪。

## 4. 注册第一个服务

```bash
curl -X POST http://localhost:8000/api/datasets/my_dataset/services/generic \
     -H "Content-Type: application/json" \
     -d '{"name": "航班预订", "description": "支持国内外航班预订与查询", "service_id": "flight_booking"}'
```

预期响应（`dataset` 不存在时按默认配置自动创建；重复注册同一 `service_id` 表现为更新，`status` 为 `updated`）：

```json
{
  "service_id": "flight_booking",
  "dataset": "my_dataset",
  "status": "registered"
}
```

A2A 智能体可以通过 `agent_card_url`（由注册中心抓取 Agent Card）或内联 `agent_card` 注册到 `/api/datasets/{dataset}/services/a2a`，响应格式相同。

## 5. 查询与注销

```bash
# 列出数据集内全部服务（支持 page/size 分页）
curl http://localhost:8000/api/datasets/my_dataset/services

# 按 service_id 精确查询
curl http://localhost:8000/api/datasets/my_dataset/services/flight_booking

# 注销
curl -X DELETE http://localhost:8000/api/datasets/my_dataset/services/flight_booking
```

注销的预期响应：

```json
{
  "service_id": "flight_booking",
  "status": "deregistered"
}
```

## 6. （可选）启用 A2X 语义搜索

1. 创建 LLM 配置文件 `~/.a2x_registry/llm_apikey.json`（Windows 为 `C:\Users\<你>\.a2x_registry\llm_apikey.json`），格式与模板 `AgentRegistry/a2x_registry/llm_apikey.example.json` 一致，支持多 Provider 轮询、任意 OpenAI 兼容接口：

```json
{
  "providers": [
    {
      "name": "deepseek",
      "base_url": "https://api.deepseek.com/chat/completions",
      "model": "deepseek-chat",
      "api_keys": ["sk-your-deepseek-api-key"]
    }
  ]
}
```

2. 为数据集构建能力目录（后台任务，可用 `GET /api/datasets/my_dataset/build/status` 查询进度，`GET /api/datasets/my_dataset/build/stream` 获取 SSE 日志）：

```bash
curl -X POST http://localhost:8000/api/datasets/my_dataset/build
```

3. 用自然语言搜索：

```bash
curl -X POST http://localhost:8000/api/search \
     -H "Content-Type: application/json" \
     -d '{"query": "帮我预订航班", "method": "a2x_get_all", "dataset": "my_dataset"}'
```

`method` 可选 `a2x_get_all` / `a2x_get_one` / `a2x_get_important` / `vector` / `traditional`；其中 `vector` 需要安装向量检索依赖，`traditional` 为 MCP 全量上下文基线。另提供 WebSocket 流式搜索 `/api/search/ws`。

## 7. （可选）Web UI

```bash
python ui/launcher.py
```

- 已构建前端（`ui/frontend/dist/` 存在）时直接由后端 `http://localhost:8000` 提供；否则启动 Vite 开发服务器（`http://localhost:5173`，需 Node.js ≥ 18）。
- 支持搜索模式（A2X / 向量 / MCP 对比，能力目录可视化导航）与管理模式（数据集管理、注册注销、目录构建）。

## 8. 停止与清理

- 在终端按 `Ctrl+C` 停止注册中心。
- 数据保存在数据根目录下（默认 `~/.a2x_registry/`），删除该目录即清理全部本地数据。

## 常见问题

| 现象 | 原因 / 处理 |
| --- | --- |
| 搜索返回 503 或提示缺少 LLM 配置 | A2X 搜索与目录构建需要 `llm_apikey.json`，见第 6 节 |
| `method=vector` 报 503 | 未安装向量检索依赖，改用 `pip install -e '.[full]'` 或按提示安装 |
| 端口占用 | `a2x-registry --port 8080` 换端口；监听地址用 `A2X_REGISTRY_BIND` 指定（禁止 `0.0.0.0`，需绑定具体网卡地址） |
| Windows 下 `~` 路径不对 | 配置与数据目录在 `C:\Users\<你>\.a2x_registry\` |

## 下一步

- 后端 API 全量参考：[backend_api.md](backend_api.md)
- 环境变量表：[environment.md](environment.md)
- Python 客户端 SDK：[AgentRegistry/client/README.md](../client/README.md)
- Agent Team 部署：[README_forAgentTeam.md](../README_forAgentTeam.md)
- 组件选型：[如何选择组件](../../docs/zh/how-to/choose-a-component.md)

---

## 返回导航

- [返回文档首页](../../docs/README.md)
- [组件清单参考](../../docs/zh/reference/component-matrix.md)
- [生态架构说明](../../docs/zh/explanation/architecture.md)
