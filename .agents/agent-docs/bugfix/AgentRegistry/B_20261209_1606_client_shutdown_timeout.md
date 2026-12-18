---
id: B_20261209_1606_client_shutdown_timeout
title: Registry 客户端关闭请求使用调用级超时
type: B
author: YiyangShao
author_email: shaoyiyang@huawei.com
modules:
  - AgentRegistry/client
files:
  - AgentRegistry/client/a2x_registry_client/client.py
  - AgentRegistry/client/a2x_registry_client/async_client.py
  - AgentRegistry/client/a2x_registry_client/transport.py
  - AgentRegistry/client/tests/test_shutdown.py
designs: []
design_note: 修复现有 shutdown 超时参数，接口依据为客户端 README 和同步方法文档。
---

# Registry 客户端关闭请求使用调用级超时

调用 shutdown 指定 0.25 秒时，同步和异步请求都沿用构造客户端时配置的 9 秒。两种实现都没有向 HTTP 层传递调用级参数，永久注销又经由通用注销逻辑。

撤销租约与永久注销都向 HTTP 层传递每个请求的超时。永久注销继续复用所有权校验与本地状态清理，独立调用 deregister_agent 时沿用客户端默认超时。更新客户端 README，明确超时以请求为单位，并修正返回字段。

基于上游 908fe95，在 Windows、Python 3.13.12 下运行客户端 python -m pytest tests，64 通过、1 跳过。16 个新增用例通过 HTTPX MockTransport 检查请求超时、HTTP 路径、注销后的本地所有权、超时后的继续处理和立即抛错行为。
