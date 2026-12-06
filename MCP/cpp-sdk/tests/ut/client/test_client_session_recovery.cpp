/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */
#include <gtest/gtest.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <filesystem>
#include <fstream>
#include <functional>
#include <future>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <set>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include <nlohmann/json.hpp>

#include "client/mcp_client_implement.h"
#include "mcp_client.h"
#include "mcp_error.h"
#include "mcp_session.h"
#include "mcp_type.h"
#include "shared/common_type.h"
#include "shared/jsonrpc.h"
#include "transport/transport.h"

using namespace Mcp;
using json = nlohmann::json;
using namespace std::chrono_literals;

namespace {

constexpr auto WAIT = 5s;
constexpr char STORE_KEY[] = "http://127.0.0.1:8000/mcp";
constexpr char STORE_FILE[] = "http%3A%2F%2F127.0.0.1%3A8000%2Fmcp.json";
constexpr int CONCURRENT_SAVERS = 8;
constexpr int64_t SAMPLE_SAVED_AT_MS = 1234;
constexpr size_t TOOLS_PAGE_SIZE = 2;
constexpr int64_t UNSUPPORTED_SESSION_SAVED_AT_MS = 30;
constexpr int64_t STALE_SESSION_SAVED_AT_MS = 20;
constexpr int64_t LIVE_SESSION_SAVED_AT_MS = 10;
constexpr int PINGS_FOR_STALE_AND_LIVE_CANDIDATES = 2;
constexpr uint32_t RECONNECT_ATTEMPTS_WHEN_SERVER_RETURNS = 5;
constexpr int FAILURES_ON_FIRST_RECONNECT_ATTEMPT = 2;
constexpr size_t CALLBACKS_AFTER_RECONNECT = 2;
constexpr int CONNECTS_AFTER_ONE_FAILED_RECONNECT = 3;
constexpr uint32_t RECONNECT_ATTEMPTS_BEFORE_GIVING_UP = 3;
constexpr int FAILURES_EXCEEDING_RECONNECT_BUDGET = 100;
constexpr uint32_t MANY_RECONNECT_ATTEMPTS = 1000;
constexpr int FAILURES_WHILE_WAITING_TO_CLOSE = 100000;
constexpr int ONE_FAILED_LIST_READ = 1;
constexpr int TOOLS_LIST_CALLS_WHEN_SECOND_PAGE_FAILS = 2;
constexpr char OK_OUTPUT_SCHEMA[] =
    R"({"type":"object","properties":{"ok":{"type":"boolean"}},"required":["ok"]})";
constexpr char STATUS_OUTPUT_SCHEMA[] =
    R"({"type":"object","properties":{"status":{"type":"string"}},"required":["status"]})";

std::string TempDir()
{
    const auto stamp = std::chrono::steady_clock::now().time_since_epoch().count();
    return ::testing::TempDir() + "mcp_session_recovery_" + std::to_string(stamp);
}

// Thrown by a handler to make the server answer with a JSON-RPC error.
struct HandlerError {
    int code;
    std::string message;
};

json ToolJson(const std::string& name, const std::string& description)
{
    return {{"name", name}, {"description", description}, {"inputSchema", json{{"type", "object"}}}};
}

json ToolJson(const std::string& name, const std::string& description, const json& outputSchema)
{
    json tool = ToolJson(name, description);
    tool["outputSchema"] = outputSchema;
    return tool;
}

json ResourceJson(const std::string& uri)
{
    return {{"uri", uri}, {"name", uri}, {"mimeType", "text/plain"}};
}

json TemplateJson(const std::string& uriTemplate)
{
    return {{"uriTemplate", uriTemplate}, {"name", uriTemplate}};
}

json PromptJson(const std::string& name, const std::string& description)
{
    return {{"name", name}, {"description", description}};
}

class FakeServerTransport;

// The server side of the tests: decides which sessions are alive and what the lists hold.
// The lists are only changed by the test thread while no client request is in flight.
class FakeServer {
public:
    ~FakeServer() = default;

    std::string protocolVersion{LATEST_PROTOCOL_VERSION};
    std::string serverName{"fake-server"};
    std::string serverVersion{"1.0.0"};
    json tools{json::array()};
    size_t toolsPageSize{0}; // 0: everything on one page
    json resources{json::array()};
    json resourceTemplates{json::array()};
    json prompts{json::array()};

    // While positive, ping and initialize fail; counts down with each attempt.
    std::atomic<int> failuresLeft{0};

    // structuredContent returned by tools/call. Tests replace it per call.
    json toolStructuredContent{{"ok", true}};

    // When set, nothing is answered at all.
    std::atomic<bool> silent{false};

    // Arms `method` to fail its next `times` calls with a JSON-RPC error, then succeed.
    // Independent of failuresLeft, so a list can fail while ping and initialize still work.
    // Zero or a method that was never armed leaves that method alone.
    void FailNextCalls(const std::string& method, int times)
    {
        FailAfterCalls(method, 0, times);
    }

    // Like FailNextCalls, but the first `skip` calls of `method` still succeed.
    void FailAfterCalls(const std::string& method, int skip, int times)
    {
        std::lock_guard<std::mutex> lock(mutex_);
        methodSkips_[method] = skip;
        methodFailures_[method] = times;
    }

    // Installs the handlers on `transport`; the transport learns a new session id the way
    // the HTTP transport reads it from the response header.
    void Attach(FakeServerTransport& transport);

    // Everything the server knew about sessions is gone, as after a restart.
    void Restart()
    {
        std::lock_guard<std::mutex> lock(mutex_);
        liveSessions_.clear();
    }

    std::function<json(const json&)> HandlerFor(const std::string& method)
    {
        std::lock_guard<std::mutex> lock(mutex_);
        auto it = handlers_.find(method);
        return it == handlers_.end() ? nullptr : it->second;
    }

    bool IsLive(const std::string& sessionId)
    {
        std::lock_guard<std::mutex> lock(mutex_);
        return liveSessions_.count(sessionId) != 0;
    }

private:
    bool Fail()
    {
        int left = failuresLeft.load();
        while (left > 0) {
            if (failuresLeft.compare_exchange_weak(left, left - 1)) {
                return true;
            }
        }
        return false;
    }

    // Consumes one armed failure of `method`. False when that method is not armed,
    // or when it still has successful calls to skip first.
    bool TakeMethodFailure(const std::string& method)
    {
        std::lock_guard<std::mutex> lock(mutex_);
        auto skipIt = methodSkips_.find(method);
        if (skipIt != methodSkips_.end() && skipIt->second > 0) {
            skipIt->second -= 1;
            return false;
        }
        auto it = methodFailures_.find(method);
        if (it == methodFailures_.end() || it->second <= 0) {
            return false;
        }
        it->second -= 1;
        return true;
    }

    std::string NewSessionId()
    {
        std::lock_guard<std::mutex> lock(mutex_);
        currentSessionId_ = "s-" + std::to_string(++sessionCounter_);
        liveSessions_.insert(currentSessionId_);
        return currentSessionId_;
    }

