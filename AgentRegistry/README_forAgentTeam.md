# A2X Registry — Agent Team 场景快速启动

本文档是针对 **Agent Team 动态组队** 场景的简化版本，仅包含启动一个空白后端所需的最少步骤。后续所有服务注册、查询、预订锁等操作均通过客户端SDK完成，服务端无需任何预置数据或 LLM 配置。

## 安装与启动

### 精简安装（默认）

`pip install` **默认就是 Agent Team 精简版**——只装 SDK 必需的轻量包（`requests` / `httpx` / `fastapi` / `pydantic` / `python-multipart` / `uvicorn[standard]`），不附带 `numpy` / `sentence-transformers` / `chromadb` 等数百 MB 的搜索/索引依赖。

从 GitCode 克隆 `agent-protocol` 的 `develop` 分支安装：

```bash
git clone -b develop https://gitcode.com/openJiuwen/agent-protocol.git
cd agent-protocol/AgentRegistry
pip install -e .
```

要求 Python ≥ 3.10。安装完成后即可使用 `a2x-registry` 启动注册中心。

### 精简版能力范围

- ✅ **可用**：所有 SDK 接口（数据集 CRUD、agent 注册/注销/更新/状态、按字段查询、整卡覆盖、预订锁 reservation lease、`/embedding-models` 元数据、`/build/status` 状态查询）。
- ✅ **可用（需配 LLM）**：A2X 搜索 / Traditional（MCP）搜索 / `POST /build`（A2X 分类构建）—— 都是纯 LLM 工作流，不需要 ML 栈，只要在 `~/.a2x_registry/llm_apikey.json` 配好 API key 就能跑（格式参考包内模板 `a2x_registry/llm_apikey.example.json`）。
- ❌ **不可用（需 `[vector]`）**：`POST /api/search` 的 `method=vector` 向量检索、向量索引同步、`a2x-evaluate-vector` 评估 CLI —— 这些功能依赖 `numpy` / `sentence-transformers` / `chromadb`（数百 MB ML 栈）。调用时返回 503，body 里给出 `pip install 'a2x-registry[vector]' and restart` 的可执行提示。

如果同一环境之后想启用向量功能，运行 `pip install -e '.[vector]'`（或 `[full]`）安装额外依赖然后**重启 `a2x-registry`** 即可，无需改任何代码。

> **接口废弃提示**：默认（generic）模式下上述 SDK 接口仍会正常挂载使用，但 `/api/datasets` 前缀下的全部 HTTP 接口（含数据集、构建与服务心跳）已在 OpenAPI 中标记为 `deprecated`，不建议新增调用方依赖。`A2X_REGISTRY_MODE=appliance`（一体机模式）下这组路由不会挂载（返回 404）。后续关于 Team 场景的 `datasets` API 功能开发，建议继续在 `feature/Agentregistry` 分支进行。

> 数据目录默认在 `~/.a2x_registry/`，可用 `A2X_REGISTRY_HOME` 重定位。全部环境变量见 [docs/environment.md](docs/environment.md)。

## 启动后端

根据 Agent Team 的部署形态，选择对应启动方式：

**单机部署**（所有 Agent 与注册中心在同一台机器上）：

```bash
a2x-registry                    # 默认监听 127.0.0.1:8000
```

客户端 SDK 的 `base_url` 填 `http://127.0.0.1:8000`。

**分布式部署**（Agent 分散在多台机器上，需要跨机访问注册中心）：

```bash
A2X_REGISTRY_BIND=<后端机器的局域网 IP> a2x-registry              # 监听指定网卡，默认端口 8000
A2X_REGISTRY_BIND=<后端机器的局域网 IP> a2x-registry --port 8080  # 指定端口
```

> `a2x-registry` 没有 `--host` 参数，监听地址由 `A2X_REGISTRY_BIND` 指定。`0.0.0.0` 会被启动校验拒绝，需填写本机具体的网卡 IP（如 `192.168.1.10`）；不设置时默认只监听 `127.0.0.1`。

分布式部署下各端需要关注：

1. **后端机器**：用 `ip addr`（Linux/macOS）或 `ipconfig`（Windows）查出局域网 IP（如 `192.168.1.10`）；公网部署则用公网 IP 或域名
2. **防火墙 / 安全组**：放行监听端口（默认 8000）的入站流量
3. **客户端 SDK**：`base_url` 填 `http://<后端 IP 或域名>:<端口>`，例如 `http://192.168.1.10:8000`
4. **生产环境**（可选）：建议前面挂 nginx 反向代理 + HTTPS，客户端使用 `https://registry.yourdomain.com`

后端启动后，即可使用注册中心客户端 SDK 进行相关操作。

## 鉴权（可选）

精简版默认完全开放 —— Agent Team 内部场景通常不需要鉴权。

如果要把注册中心暴露到公网或多团队共享（一台注册中心服务多个互不信任的 Agent Team），可启用静态 API Key 鉴权：

```bash
a2x-registry auth init                          # 一次性 bootstrap，stderr 打印 admin token
```

之后管理员可以：① 为整个 Agent Team 池创建 `auth_required=true` 的 namespace；② 为每个 Agent 进程 / teammate 颁发 `provider` 角色的 token，scope 到该 namespace；③ 为协调方颁发 `user` 角色 token，只读 + 预约。token 通过 `cli_token.json` 配置文件分发，详见 [docs/auth_design.md](docs/auth_design.md) 与 [client/README.md](client/README.md)。

未跑 `auth init` 的部署 + 未声明 `auth_required` 的 namespace 走匿名通道，无需 token。

## 心跳保活（推荐用于 teammate 生命周期）

Agent Team 场景下 teammate 进出频繁，crash / OOM / 网络断会让"幽灵 teammate"留在空闲池。内置心跳模块可自动清理失联 teammate。

为 Agent Team 池启用心跳：

```bash
curl -X POST http://localhost:8000/api/datasets/team_pool/lease-config \
     -H "Content-Type: application/json" \
     -d '{"enabled": true, "min_ttl": 10, "max_ttl": 120, "grace_period": 30}'
```

> 若后端用 `A2X_REGISTRY_BIND` 绑定了具体网卡，本机访问也要用该 IP（如 `http://192.168.1.10:8000`），文中 `127.0.0.1` / `localhost` 示例仅适用于默认监听。

之后 teammate 注册时声明 TTL 并启用 auto-renew，SDK 会自动维护后台续约线程：

```python
client.register_blank_agent("team_pool", endpoint="http://teammate-1:8080",
                             lease_ttl=30, auto_renew=True)
```

Teammate 崩溃 → 30s 后被标记为不健康 → leader 的 `reserve_blank_agents` 不再选中 → grace_period 之后从注册表彻底清理。详见 [docs/heartbeat_design.md](docs/heartbeat_design.md) 与 [client/README.md](client/README.md)。

未启用 `lease_config` 的 namespace 不需要心跳，注册的服务永久存在。
