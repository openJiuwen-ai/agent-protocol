# OPA-relay 消息转发站

Gateway 在 `opa-ioa.com:9001` 建立 WSS 连接收件，向同一站点发 HTTPS POST 投递。Nginx 和 Nchan 按连接号转发原文，不保存离线消息。组件和接口统一称为 Relay。源码目录和部署路径沿用 `OPA-relay`。

[转发设计](docs/README.md) · [站点 OpenAPI](openapi.yaml) · [完整帧 Schema](frame.schema.json) · [测试客户端](client/README.md) · [组织中心](../OPA-center/docs/README.md)

| 操作 | 接口 | 返回结果 |
|---|---|---|
| `relaySubscribe` 订阅 | `GET /opa/v1/relay` | WebSocket 升级成功返回 `101` 和唯一的 `OPA-Route`，格式为 `r-` 加 32 个小写十六进制字符 |
| `relayPublish` 投递 | `POST /opa/v1/relay/{route}` | `201` 表示发布时有订阅者，`202` 表示无订阅者。用对端签名的回执或答复确认受理 |

订阅使用标准 WebSocket 13 握手，省略子协议。每次重新连接都会换号。投递使用 `Content-Type: application/json`，可声明 `charset=utf-8`。仅支持无内容编码或 `identity`。一条 UTF-8 JSON 帧含签名最多 1 MiB。每个组织的两条接口必须指向同一个 Nchan 实例。

**联调边界。** Gateway 通过 `https://opa-ioa.com:9000/opa/v1/center` 登录、发布连接号和公钥、查询在线名片。控制签名的 `aud` 与该中心地址一致，包含端口。注册域为 `opa-ioa.com`，不含端口。向 Relay 投递时只使用可信站点与连接号，禁止转发中心的 Cookie 或 Bearer，禁止跟随重定向。双方按[帧与投递](docs/帧与投递.md)核对绑定、权限和签名。Relay 只校验握手、路径、方法和传输限制。

## 如何部署

从仓库根目录复制 `OPA/OPA-relay/` 到服务器的 `/opt/opa-relay/`，保留目录结构。准备 Python 3.10+、可由 Nginx 读取的站点证书和私钥，以及与发行版 Nginx 匹配的 `libnginx-mod-nchan`。[依赖脚本](install-deps.sh) · [部署脚本](deploy.py) · [站点模板](opa-relay.conf)

站点使用单向 TLS 1.2 或 1.3，模板显式配置 `ssl_verify_client off`。Center 与 Relay 共用项目私有测试 CA 签发的域名证书。客户端用[CA 公共证书](../OPA-center/deploy/opa-ioa-ca.crt)校验证书链和主机名。知道连接号且能访问站点的调用者都可以发布，应限制网络访问范围。站点关闭访问日志，错误日志仍可能含连接号，须限制读取权限。

