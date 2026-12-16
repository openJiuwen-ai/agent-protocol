/* Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved. */
#include <filesystem>
#include <future>
#include <gtest/gtest.h>
#include <sqlite3.h>
#include "server/sqlite_task_store.h"
#include "inmemory_task_store.h"
#include "uuid.h"

namespace A2A::Server {
namespace {
class SqliteStoreTest : public testing::Test {
protected:
    ~SqliteStoreTest() override = default;

    std::string path = (std::filesystem::temp_directory_path() / GenerateUuid()).string();
    TaskListScope owner{"tenant", "alice"};
    std::shared_ptr<ServerCallContext> context = MakeTaskCallContext(owner);
    std::shared_ptr<TaskStore> store = CreateSqliteTaskStore(path);

    void TearDown() override
    {
        store.reset();
        std::filesystem::remove(path);
    }

    Task MakeTask(std::string id)
    {
        Task task{};
        task.id = id;
        task.contextId = "context";
        task.status.state = TaskState::WORKING;
        task.status.timestamp = "2026-12-15T06:00:00.000000001Z";
        return task;
    }
};

TEST_F(SqliteStoreTest, ScopeAndDeletionSurviveReopen)
{
    auto task = MakeTask("one");
    InMemoryTaskStore memory;
    memory.Save(task, context);
    store->Save(task, context);
    store = CreateSqliteTaskStore(path);
    for (auto scope : {TaskListScope{"tenant", "bob"}, TaskListScope{"other", "alice"}}) {
        auto other = MakeTaskCallContext(scope);
        EXPECT_FALSE(store->Get(task.id, other));
        EXPECT_THROW(store->Save(task, other), std::runtime_error);
        store->Delete(task.id, other);
        EXPECT_THROW(memory.Save(task, other), std::runtime_error);
        memory.Delete(task.id, other);
        ASSERT_TRUE(memory.Get(task.id, context));
        EXPECT_FALSE(dynamic_cast<TaskCancellationStore&>(*store).CancelIfActive(task.id, other));
    }
    ASSERT_TRUE(store->Get(task.id, context));
    store->Delete(task.id, context);
    EXPECT_FALSE(CreateSqliteTaskStore(path)->Get(task.id, context));
}

TEST_F(SqliteStoreTest, PagesMatchMemoryAndTokensExpire)
{
    InMemoryTaskStore memory;
    for (auto id : {"b", "a", "old", "unknown"}) {
        auto task = MakeTask(id);
        if (task.id == "old") {
            task.status.timestamp = "2026-12-15T07:00:00+01:00";
        } else if (task.id == "unknown") {
            task.status.timestamp = "unknown";
        }
        memory.Save(task, context);
        store->Save(task, context);
    }
    ListTasksRequest request;
    request.pageSize = 1;
    request.statusTimestampAfter = "2026-12-15T06:00:00.000000001Z";
    auto& query = dynamic_cast<TaskQueryStore&>(*store);
    auto page = query.ListTasks(request, owner);
    auto expected = memory.ListTasks(request, owner);
    constexpr int expectedMatches = 2;
    ASSERT_EQ(page.totalSize, expectedMatches);
    ASSERT_EQ(page.tasks.size(), 1u);
    EXPECT_EQ(page.tasks.front().id, expected.tasks.at(0).id);
    request.pageToken = page.nextPageToken;
    EXPECT_EQ(query.ListTasks(request, owner).tasks.at(0).id, "b");
    EXPECT_THROW(query.ListTasks(request, (TaskListScope{"tenant", "bob"})), std::invalid_argument);
    auto reopened = CreateSqliteTaskStore(path);
    EXPECT_THROW(dynamic_cast<TaskQueryStore&>(*reopened).ListTasks(request, owner), std::invalid_argument);
}

TEST_F(SqliteStoreTest, ConcurrentCancellationReturnsSameCommittedState)
{
    store->Save(MakeTask("one"), context);
    auto second = CreateSqliteTaskStore(path);
    auto cancel = [this](TaskStore& backend) {
        return dynamic_cast<TaskCancellationStore&>(backend).CancelIfActive("one", context);
    };
    auto pending = std::async(std::launch::async, cancel, std::ref(*second));
    auto result = cancel(*store);
    EXPECT_EQ(result->status.state, TaskState::CANCELED);
    EXPECT_EQ(result->status.timestamp, pending.get()->status.timestamp);
}

TEST_F(SqliteStoreTest, BusyAndMalformedWritesPreservePreviousSnapshot)
{
    auto task = MakeTask("one");
    store->Save(task, context);
    sqlite3* raw = nullptr;
    ASSERT_EQ(sqlite3_open(path.c_str(), &raw), SQLITE_OK);
    std::unique_ptr<sqlite3, decltype(&sqlite3_close)> db(raw, sqlite3_close);
    ASSERT_EQ(sqlite3_exec(raw, "BEGIN IMMEDIATE", nullptr, nullptr, nullptr), SQLITE_OK);
    task.contextId = "changed";
    EXPECT_THROW(store->Save(task, context), std::runtime_error);
    ASSERT_EQ(sqlite3_exec(raw, "ROLLBACK", nullptr, nullptr, nullptr), SQLITE_OK);
    task.metadata = "{";
    EXPECT_ANY_THROW(store->Save(task, context));
    EXPECT_EQ(store->Get(task.id, context)->contextId, "context");
    ASSERT_EQ(sqlite3_exec(raw, "UPDATE tasks SET snapshot='bad'", nullptr, nullptr, nullptr), SQLITE_OK);
    EXPECT_THROW(store->Get(task.id, context), std::runtime_error);
    ASSERT_EQ(sqlite3_exec(raw, "PRAGMA user_version=2", nullptr, nullptr, nullptr), SQLITE_OK);
    EXPECT_THROW(CreateSqliteTaskStore(path), std::runtime_error);
}
} // namespace
} // namespace A2A::Server