    // One handler per request method. Attach assigns them while holding mutex_.
    std::function<json(const json&)> MakeInitializeHandler(FakeServerTransport& transport);
    std::function<json(const json&)> MakePingHandler(FakeServerTransport& transport);
    std::function<json(const json&)> MakeToolsListHandler();
    std::function<json(const json&)> MakeResourcesListHandler();
    std::function<json(const json&)> MakeResourceTemplatesListHandler();
    std::function<json(const json&)> MakePromptsListHandler();
    std::function<json(const json&)> MakeToolsCallHandler();

    std::map<std::string, std::function<json(const json&)>> handlers_;
    std::mutex mutex_; // guards handlers_, liveSessions_, methodFailures_ and methodSkips_
    std::map<std::string, int> methodFailures_;
    std::map<std::string, int> methodSkips_;
    std::set<std::string> liveSessions_;
    int sessionCounter_{0};
    std::string currentSessionId_;
};

// Stands in for the wire: answers requests synchronously from the server's handlers and
// records what the client sent.
class FakeServerTransport final : public ClientTransport {
public:
    explicit FakeServerTransport(FakeServer& server) : server_(server)
    {
        server_.Attach(*this);
    }

    ~FakeServerTransport() = default;

    void SetCallback(std::shared_ptr<TransportCallback> callback) override
    {
        callback_ = std::move(callback);
    }

    void Connect() override
    {
        connects++;
    }

    void Terminate() override
    {
    }

    void SendMessage(const JSONRPCMessage& message, std::optional<std::string> method = std::nullopt) override
    {
        const std::string body = SerializeJSONRPCMessage(message, method);
        const json request = json::parse(body);
        const std::string requestMethod = request.value("method", "");
        {
            std::lock_guard<std::mutex> lock(mutex_);
            sentMethods_.push_back(requestMethod);
        }
        if (!request.contains("id") || server_.silent) {
            return; // notifications are not answered
        }

        auto handler = server_.HandlerFor(requestMethod);
        if (!handler) {
            return;
        }

        json reply{{"jsonrpc", JSONRPC_VERSION}, {"id", request.at("id")}};
        try {
            reply["result"] = handler(request);
        } catch (const HandlerError& e) {
            reply["error"] = {{"code", e.code}, {"message", e.message}};
        }
        RequestContext ctx;
        callback_->OnMessageReceived(DeserializeJSONRPCMessage(reply.dump(), requestMethod), ctx);
    }

    std::string GetSessionId() const override
    {
        return sessionId;
    }

    bool SetSessionId(const std::string& id, const std::string& version) override
    {
        if (!resumable) {
            return false;
        }
        sessionId = id;
        protocolVersion = version;
        if (!id.empty()) {
            std::lock_guard<std::mutex> lock(mutex_);
            adoptedSessionIds_.push_back(id);
        }
        return true;
    }

    // What the real transports report through TransportCallback::OnDisconnected.
    void Disconnect(const std::string& reason)
    {
        callback_->OnDisconnected(reason);
    }

    std::vector<std::string> SentMethods()
    {
        std::lock_guard<std::mutex> lock(mutex_);
        return sentMethods_;
    }

    int Count(const std::string& method)
    {
        auto methods = SentMethods();
        return static_cast<int>(std::count(methods.begin(), methods.end(), method));
    }

    std::vector<std::string> AdoptedSessionIds()
    {
        std::lock_guard<std::mutex> lock(mutex_);
        return adoptedSessionIds_;
    }

    FakeServer& server_;
    std::shared_ptr<TransportCallback> callback_;
    bool resumable{true};
    std::string sessionId;
    std::string protocolVersion;
    std::atomic<int> connects{0};

private:
    std::mutex mutex_;
    std::vector<std::string> sentMethods_;
    std::vector<std::string> adoptedSessionIds_;
};

void FakeServer::Attach(FakeServerTransport& transport)
{
    // Every handler is assigned under this one lock. The lambdas run later.
    std::lock_guard<std::mutex> lock(mutex_);
    handlers_["initialize"] = MakeInitializeHandler(transport);
    handlers_["ping"] = MakePingHandler(transport);
    handlers_["tools/list"] = MakeToolsListHandler();
    handlers_["resources/list"] = MakeResourcesListHandler();
    handlers_["resources/templates/list"] = MakeResourceTemplatesListHandler();
    handlers_["prompts/list"] = MakePromptsListHandler();
    handlers_["tools/call"] = MakeToolsCallHandler();
}

std::function<json(const json&)> FakeServer::MakeInitializeHandler(FakeServerTransport& transport)
{
    return [this, transportPtr = &transport](const json&) {
        if (Fail()) {
            throw HandlerError{static_cast<int>(JsonRpcErrorCode::INTERNAL_ERROR), "server down"};
        }
        transportPtr->sessionId = NewSessionId();
        return json{{"protocolVersion", protocolVersion},
                    {"capabilities",
                     {{"tools", {{"listChanged", true}}},
                      {"resources", {{"subscribe", true}}},
                      {"prompts", json::object()}}},
                    {"serverInfo", {{"name", serverName}, {"version", serverVersion}}},
                    {"instructions", "fake instructions"}};
    };
}

std::function<json(const json&)> FakeServer::MakePingHandler(FakeServerTransport& transport)
{
    return [this, transportPtr = &transport](const json&) {
        if (Fail() || !IsLive(transportPtr->GetSessionId())) {
            throw HandlerError{static_cast<int>(JsonRpcErrorCode::INVALID_REQUEST), "Session terminated"};
        }
        return json::object();
    };
}

std::function<json(const json&)> FakeServer::MakeToolsListHandler()
{
    return [this](const json& request) {
        if (TakeMethodFailure("tools/list")) {
            throw HandlerError{static_cast<int>(JsonRpcErrorCode::INTERNAL_ERROR), "tools/list failed"};
        }
        if (toolsPageSize == 0) {
            return json{{"tools", tools}};
        }
        size_t start = 0;
        if (request.contains("params") && request.at("params").contains("cursor")) {
            start = static_cast<size_t>(std::stoul(request.at("params").at("cursor").get<std::string>()));
        }
        const size_t end = std::min(tools.size(), start + toolsPageSize);
        json page{{"tools", json::array()}};
        for (size_t i = start; i < end; ++i) {
            page["tools"].push_back(tools[i]);
        }
        if (end < tools.size()) {
            page["nextCursor"] = std::to_string(end);
        }
        return page;
    };
}

std::function<json(const json&)> FakeServer::MakeResourcesListHandler()
{
    return [this](const json&) {
        if (TakeMethodFailure("resources/list")) {
            throw HandlerError{static_cast<int>(JsonRpcErrorCode::INTERNAL_ERROR), "resources/list failed"};
        }
        return json{{"resources", resources}};
    };
}

std::function<json(const json&)> FakeServer::MakeResourceTemplatesListHandler()
{
    return [this](const json&) {
        if (TakeMethodFailure("resources/templates/list")) {
            throw HandlerError{static_cast<int>(JsonRpcErrorCode::INTERNAL_ERROR),
                               "resources/templates/list failed"};
        }
        return json{{"resourceTemplates", resourceTemplates}};
    };
}

std::function<json(const json&)> FakeServer::MakePromptsListHandler()
{
    return [this](const json&) {
        if (TakeMethodFailure("prompts/list")) {
            throw HandlerError{static_cast<int>(JsonRpcErrorCode::INTERNAL_ERROR), "prompts/list failed"};
        }
        return json{{"prompts", prompts}};
    };
}

std::function<json(const json&)> FakeServer::MakeToolsCallHandler()
{
    return [this](const json&) {
        json content = json::array({{{"type", "text"}, {"text", "ok"}}});
        return json{{"content", std::move(content)},
                    {"structuredContent", toolStructuredContent},
                    {"isError", false}};
    };
}

// Store whose candidates are set by the test.
class MemorySessionStore final : public SessionStore {
public:
    ~MemorySessionStore() = default;

