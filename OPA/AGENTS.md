# OPA 开发指引

- [OPA-center](OPA-center/README.md) 用 Rust 实现组织目录、登录、绑定和管理页。[OPA-relay](OPA-relay/README.md) 用 Nginx 和 Nchan 按连接号转发消息。两者各自部署，Gateway 负责业务验签和确认。
- 修改接口时，从 [Center 设计](OPA-center/docs/README.md)或 [Relay 设计](OPA-relay/docs/README.md)核对用例、OpenAPI、报文样例和受影响的测试。模块根目录的发布副本与各自 `docs/` 下的同名文件保持一致。Center 包含 `openapi.yaml`、`center.yaml` 和 `permission-presets.yaml`，Relay 包含 `openapi.yaml` 和 `frame.schema.json`。
- 按[离线检查](README.md#离线检查)核对契约。跨服务联调和[隔离压测](OPA-center/deploy/test/README.md)需保留两个模块的相对位置。分别记录离线检查与实际联调结果。
- OPA 仅在服务器构建。传输 Center 源码前使用 Git LFS 取回完整离线依赖并核对摘要。遵循 [Center 部署与升级](OPA-center/deploy/README.md)和 [Relay 部署说明](OPA-relay/README.md#如何部署)。开发机不编译、不构建镜像，也不运行会触发构建的命令。仅提交配置模板和公开信任材料，私钥、密码、会话凭据与运行数据库留在仓外。
