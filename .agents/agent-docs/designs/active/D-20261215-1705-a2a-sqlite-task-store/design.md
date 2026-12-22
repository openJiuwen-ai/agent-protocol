---
id: D-20261215-1705-a2a-sqlite-task-store
title: A2A 可选 SQLite 任务存储
slug: a2a-sqlite-task-store
status: approved
approved-date: 2026-12-15
stage: active
type: D
author: YiyangShao
author_email: shaoyiyang@huawei.com
reviewers: []
created: 2026-12-15
updated: 2026-12-15
domain: storage
modules: [A2A/cpp-sdk]
files: []
tags: [a2a, sqlite]
scope: 单机服务端的任务快照、归属、列表和取消
related: [D-20261209-1803-a2a-list-tasks-interop]
---

# A2A 可选 SQLite 任务存储

## 1. 设计定位

服务重启后，调用者应能用原任务 ID 取回已提交的状态、历史和产物。SDK 负责保存应用交给 TaskStore 的快照。执行器恢复、外部文件备份和断线事件重放由应用处理。重启读取 WORKING 只表示最后记录的状态，避免重新触发业务操作。

## 2. 官方对标与必要性

[官方 TypeScript SDK](https://github.com/a2aproject/a2a-js#persistent-stores) 的 DatabaseTaskStore 明确支持 SQLite，并按需安装驱动。[Python SDK](https://a2a-protocol.org/latest/sdk/python/api/a2a.server.tasks.database_task_store.html) 提供带归属的数据库查询和保存。[Java SDK](https://github.com/a2aproject/a2a-java/tree/main/extras/task-store-database-jpa) 以独立扩展存储任务 JSON，提示跨版本迁移成本。

[A2A 规范 §3.1、§3.7、§13](https://a2a-protocol.org/latest/specification/) 规定任务查询语义，历史保留取决于 Agent。单机用户需要跨进程查询时，内置可选后端可避免各自重复实现权限范围、时间排序和分页。已有业务数据库的服务继续注入自定义存储。协议兼容本身无需指定数据库。

## 3. 待评审边界

[官方 .NET 指南 §8](https://github.com/a2aproject/a2a-dotnet/blob/main/docs/security.md) 将 TTL、淘汰和缓存配置交给应用。建议第二项先保留为候选，若确有业务需求，优先评估由应用调用的按截止时间分批删除终态任务接口。应用决定保留周期、调度和配额。运行中、等待输入和等待授权的任务均受保护。本次仅交付存储。

## 4. 接入与取舍

新增默认关闭的 A2A_ENABLE_SQLITE 构建选项，开启时查找系统 SQLite3，缺失时配置失败。可选目标提供 CreateSqliteTaskStore(path) 工厂，返回 std::shared_ptr<TaskStore>，通过现有 HTTP builder 的 taskStore 参数注入。头文件隐藏数据库类型。默认构建沿用内存存储。JSON 文件方案需自行实现并发更新与索引，通用 ORM 增加依赖，首版选择本地 SQLite 文件。

## 5. 数据与行为

- 实现 TaskStore、TaskCancellationStore、TaskQueryStore。专用数据库维护格式版本，空库事务建表，未知版本或表结构冲突拒绝打开。任务 ID 主键，保存完整 Task JSON、首次确定的 tenant 和 principal、contextId、状态、UTC 秒与纳秒。无归属独立标记。建范围与排序复合索引。复用现有编解码，核验可选字段、二进制和元数据往返。
- 每实例一个连接加互斥锁。Save 与 CancelIfActive 使用短写事务，在事务内读取旧状态并更新查询列和快照。归属不可变，已有归属冲突拒绝覆盖。取消只更新非终态，终态原样返回。沿用内存后端的状态时间补齐规则。普通 Save 按现有契约覆盖快照，跨执行器的过时写入仲裁需要独立版本契约。
- Get、Delete、Cancel 按可信调用范围匹配，越界按未命中处理。开发前核对内部无上下文调用，明确可信内部路径。现有内存 Delete 按 ID 删除，SQLite 拟额外校验传入范围，此差异请评审。
- 按 S_01_list_tasks 先限定归属，再过滤上下文、状态和含边界的时间。无效时间排末，时间过滤时排除。读事务内计算总数并按时间降序、ID 升序取页，仅解码当页。共享时间解析、历史裁剪与产物投影。默认 50，每页 1 至 100。令牌绑定范围和查询条件，按最后排序键续页，实例内最多 1024 个，重启后须重新翻页。
- 使用绑定参数及自动释放的语句和事务。锁等待有界，提交失败回滚。不可写、损坏、解码失败均显式报错，区别于任务缺失。HTTP 沿用服务端内部错误映射，日志避免输出任务内容。数据库文件由部署方管理访问权限。

## 6. 实施依赖

以 !483 的 4e202cd 为评审基线，develop 43c8ed4 尚缺查询和取消扩展。开工前核对合入差异，独立分支提交。先提取共享查询规则，再接入可选目标及 HTTP 示例，核对安装导出、下游编译和中英文说明。

## 7. 迁移

启用新库从空表开始。已有内存任务随原进程退出消失。回滚可切回内存，文件保留，切换期间两端数据独立。

## 8. 验收计划

1. 在无 SQLite 的默认构建和启用 SQLite 的构建各跑 C++ 全量测试，验证现有自定义 TaskStore 可编译。
2. 使用两个独立服务进程先后打开同一文件，经 HTTP 创建、重启、GetTask 和 ListTasks，核对完整消息、产物、状态、归属和执行次数。删除和取消后再次重启验证。
3. 同组数据分别运行内存与 SQLite 后端，比较多租户、同时间戳、时区偏移、空历史、投影、翻页和非法令牌结果。验证重启前令牌失效。
4. 两连接并发读写与取消，检查已提交快照和索引一致。覆盖锁超时、只读文件、损坏数据及未知版本，验证失败回滚和后续可读性。

## 9. 限制

单机文件适用于单服务部署。大产物会放大快照写入量。数据保留与容量由部署方管理。

## 10. 评审记录

2026-12-15 用户同意出设计并要求核对官方 SDK 定位。用户确认设计通过，移除生命周期管理任务。

## 11. 交接

参考 A2A/cpp-sdk/include/server/task_store.h、http_server_builder.h、src/server/tasks/inmemory_task_store.cpp 和 S_01_list_tasks。评审确认后进入开发。
