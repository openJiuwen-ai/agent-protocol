# 快速上手 OPA 协议

在这个目录下，你可以使用一个简单的测试项目来体验 OPA 协议带来的多 agent 协作的能力。

## 环境依赖

- 浏览器：Windows x64 使用 Edge，Linux x86_64 或 ARM64 需要图形桌面和可用的 Chrome 或 Edge。
- 准备 Git、uv、Node.js 和 npm。
- 首次安装需要联网，uv 会准备 Python 3.12。
- 保留同级的 [OPA-installer](../OPA-installer/BUILD.md)。

下面的命令请在agent-protocol 仓库根目录下执行。

## 1. 创建 OPA 协议插件安装包 ZIP

从 release 处获取协议插件安装包以及对应的签名 json 文件，或是通过下面的方法进行在发布服务器构建。

已有分发包时直接进入第 2 步。

构建机应使用包含 OPA 源码与示例的已提交版本。按目标系统选择命令。临时签名密钥仅用于本地体验。

**Windows PowerShell**

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\OPA\OPA-installer\scripts\build.ps1 -TestKey
```

**Linux Bash**

```bash
bash OPA/OPA-installer/scripts/build.sh --test-key
```

记下输出的 ZIP 路径。后续命令在两个系统上相同。

### 获取项目测试 CA

我们提供了一个默认的测试用的网页提供用户管理功能。为了使用这个页面，需要在安装前执行：

```shell
uv run --no-project --python 3.12 python OPA/quickstart/opa.py export-ca --plugin-zip "path/to/opa.zip"
```

命令只读取证书，核对 DER SHA-256 指纹，保存到 `OPA/quickstart/config/opa-ioa-ca.crt`。可用 `--output PATH` 指定新文件，不覆盖已有文件。此操作不验证整个 ZIP，也不会写入系统信任库。请从可信渠道核对[证书说明和指纹](../OPA-center/deploy/README.md#trust)，浏览器测试建议使用独立配置。证书轮换时须同步更新受信任的指纹。

## 2. 安装测试环境并配置连接服务器

将引号中的路径替换为 OPA 协议插件安装包对应的实际路径。

```shell
uv run --no-project --python 3.12 python OPA/quickstart/opa.py setup --plugin-zip "path/to/opa.zip"
```

如果采用本仓库构建的包则使用本机签名记录。其他来源的包需在命令末尾加 `--fingerprint-file "path/to/opa.json"`，指纹文件应从可信渠道获取。安装器会准备 Gateway 和 Jiuwenswarm 的独立环境、OPA 插件和 Web 登录组件。实例保存在 `OPA/quickstart/.test-runtime/web`，不会覆盖已有实例。

默认使用 ZIP 内的项目服务器。自建环境请在安装前将 [server.example.json](config/server.example.json) 复制为 server.json。如果需要进行修改，需要填写组织域名 `organization`、完整 HTTPS 地址 `organization_center_url` 和完整 WSS 地址 `relay_url`。其他主机必须指定 `ca_file`，例如 `"my-org-ca.crt"`，使用相对于该配置目录的路径或绝对路径。提供可验证两端的 PEM 公共 CA 证书，不要提供私钥。项目服务器可保留 `null` 使用包内证书。

如需切换连接的服务器，请停止原实例，将整个 `OPA/quickstart/.test-runtime` 目录改名备份，再重新安装。

## 3. 启动并登录

依赖安装完成后运行:

```shell
uv run --no-project --python 3.12 python OPA/quickstart/opa.py start
```

保留终端，在自动打开的浏览器中左侧的 tab 列表中选择 **OPA**，使用自己的组织账号登录。没有账号时先[注册账号和名片](https://opa-ioa.com:9000/opa/v1/center/)。（如出现连接断开的字样，则刷新页面即可）

默认 Web 地址为 `http://127.0.0.1:18884/`。请使用自动打开的窗口，它带有本次启动的本机访问凭据。端口冲突时在启动命令末尾加 `--web-port 18885`。切换浏览器可加 `--browser chrome` 或 `--browser edge`。

**可选：预设 AI 模型。** 如果需要在多个不同实例共享同一个 AI 模型配置，可以使用文件配置。将 [model.example.json](config/model.example.json) 复制为 `OPA/quickstart/config/model.json`。填写模型提供商 `MODEL_PROVIDER`、模型标识 `MODEL_NAME`、服务基础地址 `API_BASE` 和密钥 `API_KEY`。远程地址使用 HTTPS，本机回环地址也可使用 HTTP。请使用模型供应商提供的基础地址，例如 `https://model.example/v1`。如果没有填写则默认需要使用 web 内的配置。启动时读取该文件，已在 Web 中选用的自定义模型可能使用独立配置。

## 4. 停止与再次启动

关闭 web 页面即可结束整个实例的前后端，或是可以在启动终端按 Ctrl+C，或在另一个终端从agent-protocol 仓库根目录运行以下命令查看状态和停止实例。

```shell
uv run --no-project --python 3.12 python OPA/quickstart/opa.py status
uv run --no-project --python 3.12 python OPA/quickstart/opa.py stop
```

再次使用时只需执行第 3 步。

运行数据和日志保留在本机，请勿分享 `.test-runtime`。
