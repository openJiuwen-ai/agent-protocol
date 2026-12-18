/* Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved. */
#include "server/sqlite_task_store.h"

#include <mutex>
#include <sqlite3.h>
#include <unordered_map>
#include "task_storage_utils.h"

namespace A2A::Server {
namespace {
using namespace TaskStorage;
using Context = std::shared_ptr<ServerCallContext>;
using Database = std::unique_ptr<sqlite3, decltype(&sqlite3_close_v2)>;

void Check(int code)
{
    if (code != SQLITE_OK) {
        throw std::runtime_error(std::string("SQLite task store: ") + sqlite3_errstr(code));
    }
}

class Statement {
public:
    ~Statement() = default;

    Statement(sqlite3* db, const std::string& sql)
    {
        sqlite3_stmt* raw = nullptr;
        Check(sqlite3_prepare_v2(db, sql.c_str(), -1, &raw, nullptr));
        stmt_.reset(raw);
    }

    void Bind(int index, const std::string& value)
    {
        Check(sqlite3_bind_text64(stmt_.get(), index, value.data(), value.size(), SQLITE_TRANSIENT, SQLITE_UTF8));
    }

    void Bind(int index, std::int64_t value)
    {
        Check(sqlite3_bind_int64(stmt_.get(), index, value));
    }

    bool Next()
    {
        const int code = sqlite3_step(stmt_.get());
        if (code == SQLITE_DONE) {
            return false;
        }
        if (code != SQLITE_ROW) {
            Check(code);
        }
        return true;
    }

    std::string Text(int index) const
    {
        const auto* value = sqlite3_column_text(stmt_.get(), index);
        if (!value) {
            throw std::runtime_error("Missing task column");
        }
        return {reinterpret_cast<const char*>(value), static_cast<size_t>(sqlite3_column_bytes(stmt_.get(), index))};
    }

    std::int64_t Number(int index) const
    {
        return sqlite3_column_int64(stmt_.get(), index);
    }

private:
    std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)> stmt_{nullptr, sqlite3_finalize};
};

class Transaction {
public:
    explicit Transaction(sqlite3* db, bool write = true) : db_(db)
    {
        Check(sqlite3_exec(db_, write ? "BEGIN IMMEDIATE" : "BEGIN", nullptr, nullptr, nullptr));
    }

    void Commit()
    {
        Check(sqlite3_exec(db_, "COMMIT", nullptr, nullptr, nullptr));
        db_ = nullptr;
    }

    ~Transaction()
    {
        if (db_) {
            sqlite3_exec(db_, "ROLLBACK", nullptr, nullptr, nullptr);
        }
    }

private:
    sqlite3* db_;
};

Database Open(const std::string& path)
{
    if (path.empty() || path.find('\0') != std::string::npos) {
        throw std::invalid_argument("Invalid task database path");
    }
    sqlite3* db = nullptr;
    const int code = sqlite3_open_v2(path.c_str(), &db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, nullptr);
    Database handle(db, sqlite3_close_v2);
    Check(code);
    constexpr int busyTimeoutMs = 1000;
    Check(sqlite3_busy_timeout(db, busyTimeoutMs));
    Transaction transaction(db);
    Statement version(db, "PRAGMA user_version");
    version.Next();
    if (version.Number(0) == 0) {
        if (Statement(db, "SELECT 1 FROM sqlite_master LIMIT 1").Next()) {
            throw std::runtime_error("Expected an empty task database");
        }
        Check(sqlite3_exec(db,
            "CREATE TABLE tasks(id TEXT PRIMARY KEY NOT NULL,tenant TEXT,principal TEXT,context TEXT NOT NULL,"
            "state INTEGER NOT NULL,seconds INTEGER NOT NULL,nanos INTEGER NOT NULL,snapshot TEXT NOT NULL);"
            "CREATE INDEX task_scope ON tasks(tenant,principal,seconds DESC,nanos DESC,id);"
            "PRAGMA user_version=1;", nullptr, nullptr, nullptr));
    } else if (version.Number(0) != 1) {
        throw std::runtime_error("Unsupported task database version");
    }
    Statement schema(db, "SELECT id,tenant,principal,context,state,seconds,nanos,snapshot FROM tasks LIMIT 0");
    transaction.Commit();
    return handle;
}

Timestamp StatusTime(const Task& task)
{
    if (task.status.timestamp) {
        try {
            return ParseTimestamp(*task.status.timestamp);
        } catch (const std::invalid_argument&) {
            // Unusable timestamps sort last, matching the in-memory backend.
        }
    }
    return {NO_TIMESTAMP, 0};
}

Task Decode(const Statement& row)
{
    try {
        auto task = nlohmann::json::parse(row.Text(0)).get<Task>();
        if (task.id == row.Text(1)) {
            return task;
        }
    } catch (const nlohmann::json::exception&) {
        // Keep task contents out of storage diagnostics.
    }
    throw std::runtime_error("Invalid stored task snapshot");
}

struct Cursor {
    TaskListScope scope;
    std::string query;
    SortKey last;
};

class SqliteTaskStore final : public TaskStore, public TaskQueryStore, public TaskCancellationStore {
public:
    ~SqliteTaskStore() override = default;

