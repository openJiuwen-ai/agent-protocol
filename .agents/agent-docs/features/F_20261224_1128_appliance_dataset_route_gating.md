---
id: F_20261224_1128_appliance_dataset_route_gating
title: Appliance 模式裁剪数据集路由并将数据集接口标记废弃
type: F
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
  - AgentRegistry/tests/backend/test_appliance_routes.py
designs: []
design_note: 用户在对话中直接确认的小范围路由挂载与 OpenAPI 废弃标记调整，无独立设计文档。
---

# Appliance 模式裁剪数据集路由并将数据集接口标记废弃 实施与决策归档

## 关联依据

- spec：[S_01_appliance_api_surface](../specs/AgentRegistry/S_01_appliance_api_surface.md)。
- 日期：2026-12-24。
- 基线：基于最新 `upstream/develop`（`7717c59`）拉出本地分支 `feat/registry-appliance-route-gating`；未包含未合入本分支的 `9bc7ef4`（镜像 update_time/source 字段）。
- 实际实施范围：
  - `A2X_REGISTRY_MODE=appliance` 时不挂载 `dataset`、`build`、`heartbeat` 三组路由（`/api/datasets` 下全部 34 个 HTTP 操作），generic 模式照常挂载。
  - 上述三个路由器统一设置 `deprecated=True`，在 generic 模式 OpenAPI 中输出 `deprecated: true`。
  - 同步 `docs/backend_api.md`、`docs/environment.md`、`docs/testing/curl_test_cases.md`、`README_forAgentTeam.md` 与新增契约 spec。

## 决策归属与关系

新决策，由用户在对话中明确确认。先前对 `/api/datasets` 调用方的排查结论：jiuwenswarm 仅分布式 Team 的空闲进程池注册/预约链路调用 generic 模式 `/api/datasets` 子集（默认 `127.0.0.1:8000` 独立部署）；Agent OS 安装脚本固定以 `A2X_REGISTRY_MODE=appliance` 启动在 `4003` 端口，仅消费镜像/实例接口。按运行模式裁剪路由可同时满足两侧诉求，无需跨仓修改 jiuwenswarm。用户进一步确认补充说明：后续关于 Team 场景的 `datasets` API 功能开发，建议继续在 `feature/Agentregistry` 分支进行，本分支的 generic 模式仅保留存量兼容挂载。

## 实际实现与开发决策

- 在 `common/runtime_mode.py` 提供唯一的 `resolve_registry_mode()` 纯函数（可传入 env 字典便于纯函数测试，默认读进程环境变量），统一校验并返回规范化后的 `""` 或 `"appliance"`（忽略首尾空白、区分大小写，非法值抛 `ValueError`）。
- `app.py` 在模块导入路由挂载时调用 `resolve_registry_mode()` 判断是否挂载 `dataset.router`、`build.router`、`heartbeat_router`；`startup.py` 注册表装配与 `__main__.py` 的 `parse_runtime_config` 复用同一函数，消除三处各自解析。`app.py` 导入即校验保证直接 `uvicorn` 或 `ui/launcher.py` 启动遇到非法模式也 fail-fast。
- 不删除 `dataset.py` 文件，也不改 `run_warmup()` 内部 `init_registry_service` 初始化：`startup.py` 预热阶段和 `auth`/`heartbeat` 部分处理器在运行时 import 它，保留内部初始化可避免 ImportError 并控制改动面；镜像/实例服务本身直接基于 etcd `table_svc` 独立装配，不依赖 dataset 路由。
- 用 `APIRouter(..., deprecated=True)` 而非逐个路由加参数或删代码：一处声明覆盖组内全部 HTTP 接口；generic 存量 SDK 调用行为完全不变（`deprecated` 只是 OpenAPI 元数据，不触发运行时拒绝或告警）。
- 范围边界：`/api/search`、`/api/providers`、`/api/auth`、`/api/cluster`、`/api/warmup-status` 本次不改挂载、不加废弃标记（用户确认的范围聚焦 `/api/datasets` 场景）。

## 与设计的偏差

