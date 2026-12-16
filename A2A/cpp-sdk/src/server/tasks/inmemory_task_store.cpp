/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "inmemory_task_store.h"

#include <algorithm>
#include <chrono>
#include <ctime>
#include <iomanip>
#include <limits>
#include <regex>
#include <sstream>

#include "jsonrpc.h"
#include "uuid.h"

#include "utils_helpers.h"

namespace A2A::Server {
namespace {

constexpr int DEFAULT_PAGE_SIZE = 50;
constexpr size_t MAX_CURSORS = 1024;
constexpr int MAX_TIMESTAMP_LENGTH = 35;
constexpr int MONTHS_PER_YEAR = 12;
constexpr int MAX_HOUR = 23;
constexpr int MAX_MINUTE_OR_SECOND = 59;
constexpr int NANOSECOND_DIGITS = 9;
constexpr int MILLISECOND_DIGITS = 3;
constexpr std::int64_t NO_TIMESTAMP = std::numeric_limits<std::int64_t>::min();
using Timestamp = std::pair<std::int64_t, int>;
using SortKey = std::pair<Timestamp, std::string>;

bool SameScope(const TaskListScope& left, const TaskListScope& right)
{
    return left.tenant == right.tenant && left.principal == right.principal;
}

Timestamp ParseTimestamp(const std::string& timestamp)
{
    // Keep fractional seconds separately so offset conversion preserves nanosecond precision.
    static const std::regex pattern(
        R"(^(\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?([Zz]|[+-]\d{2}:\d{2})$)");
    std::smatch fields;
    if (timestamp.size() > MAX_TIMESTAMP_LENGTH || !std::regex_match(timestamp, fields, pattern)) {
        throw std::invalid_argument("Invalid status timestamp");
    }
    const int year = std::stoi(fields[1]);
    const int month = std::stoi(fields[2]);
    const int day = std::stoi(fields[3]);
    const int hour = std::stoi(fields[4]);
    const int minute = std::stoi(fields[5]);
    const int second = std::stoi(fields[6]);
    const std::string zone = fields[8];
    const bool offset = zone.size() > 1;
    const int offsetHour = offset ? std::stoi(zone.substr(1, 2)) : 0;
    const int offsetMinute = offset ? std::stoi(zone.substr(4)) : 0;
    const bool leap = year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
    const int monthLengths[] = {31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
    if (year < 1 || month < 1 || month > MONTHS_PER_YEAR || day < 1 || day > monthLengths[month - 1] ||
        hour > MAX_HOUR || minute > MAX_MINUTE_OR_SECOND || second > MAX_MINUTE_OR_SECOND ||
        offsetHour > MAX_HOUR || offsetMinute > MAX_MINUTE_OR_SECOND) {
        throw std::invalid_argument("Invalid status timestamp");
    }
    // Use a civil calendar calculation to avoid local time zones.
    const int previousYear = year - 1;
    int days = previousYear * 365 + previousYear / 4 - previousYear / 100 + previousYear / 400 + day - 1;
    for (int i = 0; i < month - 1; ++i) {
        days += monthLengths[i];
    }
    const int offsetSeconds = (offsetHour * 60 + offsetMinute) * 60 * (zone.front() == '-' ? -1 : 1);
    std::string fraction = fields[7];
    fraction.resize(NANOSECOND_DIGITS, '0');
    return {(static_cast<std::int64_t>(days) * 24 + hour) * 3600 + minute * 60 + second -
        offsetSeconds, std::stoi(fraction)};
}

std::string CurrentTimestamp()
{
    const auto now = std::chrono::system_clock::now();
    const auto seconds = std::chrono::floor<std::chrono::seconds>(now);
    const auto value = std::chrono::system_clock::to_time_t(seconds);
    const auto millis = std::chrono::duration_cast<std::chrono::milliseconds>(now - seconds).count();
    std::tm utc{};
#ifdef _WIN32
    gmtime_s(&utc, &value);
#else
    gmtime_r(&value, &utc);
#endif
    std::ostringstream stream;
    stream << std::put_time(&utc, "%Y-%m-%dT%H:%M:%S") << '.' << std::setfill('0') << std::setw(MILLISECOND_DIGITS)
        << millis << 'Z';
    return stream.str();
}

void ProjectTask(Task& task, const ListTasksRequest& request)
{
    if (!request.includeArtifacts.value_or(false)) {
        task.artifacts.reset();
    } else if (!task.artifacts) {
        task.artifacts.emplace();
    }
    if (request.historyLength && task.history) {
        const auto length = static_cast<size_t>(*request.historyLength);
        if (task.history->size() > length) {
            task.history->erase(task.history->begin(), task.history->end() - length);
        }
    }
}

} // namespace

void InMemoryTaskStore::Save(const Task& task, const std::shared_ptr<ServerCallContext> context)
{
    std::lock_guard<std::mutex> lock(mutex_);
    const auto previous = tasks_.find(task.id);
    Entry entry{task, std::nullopt};
    if (previous != tasks_.end()) {
        entry.scope = previous->second.scope;
        const auto& priorStatus = previous->second.task.status;
        if (!entry.task.status.timestamp ||
            (entry.task.status.state != priorStatus.state && entry.task.status.timestamp == priorStatus.timestamp)) {
            entry.task.status.timestamp = entry.task.status.state == priorStatus.state && priorStatus.timestamp
                ? *priorStatus.timestamp : CurrentTimestamp();
        }
    } else {
        entry.scope = GetTaskScope(context.get());
        if (!entry.task.status.timestamp) {
            entry.task.status.timestamp = CurrentTimestamp();
        }
    }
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
    [[maybe_unused]] const std::shared_ptr<ServerCallContext> context)
{
    std::lock_guard<std::mutex> lock(mutex_);
    tasks_.erase(taskId);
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
    if (request.pageSize && (*request.pageSize < 1 || *request.pageSize > A2A::ListTasksRequest::MAX_PAGE_SIZE)) {
        throw std::invalid_argument("pageSize must be between 1 and 100");
    }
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
