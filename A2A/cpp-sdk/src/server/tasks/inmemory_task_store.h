/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#ifndef A2A_INMEMORY_TASK_STORE
#define A2A_INMEMORY_TASK_STORE

#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>

#include "server/server_call_context.h"
#include "server/task_store.h"

namespace A2A::Server {

class InMemoryTaskStore : public TaskStore, public TaskQueryStore, public TaskCancellationStore {
public:
    void Save(const A2A::Task& task, const std::shared_ptr<ServerCallContext> context) override;

    ~InMemoryTaskStore() override = default;

    std::shared_ptr<Task> Get(const std::string& taskId, std::shared_ptr<ServerCallContext> context) override;

    std::shared_ptr<Task> CancelIfActive(const std::string& id, std::shared_ptr<ServerCallContext> context) override;

    void Delete(const std::string& taskId, const std::shared_ptr<ServerCallContext> context) override;

    ListTasksResponse ListTasks(const ListTasksRequest& request, const TaskListScope& scope) override;

private:
    struct Entry {
        Task task;
        std::optional<TaskListScope> scope;
    };

    struct Cursor {
        TaskListScope scope;
        std::string query;
        std::pair<std::pair<std::int64_t, int>, std::string> last;
    };

    using Matches = std::vector<std::pair<std::pair<std::pair<std::int64_t, int>, std::string>, const Task*>>;
    // Callers hold mutex_ while using the returned task pointers.
    Matches CollectMatches(const ListTasksRequest& request, const TaskListScope& scope) const;
    std::mutex mutex_;
    std::unordered_map<std::string, Entry> tasks_;
    std::unordered_map<std::string, Cursor> cursors_;
};

} // namespace A2A::Server

#endif