    explicit SqliteTaskStore(const std::string& path) : db_(Open(path)) {}

    void Save(const Task& input, Context context) override
    {
        std::lock_guard<std::mutex> lock(mutex_);
        Transaction transaction(db_.get());
        auto previous = Read(input.id, context);
        Task task = input;
        PrepareTimestamp(task, previous.get());
        Write(task, previous != nullptr, GetTaskScope(context.get()));
        transaction.Commit();
    }

    std::shared_ptr<Task> Get(const std::string& id, Context context) override
    {
        std::lock_guard<std::mutex> lock(mutex_);
        return Read(id, context);
    }

    void Delete(const std::string& id, Context context) override
    {
        std::lock_guard<std::mutex> lock(mutex_);
        Statement remove(db_.get(), "DELETE FROM tasks WHERE id=?1 AND (?2 IS NULL OR (tenant=?2 AND principal=?3))");
        BindIdentity(remove, id, context);
        remove.Next();
    }

    std::shared_ptr<Task> CancelIfActive(const std::string& id, Context context) override
    {
        std::lock_guard<std::mutex> lock(mutex_);
        Transaction transaction(db_.get());
        auto task = Read(id, context);
        if (task && !IsFinal(task->status.state)) {
            task->status.state = TaskState::CANCELED;
            task->status.timestamp = CurrentTimestamp();
            Write(*task, true, std::nullopt);
        }
        transaction.Commit();
        return task;
    }

    ListTasksResponse ListTasks(const ListTasksRequest& request, const TaskListScope& scope) override;

private:
    static void BindIdentity(Statement& statement, const std::string& id, const Context& context)
    {
        constexpr int idIndex = 1;
        constexpr int tenantIndex = 2;
        constexpr int principalIndex = 3;
        statement.Bind(idIndex, id);
        if (auto scope = GetTaskScope(context.get())) {
            statement.Bind(tenantIndex, scope->tenant);
            statement.Bind(principalIndex, scope->principal);
        }
    }

    std::shared_ptr<Task> Read(const std::string& id, const Context& context)
    {
        Statement row(db_.get(), "SELECT snapshot,id FROM tasks WHERE id=?1 AND "
            "(?2 IS NULL OR (tenant=?2 AND principal=?3))");
        BindIdentity(row, id, context);
        return row.Next() ? std::make_shared<Task>(Decode(row)) : nullptr;
    }

    void Write(const Task& task, bool update, const std::optional<TaskListScope>& scope)
    {
        constexpr int idIndex = 1;
        constexpr int contextIndex = 2;
        constexpr int stateIndex = 3;
        constexpr int secondsIndex = 4;
        constexpr int nanosIndex = 5;
        constexpr int snapshotIndex = 6;
        constexpr int tenantIndex = 7;
        constexpr int principalIndex = 8;
        // A conflicting ID outside the caller's scope fails insertion instead of changing ownership.
        Statement save(db_.get(), update ?
            "UPDATE tasks SET context=?2,state=?3,seconds=?4,nanos=?5,snapshot=?6 WHERE id=?1" :
            "INSERT INTO tasks(id,context,state,seconds,nanos,snapshot,tenant,principal) VALUES(?,?,?,?,?,?,?,?)");
        const auto time = StatusTime(task);
        save.Bind(idIndex, task.id);
        save.Bind(contextIndex, task.contextId);
        save.Bind(stateIndex, static_cast<int>(task.status.state));
        save.Bind(secondsIndex, time.first);
        save.Bind(nanosIndex, time.second);
        save.Bind(snapshotIndex, nlohmann::json(task).dump());
        if (!update && scope) {
            save.Bind(tenantIndex, scope->tenant);
            save.Bind(principalIndex, scope->principal);
        }
        save.Next();
    }

