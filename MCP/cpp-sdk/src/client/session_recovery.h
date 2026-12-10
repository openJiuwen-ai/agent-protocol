/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#ifndef MCP_SESSION_RECOVERY_INCLUDE_H_
#define MCP_SESSION_RECOVERY_INCLUDE_H_

#include <atomic>
#include <cstddef>
#include <memory>
#include <string>
#include <vector>

#include "client_session.h"
#include "mcp_session.h"
#include "transport/transport.h"

namespace Mcp {

// ReadPagedList stops after this many pages. A server that repeats a cursor or never
// ends the list is treated as a failed read, and the previous list is kept.
constexpr std::size_t MAX_PAGED_LIST_PAGES = 1000;

/**
 * @brief Resume a stored session, or run the full initialize handshake when that is not possible.
 *
 * Either way the lists are refreshed against the server, the diff against the
 * stored state is reported and the new state is written to the store.
 *
 * McpClientImplement runs at most one recovery at a time on its worker thread,
 * so an instance is never used from two threads.
 */
class SessionRecovery {
public:
    // stopFlag is polled while waiting on the server; when it is set the run throws.
    SessionRecovery(std::shared_ptr<ClientSession> session, std::shared_ptr<ClientTransport> transport,
                    SessionRecoveryConfig config, const std::atomic<bool>* stopFlag);
    ~SessionRecovery() = default;

    /**
     * @brief Run the recovery.
     * @param result Receives the status and the list diffs.
     * @return The InitializeResult of the live session.
     * @throw Mcp::MCPError or std::runtime_error when the server cannot be reached,
     *        or std::runtime_error when the run is cancelled.
     */
    std::shared_ptr<InitializeResult> Run(SessionRecoveryResult& result);

private:
    // Loads stored candidates, newest first. An unreadable store yields an empty list.
    std::vector<SessionState> LoadCandidates();

    // Tries to resume `candidate`. Returns the live InitializeResult, or nullptr to try the next one.
    std::shared_ptr<InitializeResult> TryResume(const SessionState& candidate, SessionRecoveryResult& result);

    // Full initialize handshake, then refresh lists against a previous state of the same
    // server if any. Same server means the same store key plus protocol version,
    // serverInfo.name and serverInfo.version. A mismatch leaves the diff empty.
    std::shared_ptr<InitializeResult> Reinitialize(const std::vector<SessionState>& candidates,
                                                   SessionRecoveryResult& result);

    // Sends a ping on the stored session identifier. False when the server does not accept it.
    bool ProbeSession();

    // Re-reads every list the server advertises into `state`. Lists that are not advertised
    // or cannot be read keep what `state` holds. A failed read of an advertised list is
    // seeded from `previous` when there is one, so an empty live state is not what gets
    // stored. The session cache of output schemas is always realigned to the tools list
    // kept in `state`, including when a paged tools/list fails after earlier pages already
    // wrote the cache. The changes relative to `previous`, if any, are written to `result`.
    void RefreshLists(SessionState& state, const SessionState* previous, SessionRecoveryResult& result);

    // Lists re-read from the server. Only a list whose flag is set replaces the one already
    // held; a list that is not advertised or could not be read keeps the old value.
    struct RefreshedLists {
        SessionState lists;
        bool toolsRead{false};
        bool resourcesRead{false};
        bool templatesRead{false};
        bool promptsRead{false};
    };

    // Copies each advertised list that could not be read from `previous` into `state`.
    // No previous state leaves `state` unchanged.
    void SeedFailedLists(SessionState& state, const SessionState* previous, const RefreshedLists& fresh);

    // Reads every list `caps` advertises. A failed read leaves its flag false.
    RefreshedLists ReadAdvertisedLists(const ServerCapabilities& caps);

    // How `fresh` differs from `previous`. A list that was not re-read compares with itself.
    void DiffRefreshedLists(const SessionState& previous, const RefreshedLists& fresh,
                            SessionRecoveryResult& result);

    // Writes each list that was read into `state`. The session schema cache is realigned
    // to the tools list kept in `state`, whether the read succeeded or failed mid-page.
    void ApplyRefreshedLists(SessionState& state, RefreshedLists& fresh);

    // Stores `state` under the configured key; a failing store is logged, not propagated.
    void Save(SessionState& state);

    std::shared_ptr<ClientSession> session_;
    std::shared_ptr<ClientTransport> transport_;
    SessionRecoveryConfig config_;
    const std::atomic<bool>* stopFlag_;
};

} // namespace Mcp

#endif // MCP_SESSION_RECOVERY_INCLUDE_H_
