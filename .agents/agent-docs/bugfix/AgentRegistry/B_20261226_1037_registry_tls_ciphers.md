---
id: B_20261226_1037_registry_tls_ciphers
title: 注册中心禁用 TLS 1.2 CBC 套件
type: B
author: zhuyutong
author_email: zhuyutong8@huawei.com
modules:
  - AgentRegistry/a2x_registry
files:
  - AgentRegistry/a2x_registry/backend/__main__.py
  - AgentRegistry/tests/backend/test_main_env.py
  - AgentRegistry/README.md
  - AgentRegistry/docs/environment.md
designs: []
design_note: 按企业版安全基线限制现有 mTLS 监听端的套件，不引入新配置或 API。
---

# 注册中心禁用 TLS 1.2 CBC 套件

[企业版 #346](https://gitcode.com/openJiuwen/agentos-enterprise/issues/346) 报告一体机 4003 端口仍能协商 `ECDHE-ECDSA-AES128-SHA256` 和 `ECDHE-ECDSA-AES256-SHA384`。注册中心启动时要求校验客户端证书，但未向 Uvicorn 传递 `ssl_ciphers`，运行环境的默认套件列表中包含 CBC。

`_serve()` 在启用 mTLS 时显式限制 TLS 1.2 只使用 ECDHE 搭配 AES-GCM 或 ChaCha20-Poly1305。保留客户端证书校验、TLS 1.3 默认套件和明文 HTTP 启动方式。回归测试通过 OpenSSL 展开套件列表检查 AEAD 属性，避免遗漏名称中不含 CBC 的套件。

在 Windows、Python 3.11.9、OpenSSL 3.0.13 下，基线 `0640f33` 上新增的 mTLS 用例因缺少 `ssl_ciphers` 失败。修复后在 AgentRegistry 下运行 `python -m pytest tests/backend -q`，87 项通过。

将本地构建的 wheel 安装到独立环境，分别用 Uvicorn 0.52.1 和 0.54.0 启动一体机模式，使用内存数据库及临时 ECDSA 证书。两项 CBC 握手均被拒绝，缺少客户端证书也无法连接。AES-128-GCM、AES-256-GCM、ChaCha20-Poly1305、TLS 1.3 以及关闭 TLS 后的 HTTP 请求均从 `/api/warmup-status` 收到 200。B070 实机仍需确认已安装修复后的 wheel 并复扫。