无（无独立设计文档，实现与用户在对话中确认的方案一致）。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-24 TDD 红灯（实现前） | 项目虚拟环境（Python 3.11 / FastAPI 0.165.0） | 运行 pytest 执行 `tests/backend/test_appliance_routes.py` | 3 failed：appliance OpenAPI 仍含 `/api/datasets`；generic 的 34 个操作无 `deprecated` | 预期失败，证明用例能捕获目标差异 |
| 2026-12-24 TDD 绿灯 + 相邻回归 | 同上（实现后） | 运行 pytest 执行 `tests/heartbeat`、`tests/image/test_image_router.py`、`tests/instance/test_instance_router.py` 与 `tests/backend` | 192 passed | 未跑全量 pytest（按规范只跑相关域） |
| 2026-12-24 真实进程启动冒烟 | 以临时独立数据目录启动两个 `python -m a2x_registry.backend` 进程，appliance 使用 `A2X_REGISTRY_DB_KIND=memory`，generic 默认 sqlite | appliance 请求 `/api/datasets` 与 `/api/images`、校验 `/openapi.json`；generic 请求 `/api/datasets`、校验 `/openapi.json` 34 个操作 | appliance `/api/datasets` 返回 `404 {"detail":"Not Found"}`、`/api/images` 返回 200、OpenAPI 无 `/api/datasets`；generic `/api/datasets` 返回 200 且 34 个操作全部 `deprecated` | 未连接真实 etcd/元戎（本次只涉及路由挂载，不涉及存储或沙箱创建） |
| 2026-12-24 basedpyright error 检查 | 临时安装 basedpyright 1.40.3（检查完已卸载，未改 pyproject） | 以 error 级别检查 `backend/app.py`、`backend/routers/dataset.py`、`backend/routers/build.py`、`heartbeat/router.py` 四个源码文件 | `app.py`、`heartbeat/router.py` 及本次改动行均 0 error；`build.py`/`dataset.py` 共报 22 个存量 error（裸 `dict` 泛型、None 默认值、常量重定义等，均不在本次改动行） | 存量类型问题不在本次范围修复 |

### 可见行为、副作用与证据有效范围

- 外部可观察入口为真实 uvicorn 进程的 HTTP 请求与 `/openapi.json`：appliance 下数据集/构建/服务心跳路由在路由表中不存在，返回 Starlette 原生 404；generic 下路径与业务响应保持原样，仅 OpenAPI 标记废弃。
- `deprecated=True` 不改变运行时鉴权、状态码、响应体或客户端行为；`app.py` 启动事件和 `run_warmup` 内部初始化逻辑未变。
- 证据仅对应基于 `7717c59` 的特性分支工作区；若后续合入其他路由变更或调整 `A2X_REGISTRY_MODE` 合法值，需重跑 `test_appliance_routes.py` 与真实进程冒烟。

## 验证结论

- 已证明范围：appliance 模式不暴露 `/api/datasets` 路由且保留镜像/实例路由；generic 模式保留全部 34 个数据集前缀 HTTP 操作并全部标记废弃；既有心跳、镜像、实例与后端路由测试无回归。
- 未覆盖项：真实 etcd 后端的端到端启动（路由裁剪逻辑不依赖 DB kind，风险低）。

### 覆盖与资料同步

- 已更新：`docs/backend_api.md`（安装模式可用性、路由总览、数据集与构建废弃说明及 Team 场景后续开发分支建议）、`docs/environment.md` 第 6 节（替换原“尚未合入本分支”的过时描述，补充 `A2X_REGISTRY_MODE` 对路由挂载的影响及 Team 开发分支建议）、`docs/testing/curl_test_cases.md`（新增第 7 节 curl 用例）、`README_forAgentTeam.md`（能力范围补充废弃提示与 Team 开发分支建议）、spec `S_01_appliance_api_surface`。全部交付文档与开发记忆文档均不含本地用户名、邮箱或本机绝对目录路径。
- 已审视无需更新：根 README（不涉及组件定位变化）、`/api/search` 与 `/api/providers` 文档条目（本次未改其行为）。

## 已知遗留

