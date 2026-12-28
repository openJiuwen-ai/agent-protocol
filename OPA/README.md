# OPA 组织个人智能体

Gateway 先向组织中心发布自己的收件地址，再按职责查找同事的在线名片。拿到对方的连接号后，Gateway 向转发站投递消息，对方通过已建立的 WebSocket 连接收件。两个服务独立部署。

| 模块 | 实现与部署 | 设计与契约 | 联调样例 |
|---|---|---|---|
| [OPA-center 组织中心](OPA-center/README.md) | [Rust 服务](OPA-center/src/)和[管理页](OPA-center/src/ui/)，[部署与升级](OPA-center/deploy/README.md) | [账号、名片、权限与在线绑定](OPA-center/docs/README.md) · [OpenAPI](OPA-center/docs/openapi.yaml) | [JSON-RPC 请求与响应](OPA-center/docs/examples/rpc.md) |
| [OPA-relay 消息转发站](OPA-relay/README.md) | [Nginx 与 Nchan 配置](OPA-relay/opa-relay.conf)，[部署脚本](OPA-relay/deploy.py) | [WSS 订阅与 HTTPS 投递](OPA-relay/docs/README.md) · [OpenAPI](OPA-relay/docs/openapi.yaml) · [帧格式](OPA-relay/docs/frame.schema.json) | [命令行客户端](OPA-relay/client/README.md) |

## 接入与联调

1. 使用官方站点前，先核对[项目测试 CA 公共证书](OPA-center/deploy/opa-ioa-ca.crt)的[指纹](OPA-center/deploy/README.md#trust)，再按[接入说明](OPA-center/README.md#gateway)配置客户端。
2. 查看[一次完整收发的逐步报文](OPA-center/docs/examples/收发报文.md)，对照[投递、验签和恢复规则](OPA-relay/docs/帧与投递.md)。转发站的 HTTP 状态只说明投递时的订阅情况，业务受理以可信回执或匹配的答复为准。
3. 用[双端联调脚本](OPA-center/deploy/README.md#gateway)验证签名收发。脚本用两个测试客户端模拟 Gateway，运行时会创建并注销专用测试账号。

## 离线检查

在本目录用 Python 3.11 或更高版本运行。先按[契约检查说明](OPA-center/docs/用例核对.md#contracts)准备 PyYAML、jsonschema 和 rfc3339-validator。

```sh
python -B -X utf8 OPA-center/docs/check_contracts.py
python -B OPA-relay/tests/test_contracts.py
```

第一条命令核对两个服务的接口、权限预设、请求响应和转发帧样例。第二条核对 Relay 发布副本与设计契约。两项检查均可离线执行。Center 的编译和发行包构建仅在服务器进行。
