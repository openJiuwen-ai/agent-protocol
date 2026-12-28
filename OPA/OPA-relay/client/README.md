# OPA-relay 消息收发测试客户端

用两个终端检查 [OPA-relay](../README.md) 能否收发文本。接收端可选登录[OPA-center](../../OPA-center/docs/README.md)，为一个测试 Agent 发布连接号并签名续租。

**使用专用测试账号。** 首次发布会接管所选 Agent。这个客户端只对组织中心的控制请求签名，测试文本和自动回复都没有业务签名。需要验证 OPA 消息、回执、回信、篡改拒收和旧连接失效时，运行[双端签名联调](../../OPA-center/tests/relay_v3.py)。

## 1. 接收

在本目录打开 Windows PowerShell。准备 Python 3.11+，核实[私有测试 CA 公共证书](../../OPA-center/deploy/opa-ioa-ca.crt)的指纹后运行。两个终端均通过 `--ca` 指定此证书，无需修改系统信任库。

```powershell
python -m pip install websockets==16.0 cryptography
$url = 'wss://opa-ioa.com:9001/opa/v1/relay'
$ca = '..\..\OPA-center\deploy\opa-ioa-ca.crt'
$state = Join-Path $env:LOCALAPPDATA 'OPA\relay-client\bob'
python .\relay_client.py --url $url --ca $ca receive --state $state --auto-reply '已收到'
```

只测转发时，上面这一条接收命令就够了。路由写入标准错误和 `$state\route.json`，收到的原文写入标准输出。省略 `--state` 时仅在终端显示。每个状态目录同时只能运行一个接收进程。

**同时验证组织中心绑定时**，开放模式下先为测试账号 `bob` [自助注册首个 Agent](../../OPA-center/docs/README.md#manage)。监管模式下由管理员开户并配置 Agent。停止上面的进程，改用下面的命令，按提示输入密码。默认选择账号的默认 Agent，可用 `--agent bob-work` 明确指定。

```powershell
$center = 'https://opa-ioa.com:9000/opa/v1/center'
python .\relay_client.py --url $url --ca $ca receive --center $center --username bob --state $state --auto-reply '已收到'
```

1. `CreateSession` 登录后在内存生成新的 Ed25519 密钥，建立 WSS 连接。客户端不读写磁盘私钥。`--center` 可以传 HTTPS 站点或完整地址，签名 `aud` 包含端口 `9000` 和路径 `/opa/v1/center`。
2. 首次 `ReportHeartbeat` 提交握手返回的 `route` 和公钥。随后每 30 秒签名续租。断线暂停收发和续租，正常重连沿用当前会话和递增序号，签名发布新连接号。
3. 续租结果未知且连接已断时，先等已确认的租约到期，再核实原请求。重连发布结果未知且新连接也已断时，停止运行，确认仍由本机接管后再登录。会话到期或被接管后不自动抢回。详见[心跳重试](../../OPA-center/docs/绑定与密钥.md#lease-retry)。
4. Ctrl+C 触发 `CloseSession`，再释放连接。断电或网络故障导致退出未确认时，等待最后一次成功心跳的租约到期，最长 90 秒。

自动回复也可写入 `$state\auto-reply.txt`，以 UTF-8 保存。命令行 `--auto-reply` 优先。

## 2. 发送

在第二个终端执行。下面从本机接收进程读取连接号。给其他测试客户端发件时，将 `$route` 换成对方提供的当前连接号，或在有权限的会话中用 `Query profile` 按卡名查询 `result.items[0].route`。无匹配或 `route=null` 时停止发送。

```powershell
$url = 'wss://opa-ioa.com:9001/opa/v1/relay'
$ca = '..\..\OPA-center\deploy\opa-ioa-ca.crt'
$state = Join-Path $env:LOCALAPPDATA 'OPA\relay-client\bob'
$route = (Get-Content -LiteralPath (Join-Path $state 'route.json') -Raw -Encoding utf8 | ConvertFrom-Json).route
python .\relay_client.py --url $url --ca $ca send --tenant $route --message '你好，Bob'
```

- `--tenant` 接受 `r-<32 位小写十六进制数>`，也兼容测试地址 `<route>/bob/desktop`。转发站只使用连接号，组织中心只登记连接号。
- 发送方默认建立临时回信连接并等待 3 秒。已有收件进程时，可传 `--reply-to <自己的连接号>`。测试 JSON 中的 `opa-route`、`message` 和 `replyTo` 仅供这个演示使用。自动回复不再附回信地址。
- HTTP `201` 表示发布时有订阅者。`202` 表示暂无订阅者，重新核实目标地址。两种状态都无法证明业务已受理。

## 3. 回归检查

在本目录运行 `python -m unittest -v test_center_binding`，离线验证控制签名、重试、取消待激活登录、重连和测试地址兼容性。要检查实际转发站的隔离、双向投递、大小限制和断线重连，使用[站点联调脚本](../tests/check_relay.py)。
