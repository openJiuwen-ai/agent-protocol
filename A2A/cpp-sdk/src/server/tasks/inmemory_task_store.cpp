/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "inmemory_task_store.h"

#include "task_storage_utils.h"

namespace A2A::Server {
using namespace TaskStorage;

void InMemoryTaskStore::Save(const Task& task, const std::shared_ptr<ServerCallContext> context)
{
    std::lock_guard<std::mutex> lock(mutex_);
    const auto previous = tasks_.find(task.id);
    Entry entry{task, std::nullopt};
    const auto scope = GetTaskScope(context.get());
    if (previous != tasks_.end() && scope &&
        (!previous->second.scope || !SameScope(*scope, *previous->second.scope))) {
        throw std::runtime_error("Task scope mismatch");
    }
    entry.scope = previous == tasks_.end() ? scope : previous->second.scope;
    PrepareTimestamp(entry.task, previous == tasks_.end() ? nullptr : &previous->second.task);
    tasks_.insert_or_assign(task.id, std::move(entry));
}

std::shared_ptr<Task> InMemoryTaskStore::Get(const std::string& taskId,
    std::shared_ptr<ServerCallContext> context)
{
    std::lock_guard<std::mutex> lock(mutex_);
    auto it = tasks_.find(taskId);
    if (it == tasks_.end()) {
        return nullptr;
    }
    const auto scope = GetTaskScope(context.get());
    if (scope && (!it->second.scope || !SameScope(*scope, *it->second.scope))) {
        return nullptr;
    }
    return std::make_shared<Task>(it->second.task);
}

std::shared_ptr<Task> InMemoryTaskStore::CancelIfActive(const std::string& id,
    std::shared_ptr<ServerCallContext> context)
{
    std::lock_guard<std::mutex> lock(mutex_);
    auto it = tasks_.find(id);
    const auto scope = GetTaskScope(context.get());
    if (it == tasks_.end() || (scope && (!it->second.scope || !SameScope(*scope, *it->second.scope)))) {
        return nullptr;
    }
    auto& task = it->second.task;
    if (!IsFinal(task.status.state)) {
        task.status.state = TaskState::CANCELED;
        task.status.timestamp = CurrentTimestamp();
    }
    return std::make_shared<Task>(task);
}

void InMemoryTaskStore::Delete(const std::string& taskId,
    const std::shared_ptr<ServerCallContext> context)
{
    std::lock_guard<std::mutex> lock(mutex_);
    const auto it = tasks_.find(taskId);
    const auto scope = GetTaskScope(context.get());
    if (it != tasks_.end() && (!scope || (it->second.scope && SameScope(*scope, *it->second.scope)))) {
        tasks_.erase(it);
    }
}

InMemoryTaskStore::Matches InMemoryTaskStore::CollectMatches(const ListTasksRequest& request,
    const TaskListScope& scope) const
{
    const Timestamp missing{NO_TIMESTAMP, 0};
    const auto threshold = request.statusTimestampAfter ? ParseTimestamp(*request.statusTimestampAfter) : missing;
    std::vector<std::pair<SortKey, const Task*>> matches;
    for (const auto& [id, entry] : tasks_) {
        if (!entry.scope || !SameScope(*entry.scope, scope) ||
            (request.contextId && *request.contextId != entry.task.contextId) ||
            (request.status && *request.status != entry.task.status.state)) {
            continue;
        }
        Timestamp timestamp = missing;
        if (entry.task.status.timestamp) {
            try {
                timestamp = ParseTimestamp(*entry.task.status.timestamp);
            } catch (const std::invalid_argument&) {
                // Tasks with unusable timestamps sort last and do not match time filters.
            }
        }
        if (timestamp >= threshold) {
            matches.emplace_back(SortKey{timestamp, id}, &entry.task);
        }
    }
    return matches;
}

ListTasksResponse InMemoryTaskStore::ListTasks(const ListTasksRequest& request, const TaskListScope& scope)
{
    if (scope.principal.empty() || (request.tenant && *request.tenant != scope.tenant)) {
        throw std::invalid_argument("Invalid ListTasks scope");
    }
    if (request.pageSize && (*request.pageSize < 1 || *request.pageSize > 100)) {
        throw std::invalid_argument("pageSize must be between 1 and 100");
    }
    constexpr int DEFAULT_PAGE_SIZE = 50;
    constexpr size_t MAX_CURSORS = 1024;
    auto queryWithoutToken = request;
    queryWithoutToken.pageToken.reset();
    const std::string query = nlohmann::json(queryWithoutToken).dump();
    ListTasksResponse result;
    result.pageSize = request.pageSize.value_or(DEFAULT_PAGE_SIZE);

    std::lock_guard<std::mutex> lock(mutex_);
    std::optional<SortKey> last;
    if (request.pageToken && !request.pageToken->empty()) {
        const auto cursor = cursors_.find(*request.pageToken);
        if (cursor == cursors_.end() || !SameScope(cursor->second.scope, scope) || cursor->second.query != query) {
            throw std::invalid_argument("Invalid ListTasks page token");
        }
        last = cursor->second.last;
    }

    auto matches = CollectMatches(request, scope);
    result.totalSize = static_cast<int>(matches.size());
    const auto comesBefore = [](const SortKey& left, const SortKey& right) {
        return left.first == right.first ? left.second < right.second : left.first > right.first;
    };
    std::sort(matches.begin(), matches.end(), [&](const auto& left, const auto& right) {
        return comesBefore(left.first, right.first);
    });
    auto item = matches.begin();
    if (last) {
        item = std::upper_bound(matches.begin(), matches.end(), *last, [&](const auto& key, const auto& match) {
            return comesBefore(key, match.first);
        });
    }
    const auto end = item + std::min<std::ptrdiff_t>(matches.end() - item, result.pageSize);
    for (; item != end; ++item) {
        result.tasks.push_back(*item->second);
        ProjectTask(result.tasks.back(), request);
    }
    if (item != matches.end()) {
        if (cursors_.size() >= MAX_CURSORS) {
            cursors_.erase(cursors_.begin());
        }
        result.nextPageToken = GenerateUuid();
        cursors_.emplace(result.nextPageToken, Cursor{scope, query, std::prev(item)->first});
    }
    return result;
}

} // namespace A2A::Server
