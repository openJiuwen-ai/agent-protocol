# 注册中心 API · 手工测试 curl 命令合集

> 基于 registry_openapi.yaml，覆盖一体机场景全部接口。
> 默认服务器：`http://127.0.0.1:8000`。
> 命令可直接复制到 bash 运行；每个接口选 1-2 个典型参数组合。

## 约定

- 成功响应只列关键字段，完整形状见 OpenAPI schema。
- 错误路径在每个接口末尾标注典型一种。
- 联调场景见末尾 §4。
- **数据库验证（SQLite）**：每个 curl 步骤后给出 `sqlite3` 命令，直接查 `$A2X_REGISTRY_DB` 验证落库效果。环境变量约定：
  ```bash
  # 730 单机 SQLite，路径由 registry.env 的 A2X_REGISTRY_HOME 决定
  export A2X_REGISTRY_DB="${A2X_REGISTRY_HOME:-/var/lib/a2x-registry}/registry.db"
  ```
- 表结构真源：[a2x_registry/common/db.py](../../a2x_registry/common/db.py) 的 `SCHEMA_SQL`（4 表：`registry_meta` / `service` / `image` / `instance`）。
- **镜像注册表以 `name` 为主键**：`name` 取代原 `framework` 的定位作用（主键 / 默认版本 / 检索）；`framework` 降级为纯展示字段（仍可按其筛选）；`framework_version` 更名 `version`（过渡期 `framework_version` 兼容回退、标记待删除）；新增 `description` / `package_path` / `image_archive_path` 纯文本字段与 `access_mode` 接入方式数组（每项 `{name, port, cmd}`）。接口路径 `{framework}` 全部改 `{name}`。
- **实例 status 落库（data JSON）**：`instance` 表无 `status` 列，status 存在行内 `data` JSON（`data.status`，注册默认 `运行`，gateway 据元戎 List 经 PATCH 写入 `停止`/`异常`/`运行`）。
- **注册中心不收心跳**：节点心跳 `/api/nodes/{node}/heartbeat` 与全局 `/api/lease-config` 已移除；实例存活由 gateway 轮询元戎 List、经 `PATCH` 写 `status`，注册中心不派生、不自动剔除。
- **实例创建 / 删除双模式**（按请求形状判模式，无开关字段）：
  - `POST /api/instances` 带 `runtime_spec` → **模式 B**：注册中心自己调元戎 `create_sandbox`、等探针通过（status=running）、取齐落点（node/address/instance_id 元戎回填）后才写条目回响应；`name = service_id = "{user}+{framework}"`（首个 `+` 拆分）、`kind` 由 `framework == "jiuwenswarm"` 判、`version` 必填（注销镜像在用校验用）、`image_name` 为镜像主键引用（推荐携带）。最坏耗时 ≈ 元戎超时(300s) + 等待上限(60s)，**调用方 HTTP 超时须大于该值（建议 ≥ 400s）**。需配置 `A2X_REGISTRY_YUANRONG_ENDPOINT`，否则 `501`。
  - `POST` 不带 `runtime_spec`、带 `node`/`address` → **模式 A**（向前兼容）：仅登记，元戎由调用方自己拉起。同时给两者以模式 B 为准（落点由元戎返回覆盖）。
  - `DELETE /api/instances/{service_id}?with_runtime=true` → 模式 B：先按条目 `instance_id` 调元戎 `delete_sandbox`，成功后删条目；缺省 → 模式 A 仅删条目。`{service_id}` 传 `ALL` → 批量删全部（逐条报结果、部分失败不回滚）。
  - 同 `service_id` 在途操作互斥：创建 / 删除进行中的并发请求回 `409 in_progress`。

## 构建二进制
以下命令在代码仓根目录执行。

```bash
uv sync
source .venv/bin/activate
# 加载环境变量
source ./build_test/registry.env

# 启动注册中心
a2x-registry
```

如果需要构建二进制，执行 `uv build` 即可，或者使用以下Pyinstaller命令。
```bash
# uv add pyinstaller
pyinstaller \
  --onefile \
  --name a2x-registry \
  --collect-submodules a2x_registry \
  --hidden-import uvicorn.logging \
  --hidden-import uvicorn.protocols.http.auto \
  --hidden-import uvicorn.protocols.websockets.auto \
  --hidden-import uvicorn.lifespan.on \
  --hidden-import uvicorn.loop \
  a2x_registry/backend/__main__.py
```

---

## 1. 镜像管理 `/api/images`

### 1.1 注册镜像

**接口**：`POST /api/images`
**场景**：镜像处理模块适配完成后，登记引用 + 元戎运行规格。

```bash
curl -X POST http://127.0.0.1:8000/api/images \
  -H "Content-Type: application/json" \
  -d '{
    "name": "opencode",
    "framework": "opencode",
    "description": "opencode 适配镜像",
    "package_path": "/pkg/opencode/",
    "image_archive_path": "/archive/opencode.tar",
    "version": "v0.2.0",
    "runtime_spec": {
      "runtime": "python3.11",
      "sandbox_type": "docker",
      "rootfs": {
        "imageurl": "harbor.local/adapted/opencode:v0.2.0-mod1.3",
        "user": "agentos",
        "ports": ["tcp:8080"]
      },
      "cpu": 1000,
      "memory": 2048,
      "ports": [{"port": 8080, "protocol": "tcp"}]
    },
    "access_mode": [
      {"name": "tui", "port": "2222", "cmd": "opencode"},
      {"name": "web", "port": "18789", "cmd": "opencode gateway --port 18789"}
    ],
    "env_vars": {"A2X_LLM_KEY": "${A2X_LLM_KEY}"},
    "workspace": "/app",
    "mounts": [{"source": "/data/agent", "target": "/data"}],
    "image_module_version": "v1.3",
    "uploaded_by": "user-01"
  }'
```

**预期响应** `200`：
```json
{"name": "opencode", "framework": "opencode", "version": "v0.2.0", "status": "registered"}
```

**效果**：按 `name + version` 幂等 upsert；该 name 首次注册时自动置为默认版本。`runtime_spec` 为不透明 JSON 透传，注册中心不解析其内部字段。`framework` 为纯展示字段（非主键）；`description` / `package_path` / `image_archive_path` / `access_mode` 为 §6 新增字段，落 `data` JSON。