    std::vector<SessionState> Load(const std::string& key) override
    {
        loads++;
        lastKey = key;
        return candidates;
    }

    void Save(const std::string& key, const SessionState& state) override
    {
        saves++;
        lastKey = key;
        saved = state;
    }

    std::vector<SessionState> candidates;
    SessionState saved;
    std::string lastKey;
    int loads{0};
    int saves{0};
};

// Collects what the client reports through the recovery callback.
class RecoveryLog {
public:
    ~RecoveryLog() = default;

    McpClient::SessionRecoveryCallback Callback()
    {
        return [this](const SessionRecoveryResult& result) {
            std::lock_guard<std::mutex> lock(mutex_);
            results.push_back(result);
        };
    }

    // Waits until the callback was called `count` times.
    bool WaitFor(size_t count)
    {
        const auto deadline = std::chrono::steady_clock::now() + WAIT;
        while (std::chrono::steady_clock::now() < deadline) {
            {
                std::lock_guard<std::mutex> lock(mutex_);
                if (results.size() >= count) {
                    return true;
                }
            }
            std::this_thread::sleep_for(5ms);
        }
        return false;
    }

    std::vector<SessionRecoveryResult> Results()
    {
        std::lock_guard<std::mutex> lock(mutex_);
        return results;
    }

private:
    std::mutex mutex_;
    std::vector<SessionRecoveryResult> results;
};

SessionRecoveryConfig MakeRecovery(std::shared_ptr<SessionStore> store)
{
    SessionRecoveryConfig config;
    config.store = std::move(store);
    config.key = STORE_KEY;
    config.reconnectInterval = 10ms;
    config.requestTimeout = 2s;
    return config;
}

std::vector<std::string> Names(const std::vector<Tool>& tools)
{
    std::vector<std::string> names;
    for (const auto& tool : tools) {
        names.push_back(tool.name);
    }
    return names;
}

class FileSessionStoreTest : public ::testing::Test {
protected:
    ~FileSessionStoreTest() = default;

    void SetUp() override
    {
        dir_ = TempDir();
    }

    void TearDown() override
    {
        std::error_code ec;
        std::filesystem::remove_all(dir_, ec);
    }

    static SessionState FullState()
    {
        SessionState state;
        state.protocolVersion = LATEST_PROTOCOL_VERSION;
        state.sessionId = "session-1";
        state.savedAtMs = SAMPLE_SAVED_AT_MS;
        state.serverInfo.name = "server";
        state.serverInfo.title = "Server";
        state.serverInfo.version = "2.0";
        state.serverInfo.websiteUrl = "https://example.com";
        state.instructions = "be nice";
        state.serverCapabilities.tools = ToolsCapabilities{true};
        state.serverCapabilities.resources = ResourcesCapabilities{true, false};
        state.serverCapabilities.prompts = PromptsCapabilities{std::nullopt};

        Tool tool;
        tool.name = "echo";
        tool.inputSchema = R"({"type":"object"})";
        tool.outputSchema = R"({"type":"object","properties":{"ok":{"type":"boolean"}}})";
        tool.annotations = ToolAnnotations{std::string("Echo"), true, false, true, false};
        state.tools.push_back(tool);

        ResourceInfo resource;
        resource.uri = "file:///a";
        resource.name = "a";
        resource.icons = std::vector<Icon>{{"https://example.com/a.png", "image/png", std::nullopt, "light"}};
        state.resources.push_back(resource);

        ResourceTemplate resourceTemplate;
        resourceTemplate.uriTemplate = "file:///{id}";
        resourceTemplate.name = "by id";
        state.resourceTemplates.push_back(resourceTemplate);

        PromptInfo prompt;
        prompt.name = "greet";
        prompt.arguments = std::vector<PromptArgument>{{"name", "who", true, std::nullopt}};
        state.prompts.push_back(prompt);
        return state;
    }

