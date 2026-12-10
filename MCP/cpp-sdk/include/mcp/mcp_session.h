/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#ifndef MCP_SESSION_INCLUDE_H_
#define MCP_SESSION_INCLUDE_H_

#include <chrono>
#include <cstdint>
#include <memory>
#include <optional>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

#include "mcp_type.h"

namespace Mcp {

// Incremented whenever the serialized layout of SessionState changes incompatibly.
constexpr int SESSION_STATE_FORMAT_VERSION = 1;

/**
 * @brief What the client learned from a server during one session.
 *
 * Plain data so that a SessionStore can serialize it. The lists hold the items
 * exactly as the server last returned them.
 */
struct SessionState {
    // From the InitializeResult of the handshake.
    std::string protocolVersion;
    ServerCapabilities serverCapabilities;
    Implementation serverInfo;
    std::optional<std::string> instructions;

    // Session identifier issued by the server (Mcp-Session-Id for Streamable HTTP).
    // Empty for transports that have none, such as stdio.
    std::string sessionId;

    std::vector<Tool> tools;
    std::vector<ResourceInfo> resources;
    std::vector<ResourceTemplate> resourceTemplates;
    std::vector<PromptInfo> prompts;

    // Wall-clock time of the last save, in milliseconds since the epoch.
    int64_t savedAtMs{0};
};

// JSON conversion for SessionState; the layout is shared by every SessionStore implementation.
void to_json(nlohmann::json& j, const SessionState& state);
void from_json(const nlohmann::json& j, SessionState& state);

/**
 * @brief Persistence backend for SessionState.
 *
 * Implement this to store session state in Redis, a database, etc. The client
 * calls Load() when (re)connecting and Save() after every successful synchronization.
 */
class SessionStore {
public:
    virtual ~SessionStore() = default;

    /**
     * @brief Read the states stored under @p key, most recent first.
     * @return Candidate states; empty when nothing usable is stored.
     */
    virtual std::vector<SessionState> Load(const std::string& key) = 0;

    /**
     * @brief Store @p state under @p key, replacing what was stored there before.
     * @throw std::runtime_error or any other exception when the state cannot be written;
     *        the client logs it and keeps the session running.
     */
    virtual void Save(const std::string& key, const SessionState& state) = 0;
};

/**
 * @brief SessionStore that keeps one JSON file per key: <dir>/<encoded-key>.json
 *
 * Letters, digits, '-', '_' and '.' in @p key are kept; every other character is
 * percent-encoded so distinct keys cannot share a file. A name that would exceed
 * NAME_MAX once the temporary suffix is included is stored as a truncated prefix
 * plus a 128-bit FNV-1a of the whole key. The file is written to a unique temporary
 * name first (created 0600, exclusive), fsync'd, closed, and then replaced with
 * rename(2), which atomically replaces an existing file in the same directory.
 * A failed replace deletes the temporary file and throws; the previous file is
 * left in place. A reader never sees a half-written state. After a successful
 * Save the file contents and the directory entry have been fsync'd
 * (F_FULLFSYNC on macOS), so a crash or power loss cannot leave a truncated
 * JSON file in place of a complete one.
 * The store directory is tightened to 0700. The file is plain text, including the
 * stored session identifier.
 */
class FileSessionStore : public SessionStore {
public:
    /**
     * @param dir Directory for the state files; created on first save.
     * @throw std::invalid_argument If @p dir is empty.
     */
    explicit FileSessionStore(std::string dir);
    ~FileSessionStore() override = default;

    std::vector<SessionState> Load(const std::string& key) override;
    void Save(const std::string& key, const SessionState& state) override;

private:
    std::string PathFor(const std::string& key) const;

    std::string dir_;
};

/**
 * @brief Toggles and limits for session recovery.
 *
 * With a store configured, Initialize() first tries to resume the session stored
 * under @p key and performs the regular handshake only when the server no longer
 * accepts it; in both cases the resulting state is written back to the store.
 * After a transport disconnect the client reconnects on its own.
 */
struct SessionRecoveryConfig {
    // null disables persistence and automatic reconnect: the client behaves as before.
    std::shared_ptr<SessionStore> store{nullptr};

    // Identifies the server connection inside the store (for example the endpoint URL).
    // An empty key is treated as "default".
    std::string key;

    bool autoReconnect{true};

    // Attempts after a disconnect before the client gives up and reports Failed.
    // 0 means do not retry after a disconnect. Default is 3.
    uint32_t maxReconnectAttempts{3};

    // Wait between two reconnect attempts.
    std::chrono::milliseconds reconnectInterval{std::chrono::milliseconds(1000)};

    // Upper bound for waiting on each request issued by the recovery flow
    // (resume probe, initialize, list calls).
    std::chrono::milliseconds requestTimeout{std::chrono::milliseconds(DEFAULT_TIMEOUT)};
};

// Changes between the stored list and the list the server returned after (re)connecting.
struct SessionListDiff {
    std::vector<std::string> added;
    std::vector<std::string> removed;
    std::vector<std::string> changed;
};

enum class SessionRecoveryStatus {
    Resumed = 0,       // stored session resumed, lists re-synchronized
    Reinitialized = 1, // full initialize handshake done, lists read from scratch
    Failed = 2         // giving up after a disconnect; only set for automatic reconnects
};

/**
 * @brief Outcome of one recovery run.
 *
 * Tools and prompts are identified by name, resources and resource templates by URI.
 * The diffs compare against the state that was stored before the run; they are
 * empty when nothing was stored.
 */
struct SessionRecoveryResult {
    SessionRecoveryStatus status{SessionRecoveryStatus::Reinitialized};
    SessionListDiff tools;
    SessionListDiff resources;
    SessionListDiff resourceTemplates;
    SessionListDiff prompts;

    // Error of the last attempt when status is Failed.
    std::string error;
};

// Fills the list diffs in @p result with the changes from @p before to @p after.
// Items are matched by name (tools, prompts) or URI (resources, resource templates);
// an item present on both sides but serialized differently counts as changed.
void DiffSessionState(const SessionState& before, const SessionState& after, SessionRecoveryResult& result);

} // namespace Mcp

#endif // MCP_SESSION_INCLUDE_H_