> **name / version 校验（宽松）**：两者仍按不透明字符串透传，但会被用作 URL path 段（`DELETE /api/images/{name}/{version}`、`/launch-spec` 等）。为保证创建出来的记录后续一定能被寻址/删除，创建时只做最小校验：单项长度 ≤ 1024 字符；不得含 `/` 或控制字符（`\x00-\x1f`、`\x7f`）；不得为 `.` 或 `..`（HTTP 客户端会归一化）；`name` 额外不得含 `|`——它是 `image_sid` 中 name/version 的分隔符，出现在 name 里会让 `("a|b","c")` 与 `("a","b|c")` 撞同一主键（`version` 里的 `|` 不受限）；`name` + `version` 按最坏情况百分号编码后需能放进常见 8 KB 请求行（约 7 KB 预算，避免长中文名组合把 DELETE URL 撑爆）。其余字符（`:`、中文、空格等）原样接受，不做语义校验。约束为代码内常量，不提供对外配置。

**错误**：`runtime_spec` 缺失 -> `422`（pydantic 校验错误）；`version` 与过渡期 `framework_version` 均缺失 -> `400`；`uploaded_by` 为内置行保留身份 `system` -> `400`（防止覆写内置行或伪造不可删除的 system 行）；`name` / `version` / `framework_version` 超过 1024 字符、含 `/` 或控制字符、取值为 `.` / `..`，`name` 含 `|`，或 `name` + `version` 编码后超出路径预算 -> `422`。

**数据库验证**：
```bash
# 1. image 表新增一行（registry='images'），name/framework/version 为提升列，
#    data JSON 含 runtime_spec 透传 + §6 新字段
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT name, framework, version, is_default,
          json_extract(data,'$.runtime_spec.rootfs.imageurl') AS imageurl,
          json_extract(data,'$.runtime_spec.cpu') AS cpu,
          json_extract(data,'$.description') AS description,
          json_extract(data,'$.package_path') AS package_path,
          json_extract(data,'$.image_archive_path') AS archive_path
   FROM image WHERE registry='images' AND name='opencode';"
# 预期：opencode|opencode|v0.2.0|1|harbor.local/adapted/opencode:v0.2.0-mod1.3|1000|opencode 适配镜像|/pkg/opencode/|/archive/opencode.tar

# 2. registry_meta 已登记 'images'（启动期 create_registry）
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT registry, kind FROM registry_meta WHERE registry='images';"
# 预期：images|image
```

> **过渡期兼容**：请求体只带 `framework_version`（不带 `version`）也能注册——`version` 缺省时回退 deprecated `framework_version`。

### 1.2 查询镜像（按 name 过滤）

**接口**：`GET /api/images?name={name}`

```bash
# 按主键 name 过滤
curl 'http://127.0.0.1:8000/api/images?name=opencode'

# 按 framework 展示字段过滤（降级为普通筛选）
curl 'http://127.0.0.1:8000/api/images?framework=opencode'
```

**预期响应** `200`：
```json
[{
  "name": "opencode",
  "framework": "opencode",
  "description": "opencode 适配镜像",
  "package_path": "/pkg/opencode/",
  "image_archive_path": "/archive/opencode.tar",
  "version": "v0.2.0",
  "is_default": true,
  "access_mode": [{"name": "tui", "port": "2222", "cmd": "opencode"}],
  "image_module_version": "v1.3",
  "runtime_spec": {"runtime": "python3.11", "rootfs": {"imageurl": "..."}, "cpu": 1000, ...},
  "workspace": "/app",
  "mounts": [{"source": "/data/agent", "target": "/data"}],
  "env_vars": {"A2X_LLM_KEY": "${A2X_LLM_KEY}"},
  "uploaded_by": "user-01",
  "created_at": "2026-07-06T10:00:00Z"
}]
```

**效果**：扁平数组返回（一条目 = 一个 name 的一个版本），`runtime_spec` 为不透明透传。排序 `name asc, version_key desc`（同 name 新版本在前）。不传参数返回全部；`?name=` 按主键过滤，`?framework=` 按展示字段过滤。支持 `?size` / `?page` 分页。

**分页上限**：`size` 与全量结果数均受 `A2X_REGISTRY_MAX_PAGE_SIZE`（默认 4000）约束，严格大于即 `400`。`size=-1`（默认，返回全部）时若匹配行数 > 上限同样 `400`，需改用分页；等于上限放行。

```bash
# 单页超过上限 → 400
curl -i 'http://127.0.0.1:8000/api/images?size=4001'
# 预期：400，detail 含 "size=4001 exceeds max page size 4000"

# 边界放行（等于上限）
curl -i 'http://127.0.0.1:8000/api/images?size=4000&page=1'
# 预期：200（行数不足时返回实际行）

# 默认全量但匹配行数 > 上限 → 400（提示分页）
curl -i 'http://127.0.0.1:8000/api/images'
# 预期：镜像版本数 > 4000 时 400，detail 含 "result set (...) exceeds max page size 4000"
```

**数据库验证**：
```bash
# 对照 image 表中该 name 全部版本行 + 默认版本指针
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT name, version, is_default,
          json_extract(data,'$.image_module_version') AS mod_ver
   FROM image WHERE registry='images' AND name='opencode'
   ORDER BY is_default DESC, version;"
# 预期首行：opencode|v0.2.0|1|v1.3（is_default=1 排在前）
```

### 1.3 取运行规格（gateway 拉起前调用）

**接口**：`GET /api/images/{name}/launch-spec?version={ver}`

```bash
# 默认版本
curl http://127.0.0.1:8000/api/images/opencode/launch-spec

# 指定版本
curl 'http://127.0.0.1:8000/api/images/opencode/launch-spec?version=v0.2.0'
```

**预期响应** `200`：
```json
{
  "name": "opencode",
  "framework": "opencode",
  "version": "v0.2.0",
  "runtime_spec": {
    "runtime": "python3.11",
    "sandbox_type": "docker",
    "rootfs": {
      "imageurl": "harbor.local/adapted/opencode:v0.2.0-mod1.3",
      "user": "agentos",
      "ports": ["tcp:8080"]
    },
    "cpu": 1000,
    "memory": 2048,
    "ports": [{"port": 8080, "protocol": "tcp"}]
  },
  "access_mode": [
    {"name": "tui", "port": "2222", "cmd": "opencode"},
    {"name": "web", "port": "18789", "cmd": "opencode gateway --port 18789"}
  ],
  "env_vars": {"A2X_LLM_KEY": "${A2X_LLM_KEY}"},
  "workspace": "/app",
  "mounts": [{"source": "/data/agent", "target": "/data"}],
  "image_module_version": "v1.3"
}
```

**效果**：返回元戎运行规格（`runtime_spec` 不透明透传 + `access_mode`/`env_vars`/`workspace`/`mounts` 顶层字段，gateway 据 `access_mode` 选端口与启动命令）；不带 version 取默认版本。
**错误**：name 或版本不存在 -> `404 {"detail":"..."}`。

