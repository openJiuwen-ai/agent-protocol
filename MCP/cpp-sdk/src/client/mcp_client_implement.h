/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
 */

#ifndef MCP_CLIENT_IMPLEMENT_INCLUDE_H_
#define MCP_CLIENT_IMPLEMENT_INCLUDE_H_

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <future>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <thread>

#include "client_session.h"
#include "mcp_client.h"
#include "mcp_type.h"
#include "session_recovery.h"
#include "shared/common_type.h"

namespace Mcp {

class McpClientImplement : public McpClient {
public:
    explicit McpClientImplement(const ClientConfig config, std::shared_ptr<ClientTransport> transport);
    ~McpClientImplement() override;

    std::future<std::shared_ptr<InitializeResult>> Initialize() override;

    std::future<std::shared_ptr<ListToolsResult>> ListTools(
        const std::optional<std::string>& cursor = std::nullopt) override;
    std::future<std::shared_ptr<CallToolResult>> CallTool(const std::string& name,
                                                          const std::optional<std::string>& arguments = std::nullopt,
                                                          int timeout = 0,
                                                          std::optional<McpClient::ProgressCallback> progressCallback
                                                              = std::nullopt) override;

    std::future<std::shared_ptr<ListResourcesResult>> ListResources(
        const std::optional<std::string>& cursor = std::nullopt) override;
    std::future<std::shared_ptr<ReadResourceResult>> ReadResource(const std::string& uri) override;
    std::future<std::shared_ptr<EmptyResult>> SubscribeResource(const std::string& uri) override;
    std::future<std::shared_ptr<EmptyResult>> UnsubscribeResource(const std::string& uri) override;
    std::future<std::shared_ptr<EmptyResult>> SetLoggingLevel(const LoggingLevel level) override;
    std::future<std::shared_ptr<ListResourceTemplatesResult>> ListResourcesTemplates() override;

    std::future<std::shared_ptr<ListPromptsResult>> ListPrompts() override;
    std::future<std::shared_ptr<GetPromptResult>> GetPrompt(
        const std::string& name, const std::optional<std::string>& arguments = std::nullopt) override;

    void SendRootsListChanged() override;
    std::future<std::shared_ptr<EmptyResult>> SendPing() override;
    void CloseGracefully() override;

    void SetClientCapabilities(const ClientCapabilities& caps);

    ServerCapabilities GetServerCapabilities() override;

    std::future<void> SendProgressNotification(ProgressToken progressToken, double progress,
                                               std::optional<double> total = std::nullopt,
                                               std::optional<std::string> message = std::nullopt) override;

    std::future<std::shared_ptr<CompleteResult>> Complete(
        const CompleteReference& ref, const CompletionArgument& argument,
        const std::optional<CompletionContext>& context = std::nullopt) override;

    void SetListRootsCallback(ListRootsCallback cb) override;

    void SetElicitCallback(ElicitCallback cb) override;

    void SetElicitUrlCallback(ElicitUrlCallback cb) override;

    void SetLoggingCallback(LoggingCallback cb) override;

    void SetSamplingCreateMessageCallback(SamplingCreateMessageCallback cb,
        SamplingCapability capability = SamplingCapability{}) override;

    void SetSessionRecovery(const SessionRecoveryConfig& config) override;

    void SetSessionRecoveryCallback(SessionRecoveryCallback cb) override;
private:
    void CheckInitialized();

    // Called by the session when the transport loses the connection.
    void OnSessionDisconnected(const std::string& reason);

    // Runs the initial recovery on the worker thread and returns the future Initialize() hands out.
    std::future<std::shared_ptr<InitializeResult>> StartInitialRecovery();

    // Starts the reconnect loop on the worker thread. Callers hold recoveryMutex_.
    void StartReconnect();

    // Body of the worker thread: the initial recovery, or reconnect attempts when `reconnect`.
    void RecoveryWorker(bool reconnect, std::shared_ptr<std::promise<std::shared_ptr<InitializeResult>>> promise);

    // First-session recovery on the worker: RunRecovery, report, and complete `promise`.
    void RunInitialRecoveryOnWorker(const SessionRecoveryCallback& callback,
        const std::shared_ptr<std::promise<std::shared_ptr<InitializeResult>>>& promise);

    // Reconnect loop on the worker: Connect + RunRecovery until success or attempts are exhausted.
    void RunReconnectOnWorker(const SessionRecoveryCallback& callback);

    // Runs one recovery. Throws when the server cannot be reached or the run is cancelled.
    std::shared_ptr<InitializeResult> RunRecovery(SessionRecoveryResult& result);

    // Invokes the callback with `result` while recoveryRunning_ is still true, so a disconnect
    // from the I/O thread does not join this worker. A throwing callback is logged, not
    // propagated. The callback must not block waiting for a client request.
    void ReportRecovery(const SessionRecoveryCallback& callback, const SessionRecoveryResult& result);

    // Waits for `interval`, or less when the worker is asked to stop. False when asked to stop.
    bool WaitForReconnectInterval(std::chrono::milliseconds interval);

    // Asks the worker to stop and joins it.
    void StopRecoveryWorker();

    std::shared_ptr<ClientSession> session_;
    std::shared_ptr<ClientTransport> transport_;

    // Configuration
    ClientConfig config_;
    std::atomic<bool> initialized_{false};
    // True only while the first recovery (the one Initialize() waits for) is still running.
    // Set before initialized_ when a store is configured, and cleared after RunRecovery
    // returns, before the recovery callback. Not the same as recoveryRunning_: that flag
    // also covers automatic reconnect and stays set across the callback.
    std::atomic<bool> initialRecoveryInProgress_{false};

    // Allows SetListRootsCallback() to be called before Initialize() creates session_.
    // Once session_ is created, this callback is applied to the session and cleared.
    std::optional<ListRootsCallback> listRootsCallback_{std::nullopt};

    // Allows SetSamplingCreateMessageCallback() to be called before Initialize() creates session_.
    // Once session_ is created, this callback is applied to the session and cleared.
    struct PreInitSamplingHandler {
        SamplingCreateMessageCallback cb;
        SamplingCapability capability;
    };
    std::optional<PreInitSamplingHandler> samplingCreateMessageHandler_{std::nullopt};

    SessionRecoveryConfig recovery_;
    SessionRecoveryCallback recoveryCallback_{nullptr};

    // Guards recoveryThread_, recoveryCallback_ and the worker start/stop transitions.
    // The worker itself only takes it to wait on recoveryCv_.
    std::mutex recoveryMutex_;
    std::condition_variable recoveryCv_;
    std::thread recoveryThread_;
    std::atomic<bool> recoveryRunning_{false};
    std::atomic<bool> recoveryStop_{false};
};

} // namespace Mcp

#endif // MCP_CLIENT_IMPLEMENT_INCLUDE_H_