    void BindCursor(Statement& rows, const ListTasksRequest& request, const TaskListScope& scope,
        const std::string& query, int pageSize) const
    {
        constexpr int cursorSeconds = 7;
        constexpr int cursorNanos = 8;
        constexpr int cursorId = 9;
        constexpr int rowLimit = 10;
        if (request.pageToken && !request.pageToken->empty()) {
            auto cursor = cursors_.find(*request.pageToken);
            if (cursor == cursors_.end() || !SameScope(cursor->second.scope, scope) || cursor->second.query != query) {
                throw std::invalid_argument("Invalid ListTasks page token");
            }
            const auto& last = cursor->second.last;
            rows.Bind(cursorSeconds, last.first.first);
            rows.Bind(cursorNanos, last.first.second);
            rows.Bind(cursorId, last.second);
        }
        rows.Bind(rowLimit, pageSize + 1);
    }

    Database db_;
    std::mutex mutex_;
    std::unordered_map<std::string, Cursor> cursors_;
};

void BindFilters(Statement& statement, const ListTasksRequest& request, const TaskListScope& scope,
    const Timestamp& threshold)
{
    constexpr int tenantIndex = 1;
    constexpr int principalIndex = 2;
    constexpr int contextIndex = 3;
    constexpr int stateIndex = 4;
    constexpr int secondsIndex = 5;
    constexpr int nanosIndex = 6;
    statement.Bind(tenantIndex, scope.tenant);
    statement.Bind(principalIndex, scope.principal);
    if (request.contextId) {
        statement.Bind(contextIndex, *request.contextId);
    }
    if (request.status) {
        statement.Bind(stateIndex, static_cast<int>(*request.status));
    }
    statement.Bind(secondsIndex, threshold.first);
    statement.Bind(nanosIndex, threshold.second);
}

ListTasksResponse SqliteTaskStore::ListTasks(const ListTasksRequest& request, const TaskListScope& scope)
{
    ListTasksResponse page;
    page.pageSize = request.pageSize.value_or(DEFAULT_PAGE_SIZE);
    if (scope.principal.empty() || (request.tenant && *request.tenant != scope.tenant) ||
        page.pageSize < 1 || page.pageSize > ListTasksRequest::MAX_PAGE_SIZE ||
        request.historyLength.value_or(0) < 0) {
        throw std::invalid_argument("Invalid task query");
    }
    auto filters = request;
    filters.pageToken.reset();
    const auto query = nlohmann::json(filters).dump();
    const auto threshold = request.statusTimestampAfter ? ParseTimestamp(*request.statusTimestampAfter) :
        Timestamp{NO_TIMESTAMP, 0};
    const std::string where = " FROM tasks WHERE tenant=?1 AND principal=?2 AND "
        "(?3 IS NULL OR context=?3) AND (?4 IS NULL OR state=?4) AND (seconds,nanos)>=(?5,?6)";

    std::lock_guard<std::mutex> lock(mutex_);
    Transaction transaction(db_.get(), false);
    Statement count(db_.get(), "SELECT COUNT(*)" + where);
    BindFilters(count, request, scope, threshold);
    count.Next();
    page.totalSize = static_cast<int>(count.Number(0));
    Statement rows(db_.get(), "SELECT snapshot,id,seconds,nanos" + where +
        " AND (?7 IS NULL OR (seconds,nanos)<(?7,?8) OR (seconds=?7 AND nanos=?8 AND id>?9))"
        " ORDER BY seconds DESC,nanos DESC,id LIMIT ?10");
    BindFilters(rows, request, scope, threshold);
    BindCursor(rows, request, scope, query, page.pageSize);
    constexpr int secondsColumn = 2;
    constexpr int nanosColumn = 3;
    SortKey last;
    while (rows.Next()) {
        if (static_cast<int>(page.tasks.size()) == page.pageSize) {
            if (cursors_.size() >= MAX_CURSORS) {
                cursors_.erase(cursors_.begin());
            }
            page.nextPageToken = GenerateUuid();
            cursors_.emplace(page.nextPageToken, Cursor{scope, query, last});
            break;
        }
        page.tasks.push_back(Decode(rows));
        last = {{rows.Number(secondsColumn), static_cast<int>(rows.Number(nanosColumn))}, rows.Text(1)};
        ProjectTask(page.tasks.back(), request);
    }
    transaction.Commit();
    return page;
}
} // namespace

std::shared_ptr<TaskStore> CreateSqliteTaskStore(const std::string& path)
{
    return std::make_shared<SqliteTaskStore>(path);
}
} // namespace A2A::Server
