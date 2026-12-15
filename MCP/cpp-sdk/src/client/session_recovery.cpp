/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "session_recovery.h"

#include <algorithm>
#include <chrono>
#include <stdexcept>
#include <unordered_set>
#include <utility>

#include "mcp_error.h"
#include "mcp_log.h"
#include "shared/common_type.h"

namespace Mcp {

namespace {

constexpr std::chrono::milliseconds WAIT_SLICE{50};

int64_t NowMs()
{
    return std::chrono::duration_cast<std::chrono::milliseconds>(
               std::chrono::system_clock::now().time_since_epoch())
        .count();
}

// Waits for a request while watching the stop flag. Rethrows the request's error.
template <typename T>
std::shared_ptr<T> Await(std::future<std::shared_ptr<T>>& future, const std::atomic<bool>& stopFlag,
                         std::chrono::milliseconds timeout, const char* what)
{
    const auto deadline = std::chrono::steady_clock::now() + timeout;
    while (!stopFlag.load()) {
        const auto now = std::chrono::steady_clock::now();
        if (now >= deadline) {
            throw std::runtime_error(std::string("Timeout while waiting for ") + what);
        }
        const auto remaining = std::chrono::duration_cast<std::chrono::milliseconds>(deadline - now);
        if (future.wait_for(std::min(remaining, WAIT_SLICE)) == std::future_status::ready) {
            return future.get();
        }
    }
    throw std::runtime_error(std::string("Session recovery cancelled while waiting for ") + what);
}

// Logs a failed list request. A cancelled run is rethrown instead.
void ReportListError(const std::atomic<bool>& stopFlag, const char* what, const std::exception& e)
{
    if (stopFlag.load()) {
        throw;
    }
    MCP_LOG(MCP_LOG_LEVEL_WARN, std::string("Cannot read ") + what + " during session recovery: " + e.what());
}

// True when `cursor` was already requested. A missing cursor is the first page.
bool CursorAlreadyRequested(std::unordered_set<std::string>& seen, const std::optional<std::string>& cursor)
{
    if (!cursor.has_value()) {
        return false;
    }
    return !seen.insert(*cursor).second;
}

void LogPagedListStopped(const char* what, const char* why)
{
    MCP_LOG(MCP_LOG_LEVEL_WARN, std::string("Stopped reading ") + what + ": " + why);
}

template <typename Page, typename T>
bool ReadPagedListPages(ClientSession& session, std::vector<T>& out, std::vector<T> Page::*items,
                        std::future<std::shared_ptr<Page>> (ClientSession::*request)(const std::optional<std::string>&),
                        const std::atomic<bool>& stopFlag, std::chrono::milliseconds timeout, const char* what)
{
    std::optional<std::string> cursor;
    std::unordered_set<std::string> seenCursors;
    for (std::size_t pageIndex = 0; pageIndex < MAX_PAGED_LIST_PAGES; ++pageIndex) {
        if (CursorAlreadyRequested(seenCursors, cursor)) {
            LogPagedListStopped(what, "the server repeated a pagination cursor");
            return false;
        }
        auto future = (session.*request)(cursor);
        auto page = Await(future, stopFlag, timeout, what);
        const auto& pageItems = page.get()->*items;
        out.insert(out.end(), pageItems.begin(), pageItems.end());
        if (!page->nextCursor.has_value()) {
            return true;
        }
        cursor = page->nextCursor;
    }
    LogPagedListStopped(what, "pagination exceeded the page limit");
    return false;
}

// Reads every page of a paginated list into `out`. Returns false when a page could not be read,
// when the server repeats a cursor, or when the page limit is reached.
template <typename Page, typename T>
bool ReadPagedList(ClientSession& session, std::vector<T>& out, std::vector<T> Page::*items,
                   std::future<std::shared_ptr<Page>> (ClientSession::*request)(const std::optional<std::string>&),
                   const std::atomic<bool>& stopFlag, std::chrono::milliseconds timeout, const char* what)
{
    out.clear();
    try {
        return ReadPagedListPages(session, out, items, request, stopFlag, timeout, what);
    } catch (const std::exception& e) {
        ReportListError(stopFlag, what, e);
        return false;
    }
}

// Candidates are already the states stored under the caller's key. The same
// server is the same protocol version, server name and server version. A
// different version is a different catalog and must not be reused.
bool IsSameStoredServer(const SessionState& stored, const SessionState& live)
{
    return stored.protocolVersion == live.protocolVersion && stored.serverInfo.name == live.serverInfo.name &&
           stored.serverInfo.version == live.serverInfo.version;
}

const SessionState* FindPreviousServerState(const std::vector<SessionState>& candidates, const SessionState& live)
{
    for (const auto& candidate : candidates) {
        if (IsSameStoredServer(candidate, live)) {
            return &candidate;
        }
    }
    return nullptr;
}

// Marks every request sent while it is alive as a stored-session probe.
class SessionProbeGuard {
public:
    explicit SessionProbeGuard(ClientTransport& transport) : transport_(transport)
    {
        transport_.BeginSessionProbe();
    }