| 遗留项 | 未处理原因 / 性质 | 影响与现有处置 | 后续入口 / 条件 |
| --- | --- | --- | --- |
| appliance 模式 `run_warmup` 仍初始化内部 `RegistryService` 并启动心跳清扫线程 | 有意取舍，控制改动面并避免内部 import 依赖问题 | 不暴露任何 `/api/datasets` 接口，仅少量内存/后台开销 | 后续若彻底移除 dataset 内部模块时一并清理 |
| `docs/backend_api.md` 数据集端点表未逐一补列 `auth-config`/`lease-config` 等既有未记录行 | 本次只做废弃与模式可用性说明，不顺手扩写旧文档缺失条目 | 不影响废弃与挂载契约表达 | 后续若重构该文档时统一补齐 |
| `build.py` / `dataset.py` 存量 22 个 basedpyright error | 历史代码问题，非本次引入 | 不影响本次新增逻辑 | 后续专项类型治理 |

## 实施演进与修订

### 2026-12-24 评审修复：集中模式解析并保证全入口非法值 fail-fast

- 原结论与适用范围：`app.py` 在路由挂载处自行读取 `A2X_REGISTRY_MODE` 判断是否非 `appliance` 模式；`parse_runtime_config` 单独做合法性校验，`startup.py` 自行 `.strip()` 读取。
- 新证据与原因：评审指出 `ui/launcher.py` 与直接 `uvicorn a2x_registry.backend.app:app` 会绕过 `__main__.py` 的 `parse_runtime_config()`；当环境变量写成 `Appliance`、`appliacne` 或未来未支持的模式时，app 侧会静默按 generic 挂载全部已废弃的数据集写接口，与文档“非法值启动报错”契约不符。实测修复前新增 3 条非法模式导入测试全部未抛异常（DID NOT RAISE）。
- 最终变化：新增 `common/runtime_mode.py` 的 `resolve_registry_mode()`（纯函数，支持传入 env 参数），`app.py`（导入时路由挂载）、`startup.py`（注册表装配）与 `__main__.py`（`parse_runtime_config`）三处统一复用；仅接受 `""` 或 `"appliance"`（strip 后精确匹配），非法值统一抛含 `A2X_REGISTRY_MODE` 的 `ValueError`。
- 旧结论的效力：路由裁剪与 generic 废弃标记行为不变；仅把非法取值的行为从“静默按 generic”收紧为“所有入口启动报错”。
- 影响与同步：同步 `docs/environment.md`（全入口校验说明）、`docs/testing/curl_test_cases.md`（新增 7.3 非法模式拒绝启动用例）、spec `S_01_appliance_api_surface` 的 `I-1` 条款。
- 验证：
  - TDD：新增参数化测试覆盖 `Appliance` / `appliacne` / `cluster` 三种非法值的 app 导入，修复前 3 failed，修复后全部通过。
  - 定向 pytest：`tests/backend` + 镜像/实例 router 测试 **143 passed**；单独运行 `tests/heartbeat` **52 passed**。注：若同一 pytest 进程把 `tests/backend` 排在 `tests/heartbeat` 前面跑，`tests/heartbeat/test_sweeper.py` 的 `test_sweep_no_leases_is_noop` 会出现 heartbeat 单例为 None 的报错；已在未包含本次修复的基线 commit `14e15e4` 干净 worktree 中复现相同错误，确认为既有测试隔离缺陷（该用例未声明 `lite_app` 依赖），本次不扩大范围修改。
  - 真实 uvicorn 冒烟：绕过 CLI 直接执行 `python -m uvicorn a2x_registry.backend.app:app` 并设 `A2X_REGISTRY_MODE=Appliance`，进程退出码为 **1**，日志输出 `ValueError: unknown A2X_REGISTRY_MODE='Appliance'; accepts only '' (generic) or 'appliance'`。
  - 静态检查：basedpyright error 级别下新增 `runtime_mode.py` 与 `app.py` 为 0 error，本次修改行 0 新增 error（`__main__.py`/`startup.py` 报错均位于未改动的存量行）；import 顺序检查工具 `check` 结果为 0 违规。
