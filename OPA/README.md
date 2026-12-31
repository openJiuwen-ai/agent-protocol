# OPA 组织个人智能体

[OPA Client](OPA-client/README.md) 通过 JiuwenSwarm 和 Gateway 插件处理主人委托、秘书回复和审批，调用 [OPA Service](OPA-service/README.md) 执行协作。Gateway 先向组织中心发布自己的收件地址，再按职责查找同事的在线名片。拿到对方的连接号后，Gateway 向转发站投递消息，对方通过已建立的 WebSocket 连接收件。两个服务独立部署。

| 模块 | 实现与部署 | 设计与契约 | 联调样例 |
|---|---|---|---|
| [OPA-center 组织中心](OPA-center/README.md) | [Rust 服务](OPA-center/src/)和[管理页](OPA-center/src/ui/)，[部署与升级](OPA-center/deploy/README.md) | [账号、名片、权限与在线绑定](OPA-center/docs/README.md) · [OpenAPI](OPA-center/docs/openapi.yaml) | [JSON-RPC 请求与响应](OPA-center/docs/examples/rpc.md) |
| [OPA-relay 消息转发站](OPA-relay/README.md) | [Nginx 与 Nchan 配置](OPA-relay/opa-relay.conf)，[部署脚本](OPA-relay/deploy.py) | [WSS 订阅与 HTTPS 投递](OPA-relay/docs/README.md) · [OpenAPI](OPA-relay/docs/openapi.yaml) · [帧格式](OPA-relay/docs/frame.schema.json) | [命令行客户端](OPA-relay/client/README.md) |
| [OPA-client 协作客户端](OPA-client/README.md) | [Worker 插件](OPA-client/worker/README.md)和 [Gateway 插件](OPA-client/gateway/README.md) | [Gateway 接入](OPA-client/gateway/GATEWAY_INTEGRATION.md) · [六种工具](OPA-client/README.md#六种协作工具) | [会议预约](examples/meeting/README.md) · [预算问答](examples/budget-qa/README.md) |

## 第一次使用 OPA

**只想找同事办事，选择「仅本人使用」，无需上传 `policy.yaml`。** 如果还希望秘书代表你接待同事，选择本人的一张公开名片并导入接待策略。同一账号可以同时发起委托和接待来件。

1. **注册账号和名片。** 使用官方服务前，先[核对测试 CA 指纹并配置信任](OPA-center/deploy/README.md#trust)，再按[注册说明](OPA-center/README.md#web)到[组织中心](https://opa-ioa.com:9000/opa/v1/center/)注册。记下助手名（Agent 短名）和名片原名。在[我的资料](https://opa-ioa.com:9000/opa/v1/center/#/me)填写展示名和职责，公开并启用希望同事能搜到的名片。
2. **登录个人 Web。** 在已接入 OPA 的 JiuwenSwarm 中打开左侧「OPA → 账号」，登录组织账号，确认本人和 Agent 均在线。使用部署方提供的浏览器入口，避免同一账号在多个实例重复登录。尚未部署时，请先按[接入与联调](#接入与联调)准备环境。
3. **选择角色和工作文件夹。** 第一次体验可与同事一起按[三人预约会议](examples/meeting/README.md)或[两人核对预算](examples/budget-qa/README.md)分配角色，各自绑定对应目录。使用自己的资料或流程时，按[个人工作文件夹和秘书配置指引](OPA-client/README.md#示例与权限)准备文件、选择接待权限并确认绑定。仅查人或发起基本委托可以稍后绑定。
4. **发起第一条委托。** 发起人新建 Work 会话，用自然语言说明要找谁、办什么事。例如预算用例中可说“请找负责研发部年度预算的同事，核实 2026 年研发部的预算余额和统计口径。”接待方在「OPA → 秘书会话」查看来件，在「秘书待办」处理需要本人确认的操作和外发内容。

## 体验 OPA 个人 Web

从 agent-protocol 根目录按 [Quickstart](quickstart/README.md) 安装指定的签名 ZIP，启动并使用自己的账号登录。发布服务器按[构建指南](OPA-installer/BUILD.md)打包 [OPA-service](OPA-service/README.md)、[OPA-client](OPA-client/README.md) 和[工作区示例](examples/README.md)。

## 接入与联调

1. 使用官方站点前，先核对[项目测试 CA 公共证书](OPA-center/deploy/opa-ioa-ca.crt)的[指纹](OPA-center/deploy/README.md#trust)，再按[接入说明](OPA-center/README.md#gateway)配置客户端。
2. 查看[一次完整收发的逐步报文](OPA-center/docs/examples/收发报文.md)，对照[投递、验签和恢复规则](OPA-relay/docs/帧与投递.md)。转发站的 HTTP 状态只说明投递时的订阅情况，业务受理以可信回执或匹配的答复为准。
3. 用[双端联调脚本](OPA-center/deploy/README.md#gateway)验证签名收发。脚本用两个测试客户端模拟 Gateway，运行时会创建并注销专用测试账号。
4. 接入个人 Web 时，先准备 [Client 依赖](OPA-client/README.md#依赖与回归测试)，再按 [Worker 说明](OPA-client/worker/README.md)和 [Gateway 接入指南](OPA-client/gateway/GATEWAY_INTEGRATION.md#个人-web-动态登录)启用 Work 插件、账号登录和首次绑定向导。使用仓库示例时，将 `workspace_setup.examples` 指向本仓库 [OPA/examples](examples/README.md) 目录的绝对路径。

## 离线检查

在本目录用 Python 3.11 或更高版本运行。先按[契约检查说明](OPA-center/docs/用例核对.md#contracts)准备 PyYAML、jsonschema 和 rfc3339-validator。

```sh
python -B -X utf8 OPA-center/docs/check_contracts.py
python -B OPA-relay/tests/test_contracts.py
```

第一条命令核对两个服务的接口、权限预设、请求响应和转发帧样例。第二条核对 Relay 发布副本与设计契约。两项检查均可离线执行。Center 的编译和发行包构建仅在服务器进行。