**数据库验证**：
```bash
# 默认版本路径：查 is_default=1 那一行的 data
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT version,
          json_extract(data,'$.runtime_spec.rootfs.imageurl') AS imageurl,
          json_extract(data,'$.runtime_spec.cpu') AS cpu,
          json_extract(data,'$.access_mode') AS access_mode
   FROM image
   WHERE registry='images' AND name='opencode' AND is_default=1;"
# 预期：v0.2.0|harbor.local/adapted/opencode:v0.2.0-mod1.3|1000|[{"name":"tui","port":"2222","cmd":"opencode"},...]
```

### 1.4 设默认版本

**接口**：`PUT /api/images/{name}/default`

```bash
# 假设此前已注册 opencode 的 v0.1.0 与 v0.2.0 两个版本
curl -X PUT http://127.0.0.1:8000/api/images/opencode/default \
  -H "Content-Type: application/json" \
  -d '{"version": "v0.2.0"}'
```

**预期响应** `200`：
```json
{"name": "opencode", "framework": "opencode", "default": "v0.2.0", "status": "updated"}
```

**效果**：清该 name 旧 `is_default`、置新版为 1。
**错误**：name 不存在 -> `404`；`version` 与过渡期 `framework_version` 均缺失 -> `400`。

**数据库验证**：
```bash
# 同 name 下应恰有一行 is_default=1（新版），其他均为 0
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT version, is_default
   FROM image WHERE registry='images' AND name='opencode'
   ORDER BY version;"
# 预期（两版本场景）：v0.1.0|0  /  v0.2.0|1
```

### 1.5 更新镜像字段（部分更新）

**接口**：`PATCH /api/images/{name}/{version}`
**场景**：镜像登记后只改部分可变字段（如 `description`），无需整条重注册覆盖。
**保护**：`uploaded_by="system"` 的内置行不可改写，返回 `400`（内置载体由启动预置维护）。

```bash
# 改纯文本字段 + 接入方式数组（未给字段保留旧值）
curl -X PATCH http://127.0.0.1:8000/api/images/opencode/v0.2.0 \
  -H "Content-Type: application/json" \
  -d '{
    "description": "opencode 适配镜像（更新后）",
    "package_path": "/pkg/opencode/v2/",
    "access_mode": [
      {"name": "tui", "port": "2222", "cmd": "opencode"},
      {"name": "web", "port": "18789", "cmd": "opencode gateway --port 18789"}
    ]
  }'

# runtime_spec 整体替换（不透明透传，不做字段级合并）
curl -X PATCH http://127.0.0.1:8000/api/images/opencode/v0.2.0 \
  -H "Content-Type: application/json" \
  -d '{
    "runtime_spec": {
      "runtime": "python3.12",
      "sandbox_type": "docker",
      "rootfs": {"imageurl": "harbor.local/adapted/opencode:v0.2.0-mod2.0"},
      "cpu": 2000,
      "memory": 4096
    }
  }'
```

**预期响应** `200`：返回更新后的完整镜像条目（`ImageEntry`），未给字段保留注册时的旧值：
```json
{
  "name": "opencode",
  "framework": "opencode",
  "description": "opencode 适配镜像（更新后）",
  "package_path": "/pkg/opencode/v2/",
  "image_archive_path": "/archive/opencode.tar",
  "version": "v0.2.0",
  "is_default": true,
  "runtime_spec": {"runtime": "python3.12", "rootfs": {"imageurl": "..."}, "cpu": 2000, ...},
  "access_mode": [{"name": "tui", ...}, {"name": "web", ...}],
  "uploaded_by": "user-01",
  "created_at": "2026-07-06T10:00:00Z"
}
```

**效果**：部分更新一行镜像的可变字段，**至少给一个字段**。可改 `framework` / `description` / `package_path` / `image_archive_path` / `runtime_spec` / `access_mode` / `env_vars` / `workspace` / `mounts`；`runtime_spec` 为不透明 JSON **整体替换**。主键 `name` / `version` 与 `is_default` **不可改**（默认版本走 `PUT …/default`）--请求里带这些字段会被忽略，若全部字段被忽略则等价空 body 返回 `400`。底层复用 `patch` 部分更新原语（`framework` 走提升列，其余字段读-改-写合并进 `data` JSON；SQL / etcd 两后端行为一致）。
**错误**：一个可改字段都不给 -> `400 {"detail":"at least one field must be provided"}`；`name@version` 不存在 -> `404 {"detail":"..."}`。

**数据库验证**：
```bash
# data JSON 中对应字段已更新；created_at 保留注册时间（不被清掉）
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT json_extract(data,'$.description') AS description,
          json_extract(data,'$.package_path') AS package_path,
          json_extract(data,'$.runtime_spec.rootfs.imageurl') AS imageurl,
          json_extract(data,'$.runtime_spec.cpu') AS cpu,
          json_extract(data,'$.created_at') AS created_at
   FROM image WHERE registry='images' AND name='opencode' AND version='v0.2.0';"
# 预期：opencode 适配镜像（更新后）|/pkg/opencode/v2/|harbor.local/adapted/opencode:v0.2.0-mod2.0|2000|<注册时的 created_at>
```

### 1.6 注销镜像

**接口**：`DELETE /api/images/{name}/{version}`

```bash
curl -X DELETE http://127.0.0.1:8000/api/images/opencode/v0.2.0
```

**预期响应** `200`：
```json
{"name": "opencode", "framework": "opencode", "version": "v0.2.0", "status": "deregistered"}
```

**效果**：先校验无在用实例（**主键关联优先**：实例行带 `image_name` 时按 `image_name + version` 匹配；无 `image_name` 的存量行退回 `framework + framework_version` 匹配，方向保守）-> 删镜像仓文件 -> 删条目（删的是默认版本则把最新版补为默认）。
**错误**：仍有在用实例 -> `409 {"detail":"image opencode@v0.2.0 still has N in-use instance(s); cannot deregister"}`；`uploaded_by="system"` 的内置行 -> `400`（内置载体不可删除）。

**数据库验证**：
```bash
# 1. image 表对应行已删除
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT COUNT(*) FROM image
   WHERE registry='images' AND name='opencode' AND version='v0.2.0';"
# 预期：0

# 2. 若删的是默认版本，应自动补一个新默认（同 name 下剩余行恰一行 is_default=1）
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT COUNT(*) FROM image
   WHERE registry='images' AND name='opencode' AND is_default=1;"
# 预期：1（如还有其他版本）或 0（如该 name 已无任何版本）
```

## 2. 实例管理 `/api/instances`

### 2.1 注册实例（模式 A，三方）

**接口**：`POST /api/instances`
**场景**：gateway 拿 launch-spec、调元戎拉起后，带落点注册（不带 `runtime_spec` → 模式 A，向前兼容）。

```bash
curl -X POST http://127.0.0.1:8000/api/instances \
  -H "Content-Type: application/json" \
  -d '{
    "service_id": "generic_3f9a1b2c",
    "kind": "三方",
    "framework": "opencode",
    "framework_version": "v0.2.0",
    "image_name": "opencode",
    "node": "192.168.0.12",
    "instance_id": "yr-inst-7f3a92",
    "address": "10.244.1.7:4096",
    "user": "user-01"
  }'
```