    std::string dir_;
};

TEST_F(FileSessionStoreTest, SaveThenLoadReturnsTheSameState)
{
    FileSessionStore store(dir_);
    const SessionState saved = FullState();
    store.Save(STORE_KEY, saved);

    auto loaded = store.Load(STORE_KEY);
    ASSERT_EQ(loaded.size(), 1u);
    EXPECT_EQ(json(loaded[0]), json(saved));
}

TEST_F(FileSessionStoreTest, LoadReturnsNothingForMissingOrUnusableFile)
{
    FileSessionStore store(dir_);
    EXPECT_TRUE(store.Load("missing").empty());

    store.Save(STORE_KEY, FullState());
    const std::string path = dir_ + "/" + STORE_FILE;
    ASSERT_TRUE(std::filesystem::exists(path));

    const std::vector<std::string> unusable = {
        "not json at all",
        R"({"version":99,"protocolVersion":"2025-06-18"})",
        R"({"version":1,"tools":[{"description":"tool without name"}]})",
    };
    for (const auto& content : unusable) {
        std::ofstream out(path, std::ios::trunc);
        out << content;
        out.close();
        EXPECT_TRUE(store.Load(STORE_KEY).empty()) << content;
    }
}

TEST_F(FileSessionStoreTest, SaveReplacesThePreviousState)
{
    FileSessionStore store(dir_);
    store.Save(STORE_KEY, FullState());

    SessionState second;
    second.protocolVersion = DEFAULT_PROTOCOL_VERSION;
    store.Save(STORE_KEY, second);

    auto loaded = store.Load(STORE_KEY);
    ASSERT_EQ(loaded.size(), 1u);
    EXPECT_EQ(json(loaded[0]), json(second));
    // The encoded endpoint URL became the file name, and no temporary file was left behind.
    const std::set<std::string> files = {STORE_FILE};
    std::set<std::string> actual;
    for (const auto& entry : std::filesystem::directory_iterator(dir_)) {
        actual.insert(entry.path().filename().string());
    }
    EXPECT_EQ(actual, files);
}

TEST_F(FileSessionStoreTest, DistinctKeysKeepDistinctFiles)
{
    FileSessionStore store(dir_);
    SessionState slash = FullState();
    slash.sessionId = "session-slash";
    SessionState underscore = FullState();
    underscore.sessionId = "session-underscore";
    store.Save("srv/a", slash);
    store.Save("srv_a", underscore);

    auto loadedSlash = store.Load("srv/a");
    auto loadedUnderscore = store.Load("srv_a");
    ASSERT_EQ(loadedSlash.size(), 1u);
    ASSERT_EQ(loadedUnderscore.size(), 1u);
    EXPECT_EQ(loadedSlash[0].sessionId, "session-slash");
    EXPECT_EQ(loadedUnderscore[0].sessionId, "session-underscore");

    store.Save("https://h:1", slash);
    store.Save("https___h_1", underscore);
    EXPECT_EQ(store.Load("https://h:1")[0].sessionId, "session-slash");
    EXPECT_EQ(store.Load("https___h_1")[0].sessionId, "session-underscore");
}

TEST_F(FileSessionStoreTest, ConcurrentSaveDoesNotThrow)
{
    const SessionState state = FullState();
    std::atomic<int> failures{0};
    std::vector<std::thread> threads;
    threads.reserve(CONCURRENT_SAVERS);
    for (int i = 0; i < CONCURRENT_SAVERS; ++i) {
        threads.emplace_back([&]() {
            try {
                FileSessionStore store(dir_);
                store.Save(STORE_KEY, state);
            } catch (...) {
                failures.fetch_add(1);
            }
        });
    }
    for (auto& thread : threads) {
        thread.join();
    }
    EXPECT_EQ(failures.load(), 0);
    FileSessionStore store(dir_);
    EXPECT_EQ(store.Load(STORE_KEY).size(), 1u);
}

TEST_F(FileSessionStoreTest, SaveRestrictsDirectoryAndFilePermissions)
{
    std::filesystem::create_directories(dir_);
    std::filesystem::permissions(dir_,
        std::filesystem::perms::owner_all | std::filesystem::perms::group_read | std::filesystem::perms::others_read,
        std::filesystem::perm_options::replace);
    {
        std::ofstream out(std::filesystem::path(dir_) / STORE_FILE, std::ios::trunc);
        out << "{}\n";
    }
    std::filesystem::permissions(std::filesystem::path(dir_) / STORE_FILE,
        std::filesystem::perms::owner_read | std::filesystem::perms::owner_write |
            std::filesystem::perms::group_read | std::filesystem::perms::others_read,
        std::filesystem::perm_options::replace);

    FileSessionStore store(dir_);
    store.Save(STORE_KEY, FullState());

    const auto dirPerms = std::filesystem::status(dir_).permissions() & std::filesystem::perms::all;
    EXPECT_EQ(dirPerms, std::filesystem::perms::owner_all);
    const auto filePerms =
        std::filesystem::status(std::filesystem::path(dir_) / STORE_FILE).permissions() & std::filesystem::perms::all;
    EXPECT_EQ(filePerms, std::filesystem::perms::owner_read | std::filesystem::perms::owner_write);
}

class SessionRecoveryTest : public ::testing::Test {
protected:
    ~SessionRecoveryTest() = default;

    void SetUp() override
    {
        dir_ = TempDir();
        store_ = std::make_shared<FileSessionStore>(dir_);
        server_ = std::make_unique<FakeServer>();
        server_->tools = json::array({ToolJson("keep", "kept"), ToolJson("old", "going away"),
            ToolJson("changed", "before"), ToolJson("paged", "on the second page")});
        server_->toolsPageSize = TOOLS_PAGE_SIZE;
        server_->resources = json::array({ResourceJson("file:///a")});
        server_->resourceTemplates = json::array({TemplateJson("file:///{id}")});
        server_->prompts = json::array({PromptJson("greet", "hello")});
    }

    void TearDown() override
    {
        client_.reset();
        std::error_code ec;
        std::filesystem::remove_all(dir_, ec);
    }

    // Creates a client with `recovery` and the recovery callback wired to `log`.
    McpClientImplement& CreateClient(SessionRecoveryConfig recovery, RecoveryLog& log)
    {
        transport_ = std::make_shared<FakeServerTransport>(*server_);
        client_ = std::make_unique<McpClientImplement>(ClientConfig{}, transport_);
        client_->SetSessionRecoveryCallback(log.Callback());
        client_->SetSessionRecovery(recovery);
        return *client_;
    }