**可选的离线安装。** 以下命令适用于使用发行版 Nginx 的 Ubuntu 24.04.4 amd64 服务器，在离线包所在目录运行。首次准备离线包时，从 Ubuntu Noble Universe 下载下列 amd64 deb 并传到服务器，按目标机器 APT 索引记录的版本和 SHA-256 核对。[Ubuntu 官方包](https://packages.ubuntu.com/noble/amd64/libnginx-mod-nchan)

```sh
pkg=libnginx-mod-nchan_1.3.6+dfsg-4build1_amd64.deb
apt-cache show libnginx-mod-nchan | grep -E '^(Version|SHA256):'
printf '%s  %s\n' 54dfe07a1ea2949263b618975e70639b95f6b40bc4ad7795317e068230af060a "$pkg" |
  sha256sum -c - && sudo dpkg -i "./$pkg"
```

**启用模块并部署站点。** 在已配置 APT 源的 Ubuntu / Debian 主机上，可以直接从这一步开始。`install-deps.sh` 补齐缺少的发行版包，检查 Nginx 实际加载了 Nchan。

```sh
cd /opt/opa-relay/OPA-relay
sudo sh install-deps.sh
sudo systemctl start nginx
sudo python3 deploy.py --site /etc/nginx/conf.d/opa-relay.conf --port 9001
```

`deploy.py` 默认部署到 `opa-ioa.com:9001`，使用上面的站点配置路径，证书和私钥分别为 `/etc/opa-center/tls/preview-9000/server.crt`、`/etc/opa-center/tls/preview-9000/server.key`。同目录的 `ca.crt` 应与客户端信任的 CA 公共证书一致。Gateway 所在网络需要能解析该域名并访问 TCP `9000` 和 `9001`。

脚本检查 Nginx 主配置已包含站点。配置有变更时，它平滑重载并等待新 worker 接管，再从回环地址按站点域名校验证书。验证畸形握手被拒绝且不发连接号后，脚本用标准握手建立临时连接。握手响应中的配置版本与本次部署一致、向分配的连接号 POST 得到 `201`、且 WebSocket 收到相同正文，才输出 `Verified`。以相同配置重复部署时也会验证收发，验证通过即可跳过重载。

**部署失败或中断。** 脚本在替换站点文件前记录恢复信息。配置检查、重载或收发验证失败时，脚本尝试恢复部署前的站点配置。若进程意外中断，用相同参数重新执行部署命令，脚本会先恢复，再继续部署。若提示站点已被独立修改，先核对当前配置与错误信息指向的恢复记录，再决定保留哪一版。

**手动回退或撤下站点。** 升级已有站点成功后，脚本输出的 `Previous site` 是升级前的配置备份。回退时将它复制回 `/etc/nginx/conf.d/opa-relay.conf`，执行 `sudo nginx -t && sudo systemctl reload nginx`，再用下文的联调脚本验证收发。如需撤下整个转发站点，将该配置移出加载目录后执行同一重载命令。撤下后，该站点将停止转发。

## 如何联调

在 `OPA/OPA-relay/` 下用 Python 3.11+ 准备测试环境。以下示例使用 Linux 和仓库中的 CA 公共证书，Windows 示例和绑定步骤见[命令行客户端](client/README.md)。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install websockets==16.0 cryptography
.venv/bin/python tests/check_relay.py \
  wss://opa-ioa.com:9001/opa/v1/relay --ca ../OPA-center/deploy/opa-ioa-ca.crt
```

[站点检查](tests/check_relay.py)只使用自己建立的临时连接。它验证双向原文投递、频道隔离、握手和 HTTP 错误、1 MiB 边界、重连换号与断线后旧号返回 `202`。复测可直接重复最后一条命令。

**验证绑定和业务帧。** [测试客户端](client/README.md)可登录并签名续租，手工收发的测试文本没有业务签名。验证完整请求、回执和答复时，使用[双端签名联调](../OPA-center/tests/relay_v3.py)。测试双方均需使用专用账号，首次发布会接管所选 Agent。

## 本地回归

在仓库的 `OPA/OPA-relay/` 目录运行。前两条命令核对契约副本和绑定行为。后两条需要 Linux、OpenSSL、Nginx 和匹配的 Nchan 模块，请在隔离的测试环境运行。

```sh
.venv/bin/python tests/test_contracts.py -v
.venv/bin/python -m unittest discover -s client -v
PYTHON=.venv/bin/python sh tests/run-local.sh
.venv/bin/python tests/test_deploy.py -v
```

[部署回归](tests/test_deploy.py)为每个用例启动临时 Nginx 实例，检查首次部署与重复部署、证书更新、配置错误、升级失败恢复、站点隔离及命令行客户端收发和退出。自定义 Nginx 和 Nchan 路径用 `NGINX_BIN`、`NCHAN_MODULE` 指定。

## 服务器回环并发测试

[并发脚本](tests/relay_load.py)仅使用 Python 3.11+ 标准库，固定连接 `127.0.0.1`。在服务器上运行下列命令，脚本用临时证书和独立 Nginx + Nchan 测试 128、256、512 条 WSS 连接。每条 WSS 配一条持久 HTTPS 连接。运行前确认测试端口空闲，进程文件描述符上限至少 2048。

```sh
for i in 1 2 3; do
  OPA_RELAY_LOAD=1 OPA_TEST_PORT=29001 PYTHON=python3 sh tests/run-local.sh || exit 1
done
```

每档预热后测 60 轮。每条 WSS 取得独立连接号，按批并发投递。每条消息为 19 字节的唯一 JSON 文本，须同时收到 HTTP `201` 和目标连接上的相同原文。输出成功数与尝试数、已执行轮数、每秒成功投递数及从发出 POST 到 WSS 收件的 p50、p95、p99。出现错误时在当轮结束后停止并以非零状态退出。结果只代表同机回环下该批量的收发能力，不含建连、Gateway 验签和公网延迟。