**预期响应** `200`：
```json
{
  "service_id": "generic_3f9a1b2c",
  "kind": "三方", "framework": "opencode", "framework_version": "v0.2.0",
  "address": "10.244.1.7:4096", "node": "192.168.0.12", "user": "user-01",
  "instance_id": "yr-inst-7f3a92",
  "image_name": "opencode",
  "created_at": "2026-07-06T10:00:00Z",
  "last_active_at": "2026-07-06T10:00:00Z",
  "status": "运行"
}
```

**效果**：`service_id` 幂等 upsert；重发即覆盖。`service_id` 由调用方（gateway）按 `instance_sid(user, framework)` 规则生成：`generic_` + `sha256("{user}\0{framework}")` 前 8 位十六进制（每用户每框架一个实例）。`instance_id` 为元戎实例 ID（gateway 拉起后回填；非元戎拉起可空、不做主键）；`image_name` 为镜像主键引用（可选；携带后镜像注销在用校验按主键关联，不受 framework 改名/共用值影响）；`status` 注册即 `运行`（落库 `data.status`）。

> **service_id 两套形态**：模式 A 由 gateway 按 `generic_<sha256 前 8 位>` 派生，模式 B 直接用 `name = "{user}+{framework}"` 作 `service_id`（见 2.1b）。注册中心对 `service_id` 只作幂等主键、不校验形态——两种形态在删除/查询/PATCH 上都按精确匹配语义工作，互不冲突（同一实例不会跨模式复用条目，形态不同即不同主键）。调用方应固定使用所处模式的生成规则，不要混用；后续版本计划统一为一种规则。

**错误**：缺 `node` 等必填字段 -> `400`（pydantic `422`）；`kind` 非 `三方`/`九问` -> `400`。

**数据库验证**：
```bash
# 1. instance 表新增一行（registry='instances'），data JSON 含 address/instance_id/image_name/status
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT service_id, kind, framework, framework_version, node, \"user\",
          json_extract(data,'\$.address') AS address,
          json_extract(data,'\$.instance_id') AS instance_id,
          json_extract(data,'\$.image_name') AS image_name,
          json_extract(data,'\$.status') AS status,
          json_extract(data,'\$.created_at') AS created_at
   FROM instance
   WHERE registry='instances' AND service_id='generic_3f9a1b2c';"
# 预期：generic_3f9a1b2c|三方|opencode|v0.2.0|192.168.0.12|user-01|10.244.1.7:4096|yr-inst-7f3a92|opencode|运行|2026-07-06T10:00:00Z

# 2. registry_meta 已登记 'instances'
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT registry, kind FROM registry_meta WHERE registry='instances';"
# 预期：实例注册表|instance
```

### 2.1b 创建实例（模式 B：注册中心直连元戎）

**接口**：`POST /api/instances`（请求体带 `runtime_spec`）
**场景**：gateway 组装好规格后单次调用注册中心，由注册中心调元戎创建（元戎成功 → 等 running → 取落点 → 写条目 → 回响应）。
**前置**：注册中心已配置元戎连接 env（否则 `501`）：

```bash
A2X_REGISTRY_YUANRONG_ENDPOINT="http://<yuanrong-frontend>:<port>" \
A2X_REGISTRY_YUANRONG_NAMESPACE=default \
A2X_REGISTRY_YUANRONG_TIMEOUT_SECONDS=300 \
A2X_REGISTRY_YUANRONG_WAIT_RUNNING_SECONDS=60 \
  a2x-registry
```

```bash
curl -X POST http://127.0.0.1:8000/api/instances \
  -H "Content-Type: application/json" \
  -d '{
    "name": "user-01+opencode",
    "workspace": "/app",
    "version": "v0.2.0",
    "image_name": "opencode",
    "runtime_spec": {
      "runtime": "python3.11",
      "sandbox_type": "docker",
      "rootfs": {
        "imageurl": "harbor.local/adapted/opencode:v0.2.0-mod1.3",
        "user": "agentos"
      },
      "cpu": 1000,
      "memory": 2048
    },
    "env_vars": {"A2X_LLM_KEY": "${A2X_LLM_KEY}"},
    "mounts": [{"source": "/data/agent", "target": "/data", "readonly": false}]
  }'
```

**预期响应** `200`（`service_id = name`；`kind` 由 `framework == "jiuwenswarm"` 判；`node`/`address`/`instance_id` 元戎回填）：
```json
{
  "service_id": "user-01+opencode",
  "kind": "三方", "framework": "opencode", "framework_version": "v0.2.0",
  "address": "10.244.1.7", "node": "192.168.0.12", "user": "user-01",
  "instance_id": "yr-inst-7f3a92",
  "image_name": "opencode",
  "created_at": "2026-07-06T10:00:00Z",
  "last_active_at": "2026-07-06T10:00:00Z",
  "status": "运行"
}
```

**效果**：
- 幂等——条目已存在且 `status=运行` → 直接回现有条目，**不二次拉起**（`instance_id` 不变）；条目存在但非运行 → 重新拉起并覆盖。
- 同 `service_id` 在途（创建/删除进行中）→ `409 {"detail":{"code":"in_progress",...}}`。
- `namespace` 以注册中心配置为准（请求里的 `namespace` 字段被忽略）。
- **curl 侧注意**：最坏耗时 ≈ 元戎超时 + 等待 running 上限（默认 360s），手动测试建议加 `--max-time 400`。
- **关闭等待（`A2X_REGISTRY_YUANRONG_WAIT_RUNNING_SECONDS=0`）**：创建后只取一次元戎快照即落库，不保证 `running`——快照 `status=running` → 条目 `运行`；失败状态（failed/error/deleted/stopped/killed）→ `502 yuanrong_failed`（不写条目，与等待路径同语义）；其余过渡态（如 starting）→ 条目 `停止`（默认列表不含，后续由 PATCH status 修正）。

**错误**：
- `name` 不含 `+` 或某一侧为空 / `workspace` 非绝对路径 / 缺 `version` / `runtime_spec.runtime` 或 `rootfs.imageurl` 缺失 / 出现元戎类字段（workspace/version/env_vars/mounts）却缺 `runtime_spec` / 两者都缺无法判模式 → `400`
- 未配置元戎 → `501 {"detail":{"code":"runtime_not_configured",...}}`
- 元戎创建 / 删除失败（含元戎侧同名实例冲突透传）→ `502 {"detail":{"code":"yuanrong_failed",...}}`
- 元戎请求 / 等待 running 超时 → `504 {"detail":{"code":"yuanrong_timeout",...}}`

