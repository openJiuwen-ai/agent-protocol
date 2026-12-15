---
id: S_01_list_tasks
title: A2A ListTasks 契约
type: S
author: YiyangShao
modules: [A2A/cpp-sdk]
files: [A2A/cpp-sdk/include/types.h, A2A/cpp-sdk/include/server/task_store.h]
author_email: shaoyiyang@huawei.com
---

# A2A ListTasks 契约

HTTP JSON-RPC 客户端通过 ListTasks 异步获取任务。服务端以认证后的租户和调用者标识限定结果，或使用显式配置的公开单租户范围。请求 tenant 必须匹配服务端范围。任务归属在初次保存时确定。未记录归属的任务不进入列表。

内存存储先应用可见性、上下文、状态与包含等值的 UTC 状态时间筛选，再计算 totalSize 和分页。排序按状态时间降序，任务 ID 升序。无可用时间的任务排在末尾，在指定时间筛选时排除。默认页大小为 50，允许 1 至 100。令牌绑定范围与筛选参数，末页令牌为空。内存令牌跨重启失效，并受容量限制。返回副本按 historyLength 保留最近的历史，默认省略 artifacts，显式请求时返回数组。

不带查询能力的自定义 TaskStore 仍可用于原操作。查询扩展通过 TaskQueryStore 提供。