    ~SessionProbeGuard()
    {
        transport_.EndSessionProbe();
    }

    SessionProbeGuard(const SessionProbeGuard&) = delete;
    SessionProbeGuard& operator=(const SessionProbeGuard&) = delete;

private:
    ClientTransport& transport_;
};

// Reads an unpaginated list into `out`. Returns false when it could not be read.
template <typename Page, typename T>
bool ReadList(ClientSession& session, std::vector<T>& out, std::vector<T> Page::*items,
              std::future<std::shared_ptr<Page>> (ClientSession::*request)(), const std::atomic<bool>& stopFlag,
              std::chrono::milliseconds timeout, const char* what)
{
    out.clear();
    try {
        auto future = (session.*request)();
        auto page = Await(future, stopFlag, timeout, what);
        out = page.get()->*items;
        return true;
    } catch (const std::exception& e) {
        ReportListError(stopFlag, what, e);
        return false;
    }
}

} // anonymous namespace

SessionRecovery::SessionRecovery(std::shared_ptr<ClientSession> session, std::shared_ptr<ClientTransport> transport,
                                 SessionRecoveryConfig config, const std::atomic<bool>* stopFlag)
    : session_(std::move(session)), transport_(std::move(transport)), config_(std::move(config)),
      stopFlag_(stopFlag)
{
}

std::vector<SessionState> SessionRecovery::LoadCandidates()
{
    std::vector<SessionState> candidates;
    try {
        candidates = config_.store->Load(config_.key);
    } catch (const std::exception& e) {
        MCP_LOG(MCP_LOG_LEVEL_WARN, std::string("Cannot load session state: ") + e.what());
    }
    std::stable_sort(candidates.begin(), candidates.end(),
                     [](const SessionState& a, const SessionState& b) { return a.savedAtMs > b.savedAtMs; });
    return candidates;
}

std::shared_ptr<InitializeResult> SessionRecovery::TryResume(const SessionState& candidate,
                                                             SessionRecoveryResult& result)
{
    if (std::find(SUPPORTED_PROTOCOL_VERSIONS.begin(), SUPPORTED_PROTOCOL_VERSIONS.end(),
                  candidate.protocolVersion) == SUPPORTED_PROTOCOL_VERSIONS.end()) {
        MCP_LOG(MCP_LOG_LEVEL_INFO,
                "Stored session uses unsupported protocol version " + candidate.protocolVersion);
        return nullptr;
    }
    if (candidate.sessionId.empty()) {
        MCP_LOG(MCP_LOG_LEVEL_INFO, "Stored session cannot be resumed on this transport");
        return nullptr;
    }
    {
        // Ends before the accepted session opens its GET stream or sends later requests.
        [[maybe_unused]] SessionProbeGuard probe(*transport_);
        if (!transport_->SetSessionId(candidate.sessionId, candidate.protocolVersion)) {
            MCP_LOG(MCP_LOG_LEVEL_INFO, "Stored session cannot be resumed on this transport");
            return nullptr;
        }
        if (!ProbeSession()) {
            return nullptr;
        }
    }

    SessionState live = candidate;
    try {
        session_->RestoreSessionCache(live.serverCapabilities, live.tools);
    } catch (const std::exception& e) {
        MCP_LOG(MCP_LOG_LEVEL_WARN, std::string("Cannot restore session cache: ") + e.what());
        session_->ClearSessionCache();
        return nullptr;
    }
    // Open the server-message stream only after the probe is accepted, so a rejected
    // candidate does not leave a GET stream receiving messages.
    transport_->OpenServerMessageStream();
    result.status = SessionRecoveryStatus::Resumed;
    RefreshLists(live, &candidate, result);
    Save(live);
    MCP_LOG(MCP_LOG_LEVEL_INFO, "Resumed session " + live.sessionId);
    return std::make_shared<InitializeResult>(live.protocolVersion, live.serverCapabilities, live.serverInfo,
                                              live.instructions);
}

std::shared_ptr<InitializeResult> SessionRecovery::Reinitialize(const std::vector<SessionState>& candidates,
                                                                SessionRecoveryResult& result)
{
    // No stored session could be resumed: start from a fresh handshake.
    transport_->SetSessionId("", "");
    session_->ClearSessionCache();
    auto future = session_->Initialize();
    auto init = Await(future, *stopFlag_, config_.requestTimeout, "initialize");

    SessionState live;
    live.protocolVersion = init->protocolVersion;
    live.serverCapabilities = init->capabilities;
    live.serverInfo = init->serverInfo;
    live.instructions = init->instructions;
    live.sessionId = transport_->GetSessionId();

    // Name alone is not identity. Another instance or version must not donate its catalog.
    const SessionState* previous = FindPreviousServerState(candidates, live);
    result.status = SessionRecoveryStatus::Reinitialized;
    RefreshLists(live, previous, result);
    Save(live);
    return init;
}

std::shared_ptr<InitializeResult> SessionRecovery::Run(SessionRecoveryResult& result)
{
    const auto candidates = LoadCandidates();
    for (const auto& candidate : candidates) {
        if (stopFlag_->load()) {
            throw std::runtime_error("Session recovery cancelled");
        }
        auto resumed = TryResume(candidate, result);
        if (resumed) {
            return resumed;
        }
    }
    return Reinitialize(candidates, result);
}

bool SessionRecovery::ProbeSession()
{
    auto future = session_->SendPing();
    try {
        Await(future, *stopFlag_, config_.requestTimeout, "ping");
        return true;
    } catch (const std::exception& e) {
        if (stopFlag_->load()) {
            throw;
        }
        MCP_LOG(MCP_LOG_LEVEL_INFO, std::string("Server did not accept the stored session: ") + e.what());
        return false;
    }
}

void SessionRecovery::RefreshLists(SessionState& state, const SessionState* previous, SessionRecoveryResult& result)
{
    RefreshedLists fresh = ReadAdvertisedLists(state.serverCapabilities);
    if (previous != nullptr) {
        DiffRefreshedLists(*previous, fresh, result);
    }
    SeedFailedLists(state, previous, fresh);
    ApplyRefreshedLists(state, fresh);
}

void SessionRecovery::SeedFailedLists(SessionState& state, const SessionState* previous, const RefreshedLists& fresh)
{
    if (previous == nullptr) {
        return;
    }
    const ServerCapabilities& caps = state.serverCapabilities;
    if (caps.tools.has_value() && !fresh.toolsRead) {
        state.tools = previous->tools;
    }
    if (caps.resources.has_value() && !fresh.resourcesRead) {
        state.resources = previous->resources;
    }
    if (caps.resources.has_value() && !fresh.templatesRead) {
        state.resourceTemplates = previous->resourceTemplates;
    }
    if (caps.prompts.has_value() && !fresh.promptsRead) {
        state.prompts = previous->prompts;
    }
}

SessionRecovery::RefreshedLists SessionRecovery::ReadAdvertisedLists(const ServerCapabilities& caps)
{
    const auto timeout = config_.requestTimeout;
    const auto& stopFlag = *stopFlag_;
    RefreshedLists fresh;
    if (caps.tools.has_value()) {
        fresh.toolsRead = ReadPagedList(*session_, fresh.lists.tools, &ListToolsResult::tools,
                                        &ClientSession::ListTools, stopFlag, timeout, "tools/list");
    }
    if (caps.resources.has_value()) {
        fresh.resourcesRead = ReadPagedList(*session_, fresh.lists.resources, &ListResourcesResult::resources,
                                            &ClientSession::ListResources, stopFlag, timeout, "resources/list");
        fresh.templatesRead =
            ReadList(*session_, fresh.lists.resourceTemplates, &ListResourceTemplatesResult::resourceTemplates,
                     &ClientSession::ListResourcesTemplates, stopFlag, timeout, "resources/templates/list");
    }
    if (caps.prompts.has_value()) {
        fresh.promptsRead = ReadList(*session_, fresh.lists.prompts, &ListPromptsResult::prompts,
                                     &ClientSession::ListPrompts, stopFlag, timeout, "prompts/list");
    }
    return fresh;
}

void SessionRecovery::DiffRefreshedLists(const SessionState& previous, const RefreshedLists& fresh,
                                         SessionRecoveryResult& result)
{
    // Lists that were not re-read cannot have a meaningful diff: compare them with themselves.
    SessionState compared = fresh.lists;
    if (!fresh.toolsRead) {
        compared.tools = previous.tools;
    }
    if (!fresh.resourcesRead) {
        compared.resources = previous.resources;
    }
    if (!fresh.templatesRead) {
        compared.resourceTemplates = previous.resourceTemplates;
    }
    if (!fresh.promptsRead) {
        compared.prompts = previous.prompts;
    }
    DiffSessionState(previous, compared, result);
}

void SessionRecovery::ApplyRefreshedLists(SessionState& state, RefreshedLists& fresh)
{
    if (fresh.toolsRead) {
        state.tools = std::move(fresh.lists.tools);
    }
    // ListTools caches schemas after every successful page. Realign on both
    // a full read and a mid-list failure so the cache matches the list we kept.
    session_->RestoreSessionCache(state.serverCapabilities, state.tools);
    if (fresh.resourcesRead) {
        state.resources = std::move(fresh.lists.resources);
    }
    if (fresh.templatesRead) {
        state.resourceTemplates = std::move(fresh.lists.resourceTemplates);
    }
    if (fresh.promptsRead) {
        state.prompts = std::move(fresh.lists.prompts);
    }
}

void SessionRecovery::Save(SessionState& state)
{
    state.savedAtMs = NowMs();
    try {
        config_.store->Save(config_.key, state);
    } catch (const std::exception& e) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, std::string("Cannot save session state: ") + e.what());
    }
}

} // namespace Mcp