**数据库验证**：
```bash
# 条目落库：service_id=name；data JSON 中 instance_id/image_name/address 均为元戎回填值
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT service_id, kind, framework, framework_version, node, \"user\",
          json_extract(data,'\$.address') AS address,
          json_extract(data,'\$.instance_id') AS instance_id,
          json_extract(data,'\$.image_name') AS image_name,
          json_extract(data,'\$.status') AS status
   FROM instance
   WHERE registry='instances' AND service_id='user-01+opencode';"
# 预期：user-01+opencode|三方|opencode|v0.2.0|<元戎 node_ip>|user-01|<元戎 sandbox_ip[:port]>|<元戎 instance_id>|opencode|运行

# 幂等验证：同 body 重复 POST 后 instance_id 不变、元戎侧实例数不增
```

### 2.2 注册实例（模式 A，九问）

```bash
curl -X POST http://127.0.0.1:8000/api/instances \
  -H "Content-Type: application/json" \
  -d '{
    "service_id": "generic_9c21d4e5",
    "kind": "九问",
    "framework": "jiuwen-report",
    "framework_version": "v1.0.0",
    "node": "192.168.0.11",
    "instance_id": "yr-inst-2b5c41",
    "address": "10.244.2.3:8080",
    "user": "user-02"
  }'
```

**效果**：九问流程与三方一致，仅 `kind=九问`、framework 来自一体机预置镜像注册表。不带 `instance_id`（非元戎拉起）也可注册，回执 `instance_id` 为空串。

**数据库验证**：
```bash
# instance 表中 kind='九问' 行
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT service_id, framework, framework_version, node, \"user\",
          json_extract(data,'\$.instance_id') AS instance_id
   FROM instance WHERE registry='instances' AND kind='九问';"
# 预期：generic_9c21d4e5|jiuwen-report|v1.0.0|192.168.0.11|user-02|yr-inst-2b5c41
```

### 2.3 查询实例（按 node 过滤 + 含异常）

**接口**：`GET /api/instances?node={ip}&include_unhealthy={bool}`

```bash
# 默认只回运行中
curl http://127.0.0.1:8000/api/instances

# 按节点过滤 + 含异常（运维诊断用）
curl 'http://127.0.0.1:8000/api/instances?node=192.168.0.12&include_unhealthy=true'
```

**效果**：`status` 为落库字段（`data.status`：运行 / 停止 / 异常，gateway 据元戎 List 经 PATCH 写入，注册中心不派生）；`include_unhealthy=false` 默认只回 `运行`（`停止`/`异常` 均被过滤，SQL 下推 `COALESCE(json_extract(data,'$.status'),'运行')='运行'`）。
**支持的 filter key**：`include_unhealthy` / `node` / `framework` / `kind` / `user`（白名单）。不在白名单的 key（如 `instance_id`、`foo`）**被忽略、无过滤效果，仍返回 `200` 全集**（`instance_id` 不是查询维度，需求澄清 §1.1；与 OpenAPI 契约一致，未知 query 参数按忽略语义处理）。

**分页上限**：`size` 与全量结果数均受 `A2X_REGISTRY_MAX_PAGE_SIZE`（默认 4000）约束，严格大于即 `400`。`size=-1`（默认）时按当前过滤后的行数判定（`include_unhealthy=false` 只数 `运行` 行，`true` 数全部），超上限 `400`，需改用分页。

```bash
# 单页超过上限 → 400
curl -i 'http://127.0.0.1:8000/api/instances?size=4001'
# 预期：400，detail 含 "size=4001 exceeds max page size 4000"

# 含异常全量但行数 > 上限 → 400（运维诊断也需分页）
curl -i 'http://127.0.0.1:8000/api/instances?include_unhealthy=true'
# 预期：实例行数 > 4000 时 400，detail 含 "result set (...) exceeds max page size 4000"
```

**数据库验证**：
```bash
# 对照 instance 表中该 node 上的全部实例（status 落库在 data JSON）
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT service_id, kind, framework, node, \"user\",
          json_extract(data,'\$.address') AS address,
          json_extract(data,'\$.status') AS status
   FROM instance WHERE registry='instances' AND node='192.168.0.12';"
# 预期：列出该 node 全部实例（含 data.status='停止'/'异常' 但默认查询被过滤的行）

# 索引命中校验（EXPLAIN QUERY PLAN 应走 idx_instance_node）
sqlite3 "$A2X_REGISTRY_DB" \
  "EXPLAIN QUERY PLAN
   SELECT * FROM instance WHERE registry='instances' AND node='192.168.0.12';"
# 预期：SEARCH ... USING INDEX idx_instance_node (registry=? AND node=?)
```

### 2.4 变更实例（元戎迁移后 / 状态更新）

**接口**：`PATCH /api/instances/{service_id}`
**场景**：gateway 在元戎迁移、node/address/instance_id 改变时更新；或据元戎 List 置 `status`（`停止`/`异常`/`运行`）。四个字段至少给一个；`service_id` 不变。

```bash
# 场景 A：元戎迁移（node + address + instance_id 回填）
curl -X PATCH http://127.0.0.1:8000/api/instances/generic_3f9a1b2c \
  -H "Content-Type: application/json" \
  -d '{"node": "192.168.0.20", "address": "10.244.3.9:4096", "instance_id": "yr-inst-9d1e07"}'
```

```bash
# 场景 B：状态更新（gateway 据元戎 List 置 停止）
curl -X PATCH http://127.0.0.1:8000/api/instances/generic_3f9a1b2c \
  -H "Content-Type: application/json" \
  -d '{"status": "停止"}'
```

**预期响应** `200`：返回更新后的 InstanceEntry（service_id 不变）。
**错误**：service_id 不存在 → `404`；四个字段一个都不给 → `400`；`status` 不在 `运行`/`停止`/`异常` 枚举 → `400`。

**数据库验证**：
```bash
# 场景 A：instance 表中该 service_id 的 node 列 + data.address/instance_id 已更新
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT service_id, node,
          json_extract(data,'\$.address') AS address,
          json_extract(data,'\$.instance_id') AS instance_id
   FROM instance WHERE registry='instances' AND service_id='generic_3f9a1b2c';"
# 预期：generic_3f9a1b2c|192.168.0.20|10.244.3.9:4096|yr-inst-9d1e07

# 场景 B：data.status 已落库
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT service_id, json_extract(data,'\$.status') AS status
   FROM instance WHERE registry='instances' AND service_id='generic_3f9a1b2c';"
# 预期：generic_3f9a1b2c|停止

# 场景 B 后：默认查询（只回运行）应无该实例；include_unhealthy=true 可见
curl 'http://127.0.0.1:8000/api/instances'
# 预期：[]（generic_3f9a1b2c 已置 停止）
curl 'http://127.0.0.1:8000/api/instances?include_unhealthy=true'
# 预期：含 generic_3f9a1b2c，status="停止"
```

