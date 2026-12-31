# OPA 离线分发

发布机使用 Python 3.12、setuptools、wheel、cryptography 和 Git。使用干净检出，在安装器目录运行。四个业务库和静态资源来自 HEAD，分发工具来自当前安装器目录。构建不打包工作区日志、账号、密钥或验收环境。版本 0.1.0 面向 Windows x64、Linux x86_64/aarch64（glibc 2.17+）、CPython 3.12 和 Jiuwenswarm v0.2.11，Worker 使用独立 SDK `6fe2da369`。

[版本清单](scripts/host_versions.json) 默认固定业务 Gateway 到 `feature/OAP` 的 `b2cdbd121`，无需补丁。仅显式指定 `--oap-branch` 时解析分支最新提交。签名包记录完整提交，Worker SDK 保持 `6fe2da369`。可用 `--gateway-source` 指定镜像。

```powershell
$env:OPA_WHEELHOUSE = 'D:/release/deps'
python -m pip download --only-binary=:all: --platform win_amd64 --python-version 312 --implementation cp --abi cp312 --dest $env:OPA_WHEELHOUSE -r requirements.txt
python -m pytest test_bundle.py
python build.py --key D:/secure/release.seed --dependencies $env:OPA_WHEELHOUSE --output D:/release/opa-gateway-plugin-0.1.0-py312-win_amd64.zip
```

发布密钥为仓库外的 32 字节 Ed25519 私钥种子。构建端独立发布并认证输出的 ZIP SHA256 和公钥 SHA256。用户先核对归档再解压执行。仅本地测试可将 --key 及其参数替换为 --test-key，临时密钥不会写盘。更新依赖时重新审核 dependencies.json 中的文件名和 SHA256。包内 .lock 是所需 wheel 相对路径清单，哈希统一由签名覆盖。宿主提供 Core、E2A、aiohttp、httpx、cryptography 和 PyYAML。Gateway 的离线依赖还包含 `quickjs-ng==0.18.0.2` 的 `cp310-abi3-win_amd64` wheel，用于执行获准的工作文件夹工具。Worker 不加载该组件。测试签名源码包只能用于配套脚本验证，正式签名、编译和 Windows 实机运行需另行验收。

## Windows PowerShell 构建入口

在安装器目录运行 `.\scripts\build.ps1 -TestKey` 生成临时签名的 Wheel ZIP，或用 `-Key D:\secure\release.seed` 指定正式密钥。可用 `-OutputDirectory` 和 `-Wheelhouse` 指定输出目录和离线依赖目录。构建器通过 uv 准备隔离的 Python 3.12 环境。

```powershell
$package = & .\scripts\build.ps1 -TestKey -PassThru
uv run --no-project --python 3.12 python ../quickstart/opa.py setup --plugin-zip $package.PluginZip
```

默认输出到 `dist/`，每次生成独立文件名和同名指纹 JSON。构建器在本机 `dist/.receipts/` 按 SHA256 记录指纹。安装时只使用显式传入的 ZIP。没有本机构建记录时需显式传入可信的 `--fingerprint-file` 。

## 源码目录

[目录解析模块](scripts/opa_layout.py) 以安装器的父目录为 OPA 源码根目录。安装器自动读取随仓库提供的 [config/opa-layout.json](config/opa-layout.json)。所有路径均相对于 OPA 源码根目录。当前仓库使用这份映射，用户无需指定文件或调整命令。自定义源码布局可按下表覆盖所需的键，未指定的键使用默认路径。路径必须位于源码根目录内。运行验收时可用 `OPA_HOST_HOME` 单独指定外部工作目录。

| 键 | 默认路径 | 用途 |
|---|---|---|
| service | `service` | 服务包，包含 `opa_service.communication` |
| common、gateway、worker | `plugins/common`、`plugins/gateway`、`plugins/worker` | 两端共享包和插件 |
| ca | `installer/config/opa-ioa-ca.crt` | 发布所需的公开 CA 证书 |
| examples | `examples` | 已提交的 budget-qa、meeting 工作区模板 |
| host | `examples/opa-quickstart` | 源码验收脚本、配置和运行目录 |

