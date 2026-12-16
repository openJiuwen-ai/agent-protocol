/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#pragma once
#include "server/task_store.h"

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
namespace TaskStorage {

constexpr int DEFAULT_PAGE_SIZE = 50;
constexpr size_t MAX_CURSORS = 1024;
constexpr size_t MAX_TIMESTAMP_LENGTH = 35;
constexpr int MONTHS_PER_YEAR = 12;
constexpr int MAX_HOUR = 23;
constexpr int MAX_MINUTE_OR_SECOND = 59;
constexpr int NANOSECOND_DIGITS = 9;
constexpr int MILLISECOND_DIGITS = 3;
constexpr std::int64_t NO_TIMESTAMP = std::numeric_limits<std::int64_t>::min();
using Timestamp = std::pair<std::int64_t, int>;
using SortKey = std::pair<Timestamp, std::string>;

inline bool SameScope(const TaskListScope& left, const TaskListScope& right)
{
    return left.tenant == right.tenant && left.principal == right.principal;
}

inline Timestamp ParseTimestamp(const std::string& timestamp)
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

inline std::string CurrentTimestamp()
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
    stream << std::put_time(&utc, "%Y-%m-%dT%H:%M:%S") << '.' << std::setfill('0')
        << std::setw(MILLISECOND_DIGITS) << millis << 'Z';
    return stream.str();
}

inline void ProjectTask(Task& task, const ListTasksRequest& request)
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

inline void PrepareTimestamp(Task& task, const Task* previous)
{
    auto& status = task.status;
    if (!status.timestamp || (previous && status.state != previous->status.state &&
        status.timestamp == previous->status.timestamp)) {
        status.timestamp = previous && status.state == previous->status.state && previous->status.timestamp
            ? *previous->status.timestamp : CurrentTimestamp();
    }
}
} // namespace TaskStorage
} // namespace A2A::Server