### 2.5 删除实例（模式 A：仅删条目）

**接口**：`DELETE /api/instances/{service_id}`（不带 `with_runtime`）

```bash
curl -X DELETE http://127.0.0.1:8000/api/instances/generic_3f9a1b2c
```

**预期响应** `200`：
```json
{"service_id": "generic_3f9a1b2c", "deleted": true}
```

**效果**：删注册条目（元戎停止由 gateway 完成）；幂等——再删一次返回 `deleted: false`。

**数据库验证**：
```bash
# 1. instance 表该行已删除
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT COUNT(*) FROM instance
   WHERE registry='instances' AND service_id='generic_3f9a1b2c';"
# 预期：0

# 2. 再次 DELETE 后再查（幂等验证）：依然 0，且响应体 deleted=false
curl -s -X DELETE http://127.0.0.1:8000/api/instances/generic_3f9a1b2c
# 预期响应：{"service_id":"generic_3f9a1b2c","deleted":false}
```

### 2.5b 删除实例（模式 B：先调元戎后删条目）

**接口**：`DELETE /api/instances/{service_id}?with_runtime=true`
**场景**：注册中心先按条目 `instance_id` 调元戎 `delete_sandbox`，元戎成功（含元戎本就不存在的幂等情形）后删条目。

```bash
# 单个删除（需配置元戎连接，见 §2.1b 前置）
curl -X DELETE 'http://127.0.0.1:8000/api/instances/user-01+opencode?with_runtime=true' \
  --max-time 400
```

**预期响应** `200`：
```json
{"service_id": "user-01+opencode", "deleted": true, "runtime_deleted": true}
```

**效果与边界**：
- 条目不存在 → `{"deleted": false, "runtime_deleted": false}`（幂等，不调元戎）
- 条目无 `instance_id`（模式 A 登记未回填）→ 仅删条目，`runtime_deleted: false`
- 元戎已无该实例（404）→ 视作已删、继续删条目，`runtime_deleted: true`
- 元戎失败 / 超时 → `502` / `504`，**条目保留**（重试可再删）
- 同 `service_id` 有在途创建 / 删除 → `409 in_progress`

### 2.5c 批量删除全部实例（ALL）

**接口**：`DELETE /api/instances/ALL[?with_runtime=true]`

```bash
# 仅删全部条目（模式 A）
curl -X DELETE http://127.0.0.1:8000/api/instances/ALL

# 先调元戎后删条目（模式 B，逐条并发限流）
curl -X DELETE 'http://127.0.0.1:8000/api/instances/ALL?with_runtime=true' \
  --max-time 400
```

**预期响应** `200`（部分失败不回滚、逐条报结果）：
```json
{
  "total": 3,
  "deleted": 2,
  "results": [
    {"service_id": "user-01+opencode", "deleted": true},
    {"service_id": "user-02+aider", "deleted": true},
    {"service_id": "user-03+crewai", "deleted": false, "error": "yuanrong timeout"}
  ]
}
```

**效果**：`ALL` 批量**不整体 409**——个别在途条目在该条 `results[].error` 记 `"in_progress"`，其余照常处理。暂不提供过滤条件。

**数据库验证**：
```bash
# 成功删除后 instance 表清空（或仅剩失败条目）
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT service_id FROM instance WHERE registry='instances';"
# 预期：仅列出 results 中 deleted=false 的条目（全部成功则为空）
```

---

## 3. 节点心跳（已移除）

注册中心**不再接收节点心跳**：`POST /api/nodes/{node}/heartbeat` 与 `GET/POST /api/lease-config` 已移除（调用返回 `404`）。

实例存活由 gateway 周期轮询**元戎 List** 掌握：不在运行的实例经 `PATCH /api/instances/{service_id}` 置 `停止` / `异常`（见 §2.4 场景 B）；注册中心不派生状态、不自动剔除。

---

## 4. 分布式高可用 `/api/ha/*`（后续版本，730 不实现）

> 730 单机 SQLite 不实现 HA；接口契约已在 OpenAPI 标注 `[后续版本]`，与开发计划 P1-2「`ha/` 模块整体不建」一致。下列命令仅供后续版本联调参考。

### 4.1 查询当前成员集

```bash
curl http://127.0.0.1:8000/api/ha/members
```

**预期响应** `200`：
```json
{"members": ["192.168.0.11", "192.168.0.12", "192.168.0.13"]}
```

### 4.2 变更成员集（奇偶校验）

```bash
curl -X POST http://127.0.0.1:8000/api/ha/members \
  -H "Content-Type: application/json" \
  -d '{"members": ["192.168.0.11", "192.168.0.12"]}'
```

**预期响应** `200`：
```json
{"members": ["192.168.0.11"], "warning": "偶数台，未激活 192.168.0.12"}
```

**效果**：偶数成员集自动去尾 + 告警，保证 Raft 多数派为奇数。

### 4.3 查询当前主（leader）

```bash
curl http://127.0.0.1:8000/api/ha/leader
```

**预期响应** `200`：
```json
{"leader": "192.168.0.11"}
```

**效果**：任一节点据 Raft 权威回主；注册中心据此把 nginx 指向主，gateway 不直接调用。

> **数据库验证**：当前不实现 HA，无对应业务表，跳过数据库验证。

---

## 5. 典型联调场景

### 场景 A：gateway 拉起一个新实例（模式 A 端到端，向前兼容）

```bash
# 1. 取运行规格
curl http://127.0.0.1:8000/api/images/opencode/launch-spec

# 2. gateway 调元戎拉起（注册中心不参与），得到 address=10.244.1.7:4096

# 3. 注册实例（含元戎返回的 instance_id）
curl -X POST http://127.0.0.1:8000/api/instances \
  -H "Content-Type: application/json" \
  -d '{
    "service_id": "generic_3f9a1b2c",
    "kind": "三方", "framework": "opencode", "framework_version": "v0.2.0",
    "node": "192.168.0.12", "instance_id": "yr-inst-7f3a92",
    "address": "10.244.1.7:4096", "user": "user-01"
  }'

# 4. gateway 周期轮询元戎 List 维持 status（注册中心不收心跳）：
#    发现实例不在运行时经 PATCH 置 停止/异常（见 §2.4 场景 B）
```

**数据库验证（场景 A）**：
```bash
# 端到端落库校验：实例入库（status 默认 运行）
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT service_id, kind, framework, node,
          json_extract(data,'\$.address') AS address,
          json_extract(data,'\$.instance_id') AS instance_id,
          json_extract(data,'\$.status') AS status
   FROM instance
   WHERE registry='instances' AND service_id='generic_3f9a1b2c';"
# 预期：generic_3f9a1b2c|三方|opencode|192.168.0.12|10.244.1.7:4096|yr-inst-7f3a92|运行
```