    std::string dir_;
    std::shared_ptr<FileSessionStore> store_;
    std::unique_ptr<FakeServer> server_;
    std::shared_ptr<FakeServerTransport> transport_;
    std::unique_ptr<McpClientImplement> client_;
};

// Without a store the handshake is exactly what it was before session recovery existed.
TEST_F(SessionRecoveryTest, NoStoreSendsPlainInitialize)
{
    RecoveryLog log;
    transport_ = std::make_shared<FakeServerTransport>(*server_);
    client_ = std::make_unique<McpClientImplement>(ClientConfig{}, transport_);
    client_->SetSessionRecoveryCallback(log.Callback());

    SessionRecoveryConfig noStore; // store stays null
    ASSERT_NO_THROW(client_->SetSessionRecovery(noStore));

    auto init = client_->Initialize().get();
    ASSERT_NE(init, nullptr);
    EXPECT_EQ(init->serverInfo.name, "fake-server");
    EXPECT_EQ(init->protocolVersion, LATEST_PROTOCOL_VERSION);
    EXPECT_EQ(transport_->SentMethods(), (std::vector<std::string>{"initialize", "notifications/initialized"}));
    EXPECT_TRUE(log.Results().empty());
}

// The first run has nothing to resume: full handshake, lists read, state saved.
TEST_F(SessionRecoveryTest, InitializeWithoutStoredStateReinitializesAndSaves)
{
    RecoveryLog log;
    auto& client = CreateClient(MakeRecovery(store_), log);

    auto init = client.Initialize().get();

    ASSERT_NE(init, nullptr);
    EXPECT_EQ(init->instructions, "fake instructions");
    ASSERT_EQ(log.WaitFor(1), true) << "recovery callback not invoked";
    const auto result = log.Results()[0];
    EXPECT_EQ(result.status, SessionRecoveryStatus::Reinitialized);
    EXPECT_TRUE(result.tools.added.empty());
    EXPECT_TRUE(result.prompts.removed.empty());

    // tools/list answered in two pages, every page is read.
    EXPECT_EQ(transport_->SentMethods(),
              (std::vector<std::string>{"initialize", "notifications/initialized", "tools/list", "tools/list",
                                        "resources/list", "resources/templates/list", "prompts/list"}));

    const auto stored = store_->Load(STORE_KEY);
    ASSERT_EQ(stored.size(), 1u);
    EXPECT_EQ(stored[0].sessionId, "s-1");
    EXPECT_EQ(stored[0].protocolVersion, LATEST_PROTOCOL_VERSION);
    EXPECT_EQ(stored[0].serverInfo.name, "fake-server");
    EXPECT_EQ(stored[0].instructions, "fake instructions");
    EXPECT_TRUE(stored[0].serverCapabilities.tools.has_value());
    EXPECT_TRUE(stored[0].serverCapabilities.resources.has_value());
    EXPECT_TRUE(stored[0].serverCapabilities.prompts.has_value());
    EXPECT_EQ(Names(stored[0].tools), (std::vector<std::string>{"keep", "old", "changed", "paged"}));
    EXPECT_EQ(stored[0].resources.size(), 1u);
    EXPECT_EQ(stored[0].resourceTemplates.size(), 1u);
    EXPECT_EQ(stored[0].prompts.size(), 1u);
    EXPECT_GT(stored[0].savedAtMs, 0);
}

// Second process, same store, server still holds the session: a ping, then only the lists are
// re-read and the differences reported. No new handshake.
TEST_F(SessionRecoveryTest, RestartResumesStoredSessionAndSyncsChangedLists)
{
    RecoveryLog log;
    CreateClient(MakeRecovery(store_), log).Initialize().get();
    client_.reset();
    const int64_t savedAt = store_->Load(STORE_KEY)[0].savedAtMs;

    // The server changed its lists while the client was away.
    server_->tools = json::array({ToolJson("keep", "kept"), ToolJson("changed", "after"),
        ToolJson("added", "new"), ToolJson("paged", "on the second page")});
    server_->toolsPageSize = 0;
    server_->resources = json::array({ResourceJson("file:///b")});
    server_->resourceTemplates = json::array();
    server_->prompts = json::array({PromptJson("greet", "hello"), PromptJson("bye", "farewell")});

    RecoveryLog secondLog;
    auto& client = CreateClient(MakeRecovery(store_), secondLog);
    auto init = client.Initialize().get();

    ASSERT_EQ(secondLog.WaitFor(1), true) << "recovery callback not invoked";
    const auto result = secondLog.Results()[0];
    EXPECT_EQ(result.status, SessionRecoveryStatus::Resumed);
    EXPECT_EQ(result.tools.added, (std::vector<std::string>{"added"}));
    EXPECT_EQ(result.tools.removed, (std::vector<std::string>{"old"}));
    EXPECT_EQ(result.tools.changed, (std::vector<std::string>{"changed"}));
    EXPECT_EQ(result.resources.added, (std::vector<std::string>{"file:///b"}));
    EXPECT_EQ(result.resources.removed, (std::vector<std::string>{"file:///a"}));
    EXPECT_EQ(result.resourceTemplates.removed, (std::vector<std::string>{"file:///{id}"}));
    EXPECT_EQ(result.prompts.added, (std::vector<std::string>{"bye"}));

    EXPECT_EQ(transport_->AdoptedSessionIds(), (std::vector<std::string>{"s-1"}));
    EXPECT_EQ(transport_->SentMethods(),
              (std::vector<std::string>{"ping", "tools/list", "resources/list", "resources/templates/list",
                                        "prompts/list"}));

    // The session is usable as if it had been initialized normally.
    ASSERT_NE(init, nullptr);
    EXPECT_EQ(init->serverInfo.name, "fake-server");
    EXPECT_EQ(init->protocolVersion, LATEST_PROTOCOL_VERSION);
    EXPECT_EQ(init->instructions, "fake instructions");
    EXPECT_TRUE(client.GetServerCapabilities().tools.has_value());
    auto tools = client.ListTools().get();
    ASSERT_EQ(tools->tools.size(), 4u);

    // And the store now holds the server's current lists.
    const auto stored = store_->Load(STORE_KEY);
    ASSERT_EQ(stored.size(), 1u);
    EXPECT_EQ(stored[0].sessionId, "s-1");
    EXPECT_GE(stored[0].savedAtMs, savedAt);
    ASSERT_EQ(stored[0].tools.size(), 4u);
    EXPECT_EQ(stored[0].tools[1].description, "after");
    EXPECT_TRUE(stored[0].resourceTemplates.empty());
    EXPECT_EQ(stored[0].prompts.size(), 2u);
}

// Server restarted and lost the session: the ping is rejected, the client falls back to a
// full handshake and still reports what changed against the stored state.
TEST_F(SessionRecoveryTest, RejectedStoredSessionFallsBackToFullInitialize)
{
    RecoveryLog log;
    CreateClient(MakeRecovery(store_), log).Initialize().get();
    client_.reset();

    server_->Restart();
    server_->tools = json::array({ToolJson("keep", "kept"), ToolJson("old", "going away"),
        ToolJson("changed", "after"), ToolJson("paged", "on the second page")});
    server_->toolsPageSize = 0;

    RecoveryLog secondLog;
    CreateClient(MakeRecovery(store_), secondLog).Initialize().get();

    ASSERT_EQ(secondLog.WaitFor(1), true) << "recovery callback not invoked";
    const auto result = secondLog.Results()[0];
    EXPECT_EQ(result.status, SessionRecoveryStatus::Reinitialized);
    EXPECT_EQ(result.tools.changed, (std::vector<std::string>{"changed"}));
    EXPECT_TRUE(result.tools.added.empty());
    EXPECT_TRUE(result.tools.removed.empty());

    EXPECT_EQ(transport_->AdoptedSessionIds(), (std::vector<std::string>{"s-1"}));
    EXPECT_EQ(transport_->SentMethods(),
              (std::vector<std::string>{"ping", "initialize", "notifications/initialized", "tools/list",
                                        "resources/list", "resources/templates/list", "prompts/list"}));
    // The handshake produced a new session id, which replaced the stale one in the store.
    EXPECT_EQ(store_->Load(STORE_KEY)[0].sessionId, "s-2");
}

// A stored protocol version this client does not speak, or a transport without session ids,
// leaves nothing to probe: straight to the full handshake.
TEST_F(SessionRecoveryTest, UnusableStoredSessionSkipsTheProbe)
{
    RecoveryLog log;
    CreateClient(MakeRecovery(store_), log).Initialize().get();

    auto stored = store_->Load(STORE_KEY);
    ASSERT_EQ(stored.size(), 1u);
    stored[0].protocolVersion = "1999-01-01";
    store_->Save(STORE_KEY, stored[0]);

    RecoveryLog secondLog;
    CreateClient(MakeRecovery(store_), secondLog).Initialize().get();
    ASSERT_EQ(secondLog.WaitFor(1), true) << "recovery callback not invoked";
    EXPECT_EQ(secondLog.Results()[0].status, SessionRecoveryStatus::Reinitialized);
    EXPECT_EQ(transport_->Count("ping"), 0);
    EXPECT_EQ(transport_->Count("initialize"), 1);
    EXPECT_EQ(store_->Load(STORE_KEY)[0].protocolVersion, LATEST_PROTOCOL_VERSION);

    // Same with a transport that cannot carry a session id.
    RecoveryLog thirdLog;
    auto& client = CreateClient(MakeRecovery(store_), thirdLog);
    transport_->resumable = false;
    client.Initialize().get();
    ASSERT_EQ(thirdLog.WaitFor(1), true) << "recovery callback not invoked";
    EXPECT_EQ(thirdLog.Results()[0].status, SessionRecoveryStatus::Reinitialized);
    EXPECT_TRUE(transport_->AdoptedSessionIds().empty());
    EXPECT_EQ(transport_->Count("ping"), 0);
    EXPECT_EQ(transport_->Count("initialize"), 1);
}

// Several candidates: the ones this client cannot use are skipped, the others are tried
// newest first until the server accepts one.
TEST_F(SessionRecoveryTest, CandidatesAreSkippedOrTriedUntilOneIsAccepted)
{
    RecoveryLog log;
    CreateClient(MakeRecovery(store_), log).Initialize().get();
    const SessionState state = store_->Load(STORE_KEY)[0];

    auto memory = std::make_shared<MemorySessionStore>();
    SessionState unsupported = state;
    unsupported.savedAtMs = UNSUPPORTED_SESSION_SAVED_AT_MS;
    unsupported.protocolVersion = "1999-01-01";
    unsupported.sessionId = "s-future";
    SessionState stale = state;
    stale.savedAtMs = STALE_SESSION_SAVED_AT_MS;
    stale.sessionId = "s-stale"; // never issued by the server
    SessionState live = state;
    live.savedAtMs = LIVE_SESSION_SAVED_AT_MS;
    live.sessionId = "s-1";
    memory->candidates = {unsupported, stale, live};

    RecoveryLog secondLog;
    CreateClient(MakeRecovery(memory), secondLog).Initialize().get();
    ASSERT_EQ(secondLog.WaitFor(1), true) << "recovery callback not invoked";
    EXPECT_EQ(secondLog.Results()[0].status, SessionRecoveryStatus::Resumed);
    EXPECT_EQ(transport_->AdoptedSessionIds(), (std::vector<std::string>{"s-stale", "s-1"}));
    EXPECT_EQ(transport_->Count("ping"), PINGS_FOR_STALE_AND_LIVE_CANDIDATES);
    EXPECT_EQ(transport_->Count("initialize"), 0);
    EXPECT_EQ(memory->loads, 1);
    EXPECT_EQ(memory->saves, 1);
    EXPECT_EQ(memory->lastKey, STORE_KEY);
    EXPECT_EQ(memory->saved.sessionId, "s-1");

    // Nothing usable at all: full handshake, and the store is overwritten.
    RecoveryLog thirdLog;
    memory->candidates = {unsupported};
    CreateClient(MakeRecovery(memory), thirdLog).Initialize().get();
    ASSERT_EQ(thirdLog.WaitFor(1), true) << "recovery callback not invoked";
    EXPECT_EQ(thirdLog.Results()[0].status, SessionRecoveryStatus::Reinitialized);
    EXPECT_EQ(transport_->Count("ping"), 0);
    EXPECT_EQ(transport_->Count("initialize"), 1);
    EXPECT_EQ(memory->saved.sessionId, "s-2");
}

// A disconnect starts the reconnect loop: while the server is down the attempts fail, and
// once it answers again the stored session is resumed.
TEST_F(SessionRecoveryTest, DisconnectReconnectsAndResumesWhenTheServerIsBack)
{
    RecoveryLog log;
    auto recovery = MakeRecovery(store_);
    recovery.maxReconnectAttempts = RECONNECT_ATTEMPTS_WHEN_SERVER_RETURNS;
    auto& client = CreateClient(recovery, log);
    client.Initialize().get();
    ASSERT_EQ(log.WaitFor(1), true) << "recovery callback not invoked";
    const size_t initialMessages = transport_->SentMethods().size();
    server_->toolsPageSize = 0; // one tools/list per synchronization from here on

    server_->failuresLeft = FAILURES_ON_FIRST_RECONNECT_ATTEMPT; // the ping and the initialize of the first attempt
    transport_->Disconnect("connection reset");

    ASSERT_EQ(log.WaitFor(CALLBACKS_AFTER_RECONNECT), true) << "reconnect did not complete";
    const auto result = log.Results()[1];
    EXPECT_EQ(result.status, SessionRecoveryStatus::Resumed);
    EXPECT_TRUE(result.tools.added.empty());

    auto after = transport_->SentMethods();
    const std::vector<std::string> reconnectMessages(after.begin() + static_cast<long>(initialMessages), after.end());
    EXPECT_EQ(reconnectMessages,
              (std::vector<std::string>{"ping", "initialize", "ping", "tools/list", "resources/list",
                                        "resources/templates/list", "prompts/list"}));
    EXPECT_EQ(transport_->connects, CONNECTS_AFTER_ONE_FAILED_RECONNECT); // Initialize plus one Connect per attempt
    EXPECT_EQ(store_->Load(STORE_KEY)[0].sessionId, "s-1");

    // The client is still usable.
    EXPECT_EQ(client.ListTools().get()->tools.size(), 4u);
}

TEST_F(SessionRecoveryTest, DisconnectGivesUpAfterConfiguredAttempts)
{
    RecoveryLog log;
    auto recovery = MakeRecovery(store_);
    recovery.maxReconnectAttempts = RECONNECT_ATTEMPTS_BEFORE_GIVING_UP;
    CreateClient(recovery, log).Initialize().get();
    ASSERT_EQ(log.WaitFor(1), true) << "recovery callback not invoked";

    server_->failuresLeft = FAILURES_EXCEEDING_RECONNECT_BUDGET;
    transport_->Disconnect("connection reset");

    ASSERT_EQ(log.WaitFor(CALLBACKS_AFTER_RECONNECT), true) << "reconnect loop did not report giving up";
    const auto result = log.Results()[1];
    EXPECT_EQ(result.status, SessionRecoveryStatus::Failed);
    EXPECT_FALSE(result.error.empty());

    const int pings = transport_->Count("ping");
    EXPECT_EQ(pings, static_cast<int>(RECONNECT_ATTEMPTS_BEFORE_GIVING_UP));
    std::this_thread::sleep_for(50ms);
    EXPECT_EQ(transport_->Count("ping"), pings); // no further attempts
}

TEST_F(SessionRecoveryTest, DisconnectWithoutAutoReconnectDoesNothing)
{
    RecoveryLog log;
    auto recovery = MakeRecovery(store_);
    recovery.autoReconnect = false;
    CreateClient(recovery, log).Initialize().get();
    ASSERT_EQ(log.WaitFor(1), true) << "recovery callback not invoked";
    const size_t before = transport_->SentMethods().size();

    transport_->Disconnect("connection reset");
    std::this_thread::sleep_for(50ms);

    EXPECT_EQ(transport_->SentMethods().size(), before);
    EXPECT_EQ(log.Results().size(), 1u);
}

// Closing while the reconnect loop waits between attempts must not block or crash.
TEST_F(SessionRecoveryTest, CloseGracefullyStopsTheReconnectLoop)
{
    RecoveryLog log;
    auto recovery = MakeRecovery(store_);
    recovery.maxReconnectAttempts = MANY_RECONNECT_ATTEMPTS;
    recovery.reconnectInterval = 200ms;
    auto& client = CreateClient(recovery, log);
    client.Initialize().get();
    ASSERT_EQ(log.WaitFor(1), true) << "recovery callback not invoked";

    server_->failuresLeft = FAILURES_WHILE_WAITING_TO_CLOSE;
    transport_->Disconnect("connection reset");
    std::this_thread::sleep_for(50ms);

    const auto start = std::chrono::steady_clock::now();
    ASSERT_NO_THROW(client.CloseGracefully());
    EXPECT_LT(std::chrono::steady_clock::now() - start, 2s);

    const int pings = transport_->Count("ping");
    std::this_thread::sleep_for(300ms);
    EXPECT_EQ(transport_->Count("ping"), pings);
    EXPECT_EQ(log.Results().size(), 1u); // a closed client does not report giving up
    EXPECT_THROW(client.ListTools(), std::runtime_error);
}

// A server that never answers makes Initialize() fail instead of hanging; nothing is stored.
TEST_F(SessionRecoveryTest, UnansweredInitializeFailsAfterRequestTimeout)
{
    RecoveryLog log;
    auto recovery = MakeRecovery(store_);
    recovery.requestTimeout = 100ms;
    auto& client = CreateClient(recovery, log);
    server_->silent = true;

    const auto start = std::chrono::steady_clock::now();
    ASSERT_THROW(client.Initialize().get(), std::runtime_error);
    EXPECT_GE(std::chrono::steady_clock::now() - start, 100ms);
    EXPECT_TRUE(store_->Load(STORE_KEY).empty());
    EXPECT_TRUE(log.Results().empty());
}

TEST_F(SessionRecoveryTest, RecoveryConfigIsRejectedAfterInitialize)
{
    RecoveryLog log;
    CreateClient(MakeRecovery(store_), log).Initialize().get();
    EXPECT_THROW(client_->SetSessionRecovery(MakeRecovery(store_)), std::runtime_error);
}

// A custom store can return a tool whose outputSchema is not JSON. Resume must
// skip that schema and keep the session instead of throwing out of Initialize().
TEST_F(SessionRecoveryTest, InvalidStoredToolSchemaDoesNotAbortResume)
{
    RecoveryLog log;
    CreateClient(MakeRecovery(store_), log).Initialize().get();
    auto stored = store_->Load(STORE_KEY);
    ASSERT_EQ(stored.size(), 1u);
    Tool broken;
    broken.name = "broken-schema";
    broken.outputSchema = "not-json{";
    stored[0].tools.push_back(std::move(broken));
    client_.reset();

    auto memory = std::make_shared<MemorySessionStore>();
    memory->candidates = stored;

    RecoveryLog secondLog;
    auto init = CreateClient(MakeRecovery(memory), secondLog).Initialize().get();
    ASSERT_EQ(secondLog.WaitFor(1), true) << "recovery callback not invoked";
    EXPECT_EQ(secondLog.Results()[0].status, SessionRecoveryStatus::Resumed);
    ASSERT_NE(init, nullptr);
    EXPECT_EQ(transport_->Count("initialize"), 0);
    EXPECT_EQ(transport_->Count("ping"), 1);
}

void ExpectNoDiff(const SessionListDiff& diff)
{
    EXPECT_TRUE(diff.added.empty());
    EXPECT_TRUE(diff.removed.empty());
    EXPECT_TRUE(diff.changed.empty());
}

void ExpectToolsKept(const SessionState& before, const SessionState& stored)
{
    EXPECT_EQ(Names(stored.tools), Names(before.tools));
    ASSERT_EQ(stored.tools.size(), before.tools.size());
    ASSERT_FALSE(stored.tools.empty());
    for (size_t i = 0; i < stored.tools.size(); ++i) {
        EXPECT_EQ(stored.tools[i].description, before.tools[i].description);
        ASSERT_EQ(stored.tools[i].outputSchema.has_value(), before.tools[i].outputSchema.has_value());
        if (before.tools[i].outputSchema.has_value()) {
            EXPECT_EQ(json::parse(*stored.tools[i].outputSchema), json::parse(*before.tools[i].outputSchema));
        }
    }
}

// CallTool must reject structuredContent that does not match the cached output schema.
void ExpectSchemaViolation(McpClientImplement& client, FakeServer& server, const std::string& tool,
                           const json& structured)
{
    server.toolStructuredContent = structured;
    std::string message;
    try {
        (void)client.CallTool(tool, std::nullopt).get();
    } catch (const std::runtime_error& e) {
        message = e.what();
    }
    EXPECT_NE(message.find("Invalid structured content"), std::string::npos) << message;
}

// CallTool must accept structuredContent. A missing schema cache takes this path too.
void ExpectSchemaAccepted(McpClientImplement& client, FakeServer& server, const std::string& tool,
                          const json& structured)
{
    server.toolStructuredContent = structured;
    std::shared_ptr<CallToolResult> result;
    std::string message;
    try {
        result = client.CallTool(tool, std::nullopt).get();
    } catch (const std::runtime_error& e) {
        message = e.what();
    }
    EXPECT_TRUE(message.empty()) << message;
    ASSERT_NE(result, nullptr);
    EXPECT_FALSE(result->isError);
}

// The server still advertises tools and resources, but those list reads fail after a
// successful ping. The failed lists stay in the store, their diffs stay empty, and the
// output schema seeded at resume still rejects structuredContent that does not match.
TEST_F(SessionRecoveryTest, FailedListReadsKeepStoredListsAndSchemaCache)
{
    const json schema = json::parse(OK_OUTPUT_SCHEMA);
    server_->tools = json::array({ToolJson("keep", "kept", schema), ToolJson("old", "going away", schema)});
    server_->toolsPageSize = 0;

    RecoveryLog log;
    CreateClient(MakeRecovery(store_), log).Initialize().get();
    ASSERT_EQ(log.WaitFor(1), true) << "recovery callback not invoked";
    client_.reset();
    const SessionState before = store_->Load(STORE_KEY)[0];
    ASSERT_FALSE(before.tools.empty());
    ASSERT_TRUE(before.tools[0].outputSchema.has_value());
    ASSERT_FALSE(before.resources.empty());

    server_->FailNextCalls("tools/list", ONE_FAILED_LIST_READ);
    server_->FailNextCalls("resources/list", ONE_FAILED_LIST_READ);

    RecoveryLog secondLog;
    auto& client = CreateClient(MakeRecovery(store_), secondLog);
    auto init = client.Initialize().get();
    ASSERT_EQ(secondLog.WaitFor(1), true) << "recovery callback not invoked";
    const auto result = secondLog.Results()[0];
    EXPECT_EQ(result.status, SessionRecoveryStatus::Resumed);
    ExpectNoDiff(result.tools);
    ExpectNoDiff(result.resources);
    EXPECT_EQ(transport_->Count("ping"), 1);
    EXPECT_EQ(transport_->Count("initialize"), 0);
    EXPECT_EQ(transport_->Count("tools/list"), 1);
    EXPECT_EQ(transport_->Count("resources/list"), 1);

    const SessionState stored = store_->Load(STORE_KEY)[0];
    ExpectToolsKept(before, stored);
    ASSERT_EQ(stored.resources.size(), before.resources.size());
    EXPECT_EQ(stored.resources[0].uri, before.resources[0].uri);
    EXPECT_EQ(stored.sessionId, before.sessionId);
    EXPECT_GE(stored.savedAtMs, before.savedAtMs);

    ASSERT_NE(init, nullptr);
    ExpectSchemaViolation(client, *server_, "keep", json{{"ok", "no"}});
    ExpectSchemaAccepted(client, *server_, "keep", json{{"ok", true}});
}

// tools/list fails while resources/list succeeds and the resource catalog changed.
// Tools stay stored and out of the diff; resources are updated in both.
TEST_F(SessionRecoveryTest, FailedToolsReadKeepsToolsWhileResourcesUpdate)
{
    const json schema = json::parse(OK_OUTPUT_SCHEMA);
    server_->tools = json::array({ToolJson("keep", "kept", schema)});
    server_->toolsPageSize = 0;
    server_->resources = json::array({ResourceJson("file:///a")});

    RecoveryLog log;
    CreateClient(MakeRecovery(store_), log).Initialize().get();
    ASSERT_EQ(log.WaitFor(1), true) << "recovery callback not invoked";
    client_.reset();
    const SessionState before = store_->Load(STORE_KEY)[0];

    server_->resources = json::array({ResourceJson("file:///b")});
    server_->FailNextCalls("tools/list", ONE_FAILED_LIST_READ);

    RecoveryLog secondLog;
    auto& client = CreateClient(MakeRecovery(store_), secondLog);
    client.Initialize().get();
    ASSERT_EQ(secondLog.WaitFor(1), true) << "recovery callback not invoked";
    const auto result = secondLog.Results()[0];
    EXPECT_EQ(result.status, SessionRecoveryStatus::Resumed);
    ExpectNoDiff(result.tools);
    EXPECT_EQ(result.resources.added, (std::vector<std::string>{"file:///b"}));
    EXPECT_EQ(result.resources.removed, (std::vector<std::string>{"file:///a"}));
    EXPECT_TRUE(result.resources.changed.empty());

    const SessionState stored = store_->Load(STORE_KEY)[0];
    ExpectToolsKept(before, stored);
    ASSERT_EQ(stored.resources.size(), 1u);
    EXPECT_EQ(stored.resources[0].uri, "file:///b");
    EXPECT_EQ(stored.prompts.size(), before.prompts.size());
    EXPECT_EQ(stored.resourceTemplates.size(), before.resourceTemplates.size());

    ExpectSchemaViolation(client, *server_, "keep", json{{"ok", "no"}});
    ExpectSchemaAccepted(client, *server_, "keep", json{{"ok", true}});
}

// A tools/list that succeeds replaces the stored catalog and the schema cache. A removed
// tool is no longer validated, and a tool whose outputSchema changed uses the new schema.
TEST_F(SessionRecoveryTest, SuccessfulRereadReplacesStoreAndSchemaCache)
{
    const json oldSchema = json::parse(OK_OUTPUT_SCHEMA);
    server_->tools = json::array({ToolJson("keep", "before", oldSchema), ToolJson("old", "going away", oldSchema)});
    server_->toolsPageSize = 0;

    RecoveryLog log;
    CreateClient(MakeRecovery(store_), log).Initialize().get();
    ASSERT_EQ(log.WaitFor(1), true) << "recovery callback not invoked";
    client_.reset();

    const json newSchema = json::parse(STATUS_OUTPUT_SCHEMA);
    server_->tools = json::array({ToolJson("keep", "after", newSchema), ToolJson("added", "new", newSchema)});

    RecoveryLog secondLog;
    auto& client = CreateClient(MakeRecovery(store_), secondLog);
    client.Initialize().get();
    ASSERT_EQ(secondLog.WaitFor(1), true) << "recovery callback not invoked";
    const auto result = secondLog.Results()[0];
    EXPECT_EQ(result.status, SessionRecoveryStatus::Resumed);
    EXPECT_EQ(result.tools.added, (std::vector<std::string>{"added"}));
    EXPECT_EQ(result.tools.removed, (std::vector<std::string>{"old"}));
    EXPECT_EQ(result.tools.changed, (std::vector<std::string>{"keep"}));

    const SessionState stored = store_->Load(STORE_KEY)[0];
    EXPECT_EQ(Names(stored.tools), (std::vector<std::string>{"keep", "added"}));
    ASSERT_TRUE(stored.tools[0].outputSchema.has_value());
    EXPECT_EQ(json::parse(*stored.tools[0].outputSchema), newSchema);
    EXPECT_EQ(stored.tools[0].description, "after");

    ExpectSchemaViolation(client, *server_, "keep", json{{"ok", true}});
    ExpectSchemaAccepted(client, *server_, "keep", json{{"status", "ready"}});
    ExpectSchemaAccepted(client, *server_, "old", json{{"status", "ready"}});
}

// tools/list is paged: the first page succeeds (and ListTools already caches those
// schemas), then a later page fails. The store and the diff must keep the old
// catalog, and the cache must be realigned to it rather than keep the partial page.
TEST_F(SessionRecoveryTest, PartialPagedToolsListKeepsStoredListsAndSchemaCache)
{
    const json oldSchema = json::parse(OK_OUTPUT_SCHEMA);
    const json newSchema = json::parse(STATUS_OUTPUT_SCHEMA);
    server_->tools = json::array({ToolJson("keep", "kept", oldSchema), ToolJson("old", "going away", oldSchema)});
    server_->toolsPageSize = 1;

    RecoveryLog log;
    CreateClient(MakeRecovery(store_), log).Initialize().get();
    ASSERT_EQ(log.WaitFor(1), true) << "recovery callback not invoked";
    client_.reset();
    const SessionState before = store_->Load(STORE_KEY)[0];
    ASSERT_EQ(Names(before.tools), (std::vector<std::string>{"keep", "old"}));

    server_->tools = json::array({ToolJson("added", "new", newSchema), ToolJson("keep", "after", newSchema)});
    server_->FailAfterCalls("tools/list", ONE_FAILED_LIST_READ, ONE_FAILED_LIST_READ);

    RecoveryLog secondLog;
    auto& client = CreateClient(MakeRecovery(store_), secondLog);
    auto init = client.Initialize().get();
    ASSERT_EQ(secondLog.WaitFor(1), true) << "recovery callback not invoked";
    const auto result = secondLog.Results()[0];
    EXPECT_EQ(result.status, SessionRecoveryStatus::Resumed);
    ExpectNoDiff(result.tools);
    EXPECT_EQ(transport_->Count("ping"), 1);
    EXPECT_EQ(transport_->Count("initialize"), 0);
    EXPECT_EQ(transport_->Count("tools/list"), TOOLS_LIST_CALLS_WHEN_SECOND_PAGE_FAILS);

    const SessionState stored = store_->Load(STORE_KEY)[0];
    ExpectToolsKept(before, stored);
    EXPECT_EQ(stored.sessionId, before.sessionId);

    ASSERT_NE(init, nullptr);
    ExpectSchemaViolation(client, *server_, "keep", json{{"ok", "no"}});
    ExpectSchemaAccepted(client, *server_, "keep", json{{"ok", true}});
    // Page 1 introduced "added" with a different schema. It must not stay cached.
    ExpectSchemaAccepted(client, *server_, "added", json{{"ok", true}});
}

} // namespace
