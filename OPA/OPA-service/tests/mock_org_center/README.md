# Mock 组织中心

这是基于[旧版 REST/ARD 契约](openapi.yaml)的本机测试夹具。当前正式站使用 [Center JSON-RPC](../../../docs/OPA-center/README.md)。

```powershell
python -m pip install -r OPA-service/tests/mock_org_center/requirements.txt
python OPA-service/tests/mock_org_center/server.py --port 9081 --ssl-certfile cert.pem --ssl-keyfile key.pem
```

本地可省略证书参数启动 HTTP，但管理 Cookie 为 Secure，浏览器管理流程需要 HTTPS。管理员初始账号 `admin`，密码 `admin-password`。其他用户通过管理员登录后 POST /opa/v1/members 创建，例如 `{"agentCard":{"name":"Bob"},"initialPassword":"bob-password"}`。

支持登录（管理 Cookie / 绑定 Bearer）、开户、本人名片读写及 revision 冲突、绑定幂等发布、心跳和主动下线、公开账号查询、能力发现。默认关闭心跳，`--heartbeat` 开启后超时为 90 秒。

查 Bob：GET `/ard/v1/agents?filter=displayName%20%3D%20%27Bob%27`，返回规范小写账号 bob；未发布时 pending，地址为空。不存在时 items 为空。

这是内存 mock：重启清空；业务 token 是不透明随机值，未实现生产 JWT 签名和持久化；能力发现使用关键词匹配、按 opt-in 筛选及分页，无向量模型。无管理 UI。原始 OpenAPI 在 /openapi.json 提供，/docs 可查看接口。

测试：

```powershell
python -m pytest OPA-service/tests/mock_org_center/test_contract.py --noconftest -o addopts= -o filterwarnings=ignore -p no:cacheprovider -q
```

模块自带 openapi.yaml 契约副本，运行时不依赖 docs 内的嵌套 Git 仓库。

## 本机接口测试

在仓库根目录安装本页开头列出的依赖。先启动本机 HTTP 模拟服务，再在另一终端执行测试。

```powershell
python OPA-service/tests/mock_org_center/server.py --port 9081
python OPA-service/tests/mock_org_center/smoke_test.py
```

脚本固定通过 HTTP 直连 `http://127.0.0.1:9081`，忽略代理设置和重定向。它向 OpenAPI 列出的 9 个接口发送匿名请求，检查公开查询、无效登录参数和受保护接口的鉴权响应。脚本校验 HTTP 状态码、必需响应头和 JSON 响应结构，失败时退出码为 1。管理会话 Cookie 带有 Secure 属性，鉴权后的业务流程需要 HTTPS。
