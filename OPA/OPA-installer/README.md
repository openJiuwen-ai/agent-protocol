# OPA 0.1.0 单包安装

适用于 Windows x64、CPython 3.12 和个人版宿主。用户只需此 ZIP 和已配置好的宿主。安装不访问软件源，不修改宿主源码或虚拟环境。默认新建独立实例。向已有原生 Gateway 增量安装见第 5 节。仅需静态 Peer 消息的用户可跳过安装，按 Gateway 的 docs/zh/reference/peer-sdk.md 配置内置 basic_peer 的身份和信任。

## 1. 准备宿主

- Gateway 使用签名清单 `plugin.yaml` 中 `gateway` 指定的完整提交。新包默认从 [agent-gateway](https://gitcode.com/openJiuwen/agent-gateway) 的 `feature/OAP` 选取固定提交 `b2cdbd121`，带有 `gateway_branch` 的包要求干净检出和原生 Peer SDK。当前安装器拒绝旧补丁包。其虚拟环境需包含 aiohttp 3.14.5、E2A 0.3.x、httpx 0.27 以上且低于 1、cryptography 和 PyYAML。
- Worker 使用 Jiuwenswarm v0.2.11 检出 c9c4335ee3bc6dc77a9c47b54a859587958bdf23 及其独立虚拟环境。Worker 保留原生声明的 `openjiuwen-agent-gateway` 客户端提交 `6fe2da369`，E2A 与 Gateway 服务对齐。Web 还需要原生 frontend/dist、Worker 环境的 Playwright 和本机 Edge。
- 准备 Git 和两个已验证的干净检出。安装会检查提交和实际导入路径。模型配置、账号密码、私钥和 Direct 证书不随包分发。

[版本清单](scripts/host_versions.json) 默认固定业务 Gateway 到 `feature/OAP` 的 `b2cdbd121`，无需补丁。仅显式指定 `--oap-branch` 时解析分支最新提交。签名包记录完整提交，Worker SDK 保持 `6fe2da369`。可用 `--gateway-source` 指定镜像。

## 2. 校验与安装

在 PowerShell 中替换示例路径和两个指纹。通过可信发布渠道取得指纹，先验证整个 ZIP，再运行里面的工具。解压目录必须为空，实例目录必须尚不存在，位于两个宿主和解压目录之外，且仅当前用户可访问。

```powershell
$zip = 'D:\Downloads\opa-gateway-plugin-0.1.0-py312-win_amd64.zip'
$sha = '<发布方给出的 ZIP SHA256>'
$pub = '<发布方给出的公钥 SHA256>'
if ((Get-FileHash $zip).Hash -ne $sha) { throw 'ZIP SHA256 mismatch' }
$pkg = 'D:\packages\opa-0.1.0'
Expand-Archive -LiteralPath $zip -DestinationPath $pkg
$instance = 'D:\instances\opa-1'
$gw = 'D:\agent-gateway'
$sw = 'D:\jiuwenswarm'
$gp = "$gw\.venv\Scripts\python.exe"
$wp = "$sw\.venv\Scripts\python.exe"
& "$pkg\install.ps1" -Publisher $pub -InstanceHome $instance -GatewayRoot $gw -GatewayPython $gp -SwarmRoot $sw -WorkerPython $wp -Web
```

等价入口为 `& $gp -I -B "$pkg\install.py" --help`。安装程序核验签名、逐文件摘要、版本和依赖，加载 Gateway 应用和 V2 事件，向新 Worker 注册主人、秘书插件及三个 Skill。实例写入成功后可移走解压目录。运行期间保持宿主和实例路径不变。

### 统一插件的个人 Web

使用包含 `worker_dependency` 的新版签名包。在上面的全新双端 Relay 安装命令中保留 `-Web`，追加 `-PersonalWeb -WorkerGatewayRoot 'D:\agent-gateway-worker'`。该目录是 Jiuwenswarm 0.2.11 单独使用的干净 SDK 检出 `6fe2da369`。可追加 `-OpaAccounts 'D:\private\owners.json'` 设置逐账号接待策略。Python 入口对应 `--target all --profile relay --web --personal-web --worker-gateway-root PATH` 和可选的 `--opa-accounts PATH`。

该配置安装单个 `opa-collaboration-extended` 插件和三个 Skill，启用 Work 自动权限模式并关闭记忆。使用下节的 `launch.py start` 一起启动两端，使本轮 E2A 授权一致。保持默认安装参数可继续使用两个独立插件。新配置使用独立实例目录，旧数据不会自动转移。工作文件夹需本人检查和授权。

动态登录的个人 Web 实例未指定账号策略文件时，首次登录并在线后可在 OPA 账号页选择个人工作文件夹。启动器从实例的 `gateway/resources/examples` 读取随包模板，从 `personal-folders/<身份目录>/inputs` 读取个人输入。界面会显示当前账号的输入路径。预览后由用户确认绑定。已绑定的个人副本可在「OPA → 账号 → 重置工作目录绑定」确认解除，原文件保留，随绑定启用的接待策略同时停用。外部管理的策略和工作目录不提供此操作。

## 3. 启动本机 Relay 和 Web

### 统一管理单实例

新版 ZIP 的 `plugin.yaml` 带有 `managed_launch: 1`。完整安装后用 Gateway 解释器执行以下命令。

```powershell
$i = Get-Content "$instance/instance.json" -Raw -Encoding UTF8 | ConvertFrom-Json
& $i.gateway_python -I -B "$instance/launch.py" start --open-web
```

启动器先等待本次 Worker 日志出现 `runtime worker agent_ready`，再启动 Gateway 和已选的 Web 前端。浏览器由 Worker 解释器打开。首次 Web 登录由用户在授权窗口完成。固定账号无 Web 安装使用 `start`，在终端输入密码，也可用 `--password-stdin` 从受保护的管道读取一行密码。密码不会写入命令行或启动状态。

在另一个终端设置相同的 `$instance`，读取上面的 `$i`。按需查询或停止。

```powershell
& $i.gateway_python -I -B "$instance/launch.py" status --json
& $i.gateway_python -I -B "$instance/launch.py" stop
```

`status` 返回本次受管启动的状态快照、端口和日志目录。固定账号的 `online` 表示启动时已核对发布路由，`awaiting_login` 表示启动时留待 Web 登录。后续在线状态以 Web 为准。日志位于 `runs/<运行 ID>/`。关闭自动打开的浏览器或在启动终端按 Ctrl+C 也会清理本次子进程。外部编排的实例由编排器统一停止。原有分进程命令不受该状态文件管理。

### 分进程启动

在三个终端中分别运行以下命令。每个终端先设定上面的 `$instance`。等终端 1 或 `worker/data/logs/full.log` 出现**本次启动**的 `runtime worker agent_ready` 后，再启动 Gateway。待 Web 启动后再打开浏览器。

Jiuwenswarm 0.2.11 可能先输出 `startup stage=ready`，此时 Agent 仍在初始化。Gateway 在首次连接时读取 Agent 就绪状态。若启动过早导致登录超时，保留 Worker 运行，等到上述信号后依次关闭浏览器、按 Ctrl+C 停止 Gateway，再重新执行终端 2 和 3 的命令。

```powershell
# 终端 1
$i = Get-Content "$instance\instance.json" -Raw -Encoding UTF8 | ConvertFrom-Json
& $i.worker_python -I -B "$instance\launch.py" worker
# 终端 2
$i = Get-Content "$instance\instance.json" -Raw -Encoding UTF8 | ConvertFrom-Json
& $i.gateway_python -I -B "$instance\launch.py" gateway
# 终端 3
$i = Get-Content "$instance\instance.json" -Raw -Encoding UTF8 | ConvertFrom-Json
& $i.worker_python -I -B "$instance\launch.py" browser
```

使用启动器打开带本地授权 Cookie 的独立 Edge 窗口。在左侧选择 OPA，登录自己的 Center 账号。给 browser 加 --check 可仅检查登录表单。按宿主界面配置模型后再发起协作。登录需要网络和可用的默认 Agent，默认不替换已有绑定。Center 和 Relay 分别使用 opa-ioa.com 的 9000 和 9001 端口。

默认回环端口 --agent-port 18881、--backend-port 18882、--tui-port 18883、--web-port 18884。若有冲突，三个命令使用同一组新端口。先退出账号并关闭浏览器，再在 Gateway 和 Worker 终端依次 Ctrl+C。异常中断后若 gateway/web-owner.token 残留，确认旧进程已退出后再移走该文件，不要分享文件内容或实例目录。

## 4. 可选安装方式

- `-DependenciesOnly` 或 `--dependencies-only` 仅解出目标角色的 Python 模块和依赖。这个目录不包含启动器、已注册的插件或 Web 登录配置。请勿同时指定 Web、账号、名片、Direct 或增量安装参数。

- 单独安装 Worker 用 -Target worker，保留 -Publisher、-InstanceHome、-SwarmRoot 和 -WorkerPython。单独安装 Gateway 用 -Target gateway，保留 -Publisher、-InstanceHome、-GatewayRoot、-GatewayPython，并提供 -Account alice -Agent desk。各端使用不同的新目录，同机通过相同的 --agent-port 通信。-Web 仅用于完整安装。
- 固定账号可通过 -Profiles 指定本机 JSON 文件，内容为 profile ID 到策略的映射。省略时初始映射为空。未指定账号的 Web 登录会从 Center 发现可用名片。非 Web 模式启动 Gateway 时在终端输入 Center 密码，主人操作需宿主提供已认证的 Web 用户。
- Direct 在固定账号参数之外添加 -Profile direct -Binding D:\secure\direct.json。复制 config/direct.example.json 到包外，填写本端节点、对端地址映射、证书 SHA256 和本地 mTLS 文件绝对路径。另一端配置互信及对应监听节点。Direct 替代 Relay，仍需 Center。不要改动签名包。
- 安装器不预装日历。统一 Work 插件使用[个人工作文件夹](../examples/README.md)，在 Gateway 环境安装受限执行依赖并检查绑定。旧部署不自动切换。
- 默认安装模式要求新实例目录。安装失败时查看第一个报错，修复宿主版本、依赖或证书后重试。需要复查时分别执行 launch.py check-gateway 和 launch.py check-worker，使用对应的解释器。

## 5. 向已有原生 Gateway 增量安装

用于使用长期有效的 `config-gateway.yaml` 和原生启动命令的个人版 Gateway。先按第 2 节校验并解压新版 ZIP，设置 `$pkg`、`$pub`、`$gw` 和 `$gp`。下例在同一个 PowerShell 中运行，路径相对当前目录。已有独立 ZIP Web 实例会临时重建配置，不使用这个入口。

1. 停止目标 Gateway。使用与原启动命令相同的工作目录和环境，包括加载器使用的目录变量。若启动时用 `--dotenv` 或命名实例，先在安装终端设置相同变量。将示例中的路径、账号和 Agent 替换为实际值。数据目录是原来的 `AGENT_GATEWAY_DATA_DIR`，配置文件必须存在。OPA 文件放在新的私有目录。
2. 预览实际部署位置，核对 V2 目录和宿主版本。预览会使用原生锁、临时目录和 OPA 加载检查，不部署插件或改写配置。

```powershell
$data = '.\my-gateway\data'
$config = "$data\config\config-gateway.yaml"
$addon = '.\my-gateway\opa-addon'
$base = @('--target','gateway','--publisher',$pub,'--home',$addon,'--gateway-root',$gw,'--gateway-python',$gp,'--existing-config',$config,'--gateway-data-dir',$data)
$identity = @('--account','alice','--agent','desk')
& $gp -I -B "$pkg\install.py" @base @identity --dry-run
```

3. 确认预览通过后执行安装。PowerShell 包装器对应参数是 `-Target gateway -ExistingConfig $config -GatewayDataDir $data`，并支持 `-DryRun` 和 `-Uninstall`。

```powershell
& $gp -I -B "$pkg\install.py" @base @identity
```

4. 按原有方式启动 Worker 和 Gateway。交互式终端会提示输入 Center 密码。服务模式通过服务的凭据管理机制注入 `OPA_INSTANCE_PASSWORD`，不要将密码写进命令、配置或日志。固定账号可加 `--profiles`，Direct 模式另见第 4 节。插件沿用宿主 Web 认证，主人身份需要对应已验证的 Web 用户。该模式不接管 Web 登录、不安装 Worker 插件和 Skill，不使用 `launch.py`。完整的本机 Web 登录仍使用第 2 节。
5. 卸载前停止 Gateway，使用同一份安装包和参数。成功后再按原命令启动。

```powershell
& $gp -I -B "$pkg\install.py" @base --uninstall
```

安装器会在配置文件旁备份原配置和合并结果，备份可能包含宿主凭据，请限制访问。它追加 Application 目录和已有白名单，在宿主解析出的共享 V2 目录新增 `gateway.opa`，将默认 WebSocket 客户端切换为 OPA，保持其他插件、Peer 绑定、通道和目录设置。遇到已有 OPA、显式 basic 或禁用的 Peer、启用的 basic_peer、其他已选专用客户端或禁用的 V2 会停止。检查第三方扩展时只读清单，不执行任意第三方代码。动态注册的互斥客户端仍可能在启动时产生冲突，应查看 Gateway 启动日志。

卸载会撤回配置增量、移走 OPA 的 V2 包，保留备份、停用的文件和运行数据。有后续无关改动时保留这些改动。如 OPA 自有配置或包内容被修改，先人工核对再重试。不要在运行期间移动安装目录。
