---
id: S_01_appliance_api_surface
title: 运行模式 API 路由挂载与数据集接口废弃规约
type: S
author: null
author_email: null
author_note: 按交付脱敏要求不署名
modules:
  - AgentRegistry/a2x_registry
files:
  - AgentRegistry/a2x_registry/common/runtime_mode.py
  - AgentRegistry/a2x_registry/backend/app.py
  - AgentRegistry/a2x_registry/backend/startup.py
  - AgentRegistry/a2x_registry/backend/__main__.py
  - AgentRegistry/a2x_registry/backend/routers/dataset.py
  - AgentRegistry/a2x_registry/backend/routers/build.py
  - AgentRegistry/a2x_registry/heartbeat/router.py
---

# 运行模式 API 路由挂载与数据集接口废弃规约

## 元信息

| 项 | 值 |
| --- | --- |
| 类型 | spec |
| 编号 / slug | S_01 / appliance_api_surface |
| 关联模块 | AgentRegistry/a2x_registry |
| 最近一次修订日期 | 2026-12-24 |
| 关联 feature | [F_20261224_1128_appliance_dataset_route_gating](../../features/F_20261224_1128_appliance_dataset_route_gating.md) |

本规约定义 AgentRegistry 后端在不同 `A2X_REGISTRY_MODE` 下的 HTTP 路由挂载范围，以及 `/api/datasets` 前缀接口的废弃声明契约。

## 1. 范围、术语与适用条件

- **本规约管**：后端 FastAPI 应用在启动时按 `A2X_REGISTRY_MODE` 选择挂载的路由组，以及这三组路由在 OpenAPI 中的 `deprecated` 标记。
- **本规约不管**：镜像/实例/心跳/数据集各接口的业务字段与错误码（仍以各接口文档与 schema 为准），以及 `/api/search`、`/api/providers`、`/api/auth`、`/api/cluster` 的挂载与可用性。

## 2. 不变量与接口契约

1. **I-1 运行模式统一校验与生效时机**：`A2X_REGISTRY_MODE` 必须由 `a2x_registry/common/runtime_mode.py` 的 `resolve_registry_mode()` 唯一解析；路由挂载（`app.py` 导入时）、注册表装配（`startup.py`）与 CLI 解析（`__main__.py`）三处必须共用该函数，不得各自读环境变量判断。取值忽略首尾空白且区分大小写，仅接受 `""`（generic，缺省）或 `"appliance"`，其他取值必须抛 `ValueError`。由于 `app.py` 在模块导入时即调用它，绕过 CLI 的直接 `uvicorn` 或 `ui/launcher.py` 启动遇到非法值也必须 fail-fast，禁止静默回落 generic；运行时修改环境变量不改变已构建应用的路由表。
2. **I-2 Generic 模式全量兼容挂载**：`A2X_REGISTRY_MODE` 为空或未设置时，必须挂载全部路由组，其中 `/api/datasets` 前缀下的三组 HTTP 路由组（dataset CRUD、taxonomy build、service heartbeat，共 34 个 HTTP 操作）全部保留挂载。
3. **I-3 Dataset 前缀接口统一标记废弃**：在 generic 模式挂载上述三组路由时，其全部 HTTP 操作的 OpenAPI 定义必须带 `deprecated: true`。`/api/images`、`/api/instances` 等其他路由组不得因此被标记废弃。
4. **I-4 Appliance 模式裁剪数据集路由**：`A2X_REGISTRY_MODE=appliance` 时，不挂载 `dataset`、`build`、`heartbeat` 三个路由器；`/api/datasets` 下所有 HTTP 路径必须返回路由级 `404`（`{"detail": "Not Found"}`），且 OpenAPI 中不得出现任何 `/api/datasets` 路径。`/api/images`、`/api/instances`、`/api/warmup-status`、`/api/search` 等其余路由照常挂载。
5. **I-5 内部初始化兼容**：appliance 模式下路由不挂载不改变 `ImageService` / `InstanceService` 的独立装配，也不要求删除内部 `dataset` 模块或 `init_registry_service`，避免启动预热和鉴权依赖的内部 import 失败。
6. **I-6 Team 场景演进分支归属**：本分支上的 `/api/datasets` 接口仅作存量兼容挂载并标记废弃；后续关于 Team 场景的 `datasets` API 功能开发，建议继续在 `feature/Agentregistry` 分支进行，不在本分支的 generic 或 appliance 模式上扩展数据集接口新能力。

## 3. 关联规约与验证索引

- 关联规约：无（本模块首份 spec）。
- 验证入口：
  - I-2 / I-3 / I-4：`AgentRegistry/tests/backend/test_appliance_routes.py`
  - I-1 / I-5 及既有装配回归：`AgentRegistry/tests/backend/test_startup_assembly.py`、`test_main_env.py`
  - 手工 curl 验证：`AgentRegistry/docs/testing/curl_test_cases.md` 中「运行模式路由裁剪与接口废弃标记」小节