### 场景 B：实例落点迁移

```bash
# 1. gateway 检测到元戎迁移、新 address + 新 instance_id
# 2. 更新实例条目（service_id 不变）
curl -X PATCH http://127.0.0.1:8000/api/instances/generic_3f9a1b2c \
  -H "Content-Type: application/json" \
  -d '{"node": "192.168.0.20", "address": "10.244.3.9:4096", "instance_id": "yr-inst-9d1e07"}'

# 3. gateway 后续轮询元戎 List 发现实例仍运行 -> status 保持 运行
#    （注册中心不收心跳、不自动剔除，无需任何额外调用）
```

**数据库验证（场景 B）**：
```bash
# 1. 实例已迁到新 node，address 已更新；service_id 不变
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT service_id, node, json_extract(data,'\$.address') AS address
   FROM instance WHERE registry='instances' AND service_id='generic_3f9a1b2c';"
# 预期：generic_3f9a1b2c|192.168.0.20|10.244.3.9:4096

# 2. 旧 node='192.168.0.12' 下已无该实例
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT COUNT(*) FROM instance
   WHERE registry='instances' AND service_id='generic_3f9a1b2c' AND node='192.168.0.12';"
# 预期：0
```

### 场景 C：镜像版本下线

```bash
# 1. 确认无在用实例
curl 'http://127.0.0.1:8000/api/instances?framework=opencode&framework_version=v0.2.0'

# 2. 注销镜像（返回 409 image_in_use 则先迁走实例）
curl -X DELETE http://127.0.0.1:8000/api/images/opencode/v0.2.0
```

**数据库验证（场景 C）**：
```bash
# 1. image 表对应版本行已删除
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT COUNT(*) FROM image
   WHERE registry='images' AND name='opencode' AND version='v0.2.0';"
# 预期：0

# 2. 该 name 下若仍有其他版本，应恰有一行 is_default=1（自动补默认）
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT version, is_default
   FROM image WHERE registry='images' AND name='opencode'
   ORDER BY is_default DESC, version;"
# 预期：剩余版本中恰一行 is_default=1；若该 name 已无版本则空

# 3. 注销前的在用实例校验：instance 表中引用该 fw+ver 的行（DELETE 镜像前应已迁走）
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT COUNT(*) FROM instance
   WHERE registry='instances' AND framework='opencode' AND framework_version='v0.2.0';"
# 预期（成功下线后）：0（镜像可删的前提就是无在用实例）
```

### 场景 D：实例停止（gateway 据元戎 List 置 停止/异常）

> 注册中心不收心跳、不派生状态、不自动剔除。gateway 轮询元戎
> List 发现实例不在运行时，经 PATCH 写 `status`；`instance` 行**不会**被自动删除。

```bash
# 1. 前置：generic_3f9a1b2c 已注册且 status=运行（见场景 A）

# 2. gateway 轮询元戎 List 发现实例已停 -> PATCH 置 停止
curl -X PATCH http://127.0.0.1:8000/api/instances/generic_3f9a1b2c \
  -H "Content-Type: application/json" \
  -d '{"status": "停止"}'

# 3. 默认查询（只回运行）应无该实例
curl 'http://127.0.0.1:8000/api/instances'
# 预期：[]

# 4. 运维诊断用 include_unhealthy=true -> 可见，status="停止"，条目仍在
curl 'http://127.0.0.1:8000/api/instances?include_unhealthy=true'
# 预期：含 generic_3f9a1b2c，status="停止"

# 5. 元戎侧实例恢复（或 gateway 重新拉起并注册同 service_id）-> PATCH 置回 运行
curl -X PATCH http://127.0.0.1:8000/api/instances/generic_3f9a1b2c \
  -H "Content-Type: application/json" \
  -d '{"status": "运行"}'
curl 'http://127.0.0.1:8000/api/instances'
# 预期：generic_3f9a1b2c 再次出现在默认列表
```

**数据库验证（场景 D）**：
```bash
# status 落库在 data JSON；条目不会被自动删除
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT service_id, json_extract(data,'\$.status') AS status
   FROM instance WHERE registry='instances' AND service_id='generic_3f9a1b2c';"
# 预期（步骤 2 后）：generic_3f9a1b2c|停止
# 预期（步骤 5 后）：generic_3f9a1b2c|运行
```

### 场景 E：注册中心重启 -> 实例数据不丢

**场景**：注册中心重启后，实例数据在 SQLite 中不丢；`status` 为落库字段，重启后保持重启前的值（无内存态需要恢复——心跳活性已不存在）。

```bash
# 0. 前置：generic_3f9a1b2c 已注册，status=运行（见场景 A）

# 1. 重启注册中心（Ctrl+C 停止后重新启动）
#    ./build_test/a2x-registry

# 2. 重启后查询：实例仍在，status 保持落库值（运行）
curl 'http://127.0.0.1:8000/api/instances?node=192.168.0.12'
# 预期：含 generic_3f9a1b2c，status="运行"
```

**数据库验证（场景 E）**：
```bash
# 重启后实例仍在库中（SQLite 持久化，不受重启影响）
sqlite3 "$A2X_REGISTRY_DB" \
  "SELECT service_id, node, json_extract(data,'\$.status') AS status
   FROM instance
   WHERE registry='instances' AND node='192.168.0.12';"
# 预期：列出该 node 全部实例，status 与重启前一致
```

### 场景 F：模式 B 全流程（注册中心直连元戎，端到端）

> 前置：注册中心以元戎 env 启动（见 §2.1b）。元戎不可达时可用 mock 替身
> （`blackbox/tools/mock_yuanrong.py`，`MOCK_PORT=18888 MOCK_LOG=/tmp/mock.log python mock_yuanrong.py`）。
> 自动化脚本版：`tests/e2e/instance_mode_b_cases.sh`（自拉起环境，49 断言）。

```bash
# 1. 创建（模式 B）：注册中心调元戎、等 running、落点回填
curl -X POST http://127.0.0.1:8000/api/instances \
  -H "Content-Type: application/json" --max-time 400 \
  -d '{
    "name": "user-01+opencode", "workspace": "/app",
    "version": "v0.2.0", "image_name": "opencode",
    "runtime_spec": {"runtime": "python3.11",
      "rootfs": {"imageurl": "harbor.local/adapted/opencode:v0.2.0-mod1.3"}}
  }'
# 预期：200，node/address/instance_id 为元戎回填值

# 2. 幂等：同 body 重复 POST
# 预期：200，instance_id 不变（不二次拉起）

# 3. 在用校验（主键关联）：镜像注销被拦
curl -X DELETE http://127.0.0.1:8000/api/images/opencode/v0.2.0
# 预期：409 image_in_use

# 4. 删除（模式 B）：先元戎后条目
curl -X DELETE 'http://127.0.0.1:8000/api/instances/user-01+opencode?with_runtime=true' \
  --max-time 400
# 预期：200 {"service_id":"user-01+opencode","deleted":true,"runtime_deleted":true}

# 5. 镜像此时可注销
curl -X DELETE http://127.0.0.1:8000/api/images/opencode/v0.2.0
# 预期：200
```