Gateway 安装 Service、Common 和 Gateway 插件，Worker 安装 Common 和 Worker 插件。安装器检查 Service 内置的通信模块。离线实例无需读取源码映射。迁移时须将四个包、公开证书和模板放入同一 Git 检出，发布前在服务器验证。

## 源码接入与运维

1. [宿主版本清单](scripts/host_versions.json) 和 [校验脚本](scripts/host_versions.py) 管理当前宿主配对。[build.py](build.py) 从同一清单读取 ZIP 的宿主提交和分支。
2. [接入检查](scripts/integrate_gateway_opa.py) 和 [检出校验](scripts/gateway_checkout.py) 只读验证提交、工作树和原生 Peer SDK。
3. [安装依赖](scripts/install_gateway_opa.py) 和 [部署扩展](scripts/install_gateway_extensions.py) 均使用上述目录映射。
4. [登录](tools/opa_login.py) 和 [准备测试用户](tools/prepare_opa_test_users.py) 是旧协议的手动运维工具，安装过程不会自动调用。

## 开发机源码 ZIP 验证

本机验收在验收工作目录运行 `.\scripts\setup.ps1 -FromSource`，每次从当前工作区生成并安装新的测试包。只需生成 ZIP 时，从安装器目录运行以下命令。需要预先准备的离线第三方 wheel 目录和一个全新的输出路径。

```powershell
python -B build.py --test-key --test-sources --dependencies $env:OPA_WHEELHOUSE --output .test-runtime/opa-test.zip
```

该模式直接归档当前工作区四个项目 src 下的源码与静态资源，包括尚未提交的文件。只接受一次性测试密钥，清单 source 为 local-test-sources，不生成 OPA wheel，不用于发布。使用输出的两个指纹执行 验收目录中的 ZIP 安装及消息测试。正式包仍需在服务器验证 wheel、依赖元数据及发布签名。

## 发布前安装验证

用户入口见 [离线安装说明](README.md)。在一次性目录解压待测包后运行以下测试。使用发布渠道提供的可信指纹。测试会在临时实例中部署扩展、角色和 Skill，不替换用户绑定。

```powershell
$env:OPA_BUNDLE = 'D:/release/extracted'
$env:OPA_PUBLISHER = '<公钥 SHA256>'
$env:OPA_GATEWAY_ROOT = 'D:/agent-gateway'
$env:OPA_SWARM_ROOT = 'D:/jiuwenswarm'
$env:OPA_WORKER_PYTHON = 'D:/jiuwenswarm/.venv/Scripts/python.exe'
& D:/agent-gateway/.venv/Scripts/python.exe -B -m pytest test_install.py
```

安装测试需要 Gateway 解释器中的 pytest 和验收工作目录下的测试辅助脚本。实际安装不需要这些测试依赖。另按包内 README 启动新实例，运行 browser --check 验证登录页。

## Linux Wheel ZIP

在 OPA-installer 目录运行 `bash scripts/build.sh --test-key`。uv 准备 CPython 3.12 构建环境，默认按本机架构构建。使用 `--target-platform linux_x86_64` 或 `--target-platform linux_aarch64` 指定目标，使用 `--key PATH` 替代测试密钥时传入 32 字节 Ed25519 原始私钥。仅本地源码包可用 `--from-source --test-key`。

标准输出为新 ZIP 的路径。默认输出在 dist，旁边的 JSON 包含公钥和 ZIP 的 SHA256。首次构建需联网或用 `--wheelhouse PATH` 提供完整依赖。通用 wheel 沿用 dependencies.json，架构相关 wheel 使用 linux-wheels.json。跨机器传输时从可信渠道单独提供指纹。安装步骤见 [Quickstart](../quickstart/README.md)。
