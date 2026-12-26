# OPA-center 服务器部署与升级

项目只使用 `opa-ioa.com`。以下命令在该服务器的 `OPA-center/` 源码目录执行。只在服务器构建，开发机负责准备和传输源码、锁定依赖、模型及校验清单。正式机已运行 Center 时，直接执行[升级](#upgrade)，不要再次初始化。

## 1. 准备发布包

离线依赖包由 Git LFS 管理。在有网络的源码准备环境安装 Git LFS，从仓库根目录执行以下命令。向构建服务器传输源码时带上完整的 `cargo-vendor.tar.xz`，传输后核对 SHA-256。离线构建服务器无需访问 Git。

```sh
git lfs pull --include="OPA/OPA-center/deploy/cargo-vendor.tar.xz"
git lfs ls-files --long --include="OPA/OPA-center/deploy/cargo-vendor.tar.xz"
```

回到服务器上的 `OPA-center/` 源码目录，执行 `sha256sum deploy/cargo-vendor.tar.xz`，确认结果与上面的完整对象 ID 一致。

服务器需有 Linux x86_64、Rust 1.91+、musl 目标及 C 工具链、binutils、tar、xz、systemd、Nginx、OpenSSL、curl、Python 3.11+ 和 PyYAML。核实源码与依赖摘要后，使用非特权构建账号执行下列命令。仅在更新锁定依赖时在服务器运行 [vendor.sh](vendor.sh)。

```sh
sh deploy/build-linux.sh
sha256sum dist/opa-center-linux-x86_64.tar.gz
```

构建脚本使用 [Cargo.lock](../Cargo.lock)、[离线依赖](cargo-vendor.tar.xz)和随包模型，运行测试并生成静态发行包。以下运维步骤在受信任的源码和包上以 root 执行。升级前请安排停写窗口。

升级前可用[性能回归脚本](test/README.md)在隔离环境使用同一套脚本测量已部署版本和候选程序。要检查吞吐量随并发数的变化，运行[满载测试](test/README.md#capacity)。两项都无需先切换线上版本。

## 2. 仅首次部署

<a id="trust"></a>

### 2.1 证书和目录

当前客户端 CA 证书的 SHA-256 指纹为 `FD:08:29:44:A6:26:47:C6:88:22:81:7A:6C:FE:D6:B0:25:10:27:F9:CE:8C:31:EA:D1:D1:61:39:D5:6C:5E:70`。通过受信任的项目渠道核对后，可在专用浏览器配置的证书管理器中将其导入为受信任的证书颁发机构。脚本可用 `--ca` 指定证书，无需更改系统信任库。切勿关闭证书校验。

Nginx 使用 `/etc/opa-center/tls/preview-9000/` 下的 `server.crt` 和 `server.key`，并与 Relay 共用项目私有测试 CA。由运维通过安全渠道准备上述两份文件及 `ca.crt`。域名必须为 `opa-ioa.com`，私钥仅 root 可读。核对 `openssl x509 -in /etc/opa-center/tls/preview-9000/ca.crt -noout -fingerprint -sha256` 与[客户端证书](opa-ioa-ca.crt)指纹。未启用公网 CA 或自动续期。

先核对 [Center 服务单元](opa-center.service)、[站点模板](opa-center.nginx)和[正式配置](center.production.yaml)。下列步骤适用于尚无 Center 服务、账号、数据库、密钥和配置的空环境。重复执行前先核对现场，不要覆盖已有文件。

```bash
set -euo pipefail
umask 077
cfg=/etc/opa-center
db=/var/lib/opa-center
base=/opt/opa-center
pkg=dist/opa-center-linux-x86_64.tar.gz
rel="$base/releases/$(sha256sum "$pkg" | cut -d' ' -f1)"
for p in "$cfg/center.yaml" "$cfg/cursor.key" "$cfg/bootstrap-password" "$cfg/tls/loopback.key" \
         "$db/center.sqlite3" "$base/current" "$rel" /etc/systemd/system/opa-center.service \
         /etc/nginx/conf.d/opa-center.conf; do
    test ! -e "$p" && test ! -L "$p" || exit 1
done
openssl verify -purpose sslserver -verify_hostname opa-ioa.com \
  -CAfile "$cfg/tls/preview-9000/ca.crt" "$cfg/tls/preview-9000/server.crt"
useradd --system --user-group --home-dir "$db" --no-create-home --shell /usr/sbin/nologin opa-center
install -d -m 755 "$base" "$base/releases" "$rel"
tar --no-same-owner -xzf "$pkg" -C "$rel"
(cd "$rel" && sha256sum -c SHA256SUMS)
chmod -R a+rX "$rel"
ln -s "$rel" "$base/current"
install -d -m 700 -o opa-center -g opa-center "$db"
install -d -m 750 -o root -g opa-center "$cfg" "$cfg/tls"
openssl rand -out "$cfg/cursor.key" 32
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -days 3650 -subj /CN=opa-ioa.com -addext subjectAltName=DNS:opa-ioa.com \
  -addext extendedKeyUsage=serverAuth -addext basicConstraints=critical,CA:FALSE \
  -keyout "$cfg/tls/loopback.key" -out "$cfg/tls/loopback.pem"
chgrp opa-center "$cfg/cursor.key" "$cfg/tls/loopback."{pem,key}
chmod 640 "$cfg/cursor.key" "$cfg/tls/loopback."{pem,key}
```

`loopback.pem` 仅用于 Nginx 校验回环上游 `127.0.0.1:18443`。浏览器和 Gateway 只信任外部入口的 CA。

### 2.2 创建首个管理员并撤掉引导配置

在同一 Bash 会话执行。初始密码不进入命令参数、日志或发行包。systemd 以临时凭据向服务提供口令，首次启动成功后移除引导段和临时单元配置，保留 root 专用初始口令文件供首次登录。

```bash
openssl rand -base64 32 >"$cfg/bootstrap-password"
chmod 600 "$cfg/bootstrap-password"
install -m 640 -g opa-center deploy/center.production.yaml "$cfg/center.yaml"
cat >>"$cfg/center.yaml" <<'YAML'
bootstrap:
  username: admin
  passwordFile: /run/credentials/opa-center.service/bootstrap
YAML
install -m 644 deploy/opa-center.service /etc/systemd/system/opa-center.service
drop=/etc/systemd/system/opa-center.service.d
install -d -m 755 "$drop"
printf '[Service]\nLoadCredential=bootstrap:/etc/opa-center/bootstrap-password\n' >"$drop/initial.conf"
systemctl daemon-reload
systemctl enable --now opa-center.service
probe() {
    curl -fsS --noproxy '*' --retry 10 --retry-connrefused --retry-delay 1 \
      --cacert "$cfg/tls/loopback.pem" --connect-to opa-ioa.com:9000:127.0.0.1:18443 \
      https://opa-ioa.com:9000/opa/v1/center/ -o /dev/null
}
probe
install -m 640 -g opa-center deploy/center.production.yaml "$cfg/center.yaml"
unlink "$drop/initial.conf"
systemctl daemon-reload
systemctl restart opa-center.service
probe
install -m 644 deploy/opa-center.nginx /etc/nginx/conf.d/opa-center.conf
nginx -t
systemctl reload nginx
curl -fsS --noproxy '*' --cacert "$cfg/tls/preview-9000/ca.crt" \
  --resolve opa-ioa.com:9000:127.0.0.1 https://opa-ioa.com:9000/opa/v1/center/ -o /dev/null
```

按[首次登录](../README.md#admin-access)取得 `admin` 初始密码并修改。确认新密码可登录后，在服务器上执行 `sudo unlink /etc/opa-center/bootstrap-password`。改密后文件内容不会同步更新，重启也不会重设密码。管理员无需为自己创建助手或名片。

[Relay](../../OPA-relay/README.md) 单独部署。入口使用 TCP 9000 和 9001，保留 Nginx 转发的带端口 `Host`。不对外开放 18443 和临时试运行端口 18444。

<a id="upgrade"></a>

## 3. 升级已部署的 Center

两种权限模式均要求每个账号至多一个助手，同一助手可有多张名片。若旧库有账号持有多个助手，候选版本会拒绝启动并保留原数据。先在原版本下备份并确认保留对象，处理冲突后再升级。详见[旧库升级与权限检查](../docs/目录与权限.md#config)。

使用同一份已校验的源码和服务器构建包。在服务器上用 root 运行下列命令。将 `--activate` 后的路径替换为上一条命令打印的 `Verified staging directory`。

```sh
bash deploy/preflight.sh
python3 deploy/server.py
python3 deploy/server.py --activate /var/tmp/opa-center.XXXXXXXX
systemctl is-active opa-center nginx
```

第一步发布前验证把数据库复制到临时目录，用候选版本在 `127.0.0.1:18444` 试运行。激活时暂停服务，在 `/var/backups/` 保存数据库、配置、服务单元与旧版本路径，切换 `current`，检查回环和对外 HTTPS。若失败，脚本尝试回滚。升级保持现有权限、密钥和账号，不重新写入 `bootstrap`。`publicUrl` 与数据库绑定，改变域名或端口前须另做备份和迁移。

[证书检查](check-tls.sh)只读检查三个 TLS 入口，任一证书剩余不足 30 天则失败。项目测试 CA 的签发私钥未保留。到期前准备新的证书及客户端信任材料，协调切换后复测。

<a id="gateway"></a>

## 4. 联调

从客户端的 `OPA-center/` 目录运行。需要 Python 3.11+、websockets 16、cryptography、httpx 和 jsonschema。用专用测试账号替换 `bob`，按提示输入密码。首次上线会接管所选助手。

```sh
python ../OPA-relay/client/relay_client.py --url wss://opa-ioa.com:9001/opa/v1/relay \
  --ca deploy/opa-ioa-ca.crt receive \
  --center https://opa-ioa.com:9000/opa/v1/center --username bob
```

在「我的资料 → 助手 → 绑定与公钥」核对路由，保持连接约 35 秒后核对续租，按 Ctrl+C 正常退出后检查离线状态。双端联调会创建并注销两个随机测试账号，按设计保留已用名称和历史公钥记录，仅在获准验收时运行。

```sh
python tests/relay_v3.py --self-register --url https://opa-ioa.com:9000/opa/v1/center \
  --relay wss://opa-ioa.com:9001/opa/v1/relay --ca deploy/opa-ioa-ca.crt \
  --domain opa-ioa.com
```