**验证要点**：步骤 1 后 `cat /tmp/mock.log` 应有一条 `{"event":"create","name":"user-01+opencode","namespace":"default",...}`（namespace 为注册中心配置）；步骤 4 后元戎收到对应 DELETE；步骤 2 全程元戎实例数不增。

---

## 6. 错误码速查

| HTTP | 场景 | 响应体 |
|------|------|--------|
| `400` | 注册镜像 spec.rootfs.imageurl 缺失 / 镜像 PATCH 一个可改字段都不给 / PATCH status 不在 运行/停止/异常 枚举 / 元戎客户端模式下，创建入参非法（name 无 `+`、workspace 非绝对路径、缺 version、runtime_spec 缺 runtime 或 rootfs.imageurl、无法判模式） | `{"detail":"..."}` |
| `404` | 取不存在的 name launch-spec / PATCH 不存在的 service_id / 调已移除的节点心跳 `/api/nodes/{node}/heartbeat` 或 `/api/lease-config` | `{"detail":"..."}` |
| `409` | 注销在用镜像 | `{"code":"image_in_use","detail":"...","instances":[...]}` |
| `409` | 同 service_id 有在途创建 / 删除（实例模式 B，含 DELETE 单个抢锁超时；ALL 批量不整体 409、逐条记 error） | `{"detail":{"code":"in_progress","detail":"..."}}` |
| `501` | 模式 B 请求（POST 带 runtime_spec / DELETE with_runtime=true）但注册中心未配置元戎连接 | `{"detail":{"code":"runtime_not_configured","detail":"..."}}` |
| `502` | 元戎创建 / 删除失败（外部依赖，含元戎侧同名实例冲突透传）；注销镜像时镜像仓删除接口失败 | `{"detail":{"code":"yuanrong_failed","detail":"..."}}` 或 `{"detail":"..."}` |
| `504` | 元戎请求 / 等待 running 超时（实例模式 B） | `{"detail":{"code":"yuanrong_timeout","detail":"..."}}` |

> `401` / `403` 鉴权错误不在 730 范围（不启鉴权），后续版本启用 `auth/` 模块后补充。
> 注：`/api/nodes/{node}/heartbeat` 与 `/api/lease-config` 已移除，调用返回 `404`。
> 模式 B 错误体的 `detail` 为对象 `{"code","detail"}`（FastAPI 包装在顶层 `detail` 下）；模式 A / 镜像侧错误体 `detail` 为字符串。

---

## 7. 运行模式路由裁剪与接口废弃标记

### 7.1 Appliance 模式不挂载 `/api/datasets` 路由

```bash
# 终端 A：以 appliance 模式启动（memory 存储无需外部 etcd）
export A2X_REGISTRY_HOME="$(mktemp -d)"
A2X_REGISTRY_MODE=appliance A2X_REGISTRY_DB_KIND=memory A2X_REGISTRY_PORT=18003 a2x-registry

# 终端 B：等待镜像路由就绪（最多约 15s）后，验证数据集、构建、心跳接口均为路由级 404
for _ in $(seq 1 30); do
  curl -sf http://127.0.0.1:18003/api/images >/dev/null && break
  sleep 0.5
done
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18003/api/datasets
curl -s -w '\n%{http_code}\n' -X POST http://127.0.0.1:18003/api/datasets/ds/build \
  -H 'Content-Type: application/json' -d '{}'
curl -s -w '\n%{http_code}\n' -X POST http://127.0.0.1:18003/api/datasets/ds/services/svc/heartbeat \
  -H 'Content-Type: application/json' -d '{}'
```

预期：三个请求都返回 `404`，且响应体为 `{"detail":"Not Found"}`。

```bash
# OpenAPI 中不含任何 /api/datasets 路径，且保留镜像/实例路由
curl -s http://127.0.0.1:18003/openapi.json | python3 -c '
import sys, json
paths = json.load(sys.stdin)["paths"]
assert not any(p.startswith("/api/datasets") for p in paths), paths.keys()
assert "/api/images" in paths and "/api/instances" in paths
print("appliance OpenAPI check: OK")
'
```

预期：输出 `appliance OpenAPI check: OK`。

### 7.2 Generic 模式保留挂载且标记 deprecated

```bash
# 终端 A：不带 A2X_REGISTRY_MODE（或为空）以 generic 模式启动
export A2X_REGISTRY_HOME="$(mktemp -d)"
unset A2X_REGISTRY_MODE
a2x-registry

# 终端 B：等待 dataset 服务初始化完成后，GET /api/datasets 仍正常返回 200，且 OpenAPI 中 34 个 /api/datasets HTTP 操作全部 deprecated
for _ in $(seq 1 30); do
  curl -sf http://127.0.0.1:8000/api/datasets >/dev/null && break
  sleep 0.5
done
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/api/datasets
curl -s http://127.0.0.1:8000/openapi.json | python3 -c '
import sys, json
spec = json.load(sys.stdin)
ops = [op for p, item in spec["paths"].items() if p.startswith("/api/datasets") for m, op in item.items() if m in ("get", "post", "put", "patch", "delete")]
assert len(ops) == 34 and all(op.get("deprecated") is True for op in ops)
print("generic deprecated check: OK (34 operations)")
'
```

预期：`GET /api/datasets` 返回 `200`，Python 校验输出 `generic deprecated check: OK (34 operations)`。

### 7.3 非法 `A2X_REGISTRY_MODE` 全入口拒绝启动

验证绕过 `__main__` 的直接 `uvicorn` 启动路径也不会静默回落 generic（命令可直接在前台执行）：

```bash
# 大小写错误（appliance 拼成了 Appliance）：进程立即非 0 退出
A2X_REGISTRY_HOME="$(mktemp -d)" A2X_REGISTRY_MODE=Appliance \
  python -m uvicorn a2x_registry.backend.app:app --port 18004
echo "exit=$?"

# 拼写错误（appliacne）：同样立即非 0 退出
A2X_REGISTRY_HOME="$(mktemp -d)" A2X_REGISTRY_MODE=appliacne a2x-registry
echo "exit=$?"
```

预期：两条命令均立即失败退出（退出码非 `0`），错误信息包含 `ValueError: unknown A2X_REGISTRY_MODE=...; accepts only '' (generic) or 'appliance'`，不会启动 HTTP 服务。
