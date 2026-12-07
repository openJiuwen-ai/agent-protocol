/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
 */
#include "mcp_client_implement.h"

#include "mcp_log.h"

namespace Mcp {

McpClientImplement::McpClientImplement(const ClientConfig config, std::shared_ptr<ClientTransport> transport)
    : transport_(std::move(transport)), config_(config)
{
}

McpClientImplement::~McpClientImplement()
{
    // The worker uses transport_ and session_; stop it before they go away.
    StopRecoveryWorker();
    if (transport_) {
        transport_->Terminate();
        transport_.reset();
    }
    if (session_) {
        session_.reset();
    }
}

void McpClientImplement::CheckInitialized()
{
    if (initialRecoveryInProgress_.load()) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "client is recovering.");
        throw std::runtime_error("client is recovering.");
    }
    if (!initialized_) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "client is not initialized.");
        throw std::runtime_error("client is not initialized.");
    }
}

std::future<std::shared_ptr<InitializeResult>> McpClientImplement::Initialize()
{
    if (initialized_) {
        throw std::runtime_error("client is initialized.");
    }
    if (transport_ == nullptr) {
        // CloseGracefully() released the transport; this client cannot be initialized again.
        throw std::runtime_error("client transport is closed.");
    }
    transport_->Connect();
    // A retry after a failed initial recovery keeps the session created by the first attempt,
    // together with the callbacks already applied to it.
    if (session_ == nullptr) {
        session_ = std::make_shared<ClientSession>(transport_, config_);
        if (session_ == nullptr) {
            throw std::runtime_error("Failed to create session layer.");
        }

        // Apply any pre-configured roots/list callback before the Initialize request is built,
        // so the client advertises the `roots` capability correctly.
        if (listRootsCallback_.has_value()) {
            session_->SetListRootsCallback(std::move(*listRootsCallback_));
            listRootsCallback_.reset();
        }

        // Apply any pre-configured sampling/createMessage callback before the Initialize request is built,
        // so the client advertises the `sampling` capability correctly.
        if (samplingCreateMessageHandler_.has_value()) {
            session_->SetSamplingCreateMessageCallback(std::move(samplingCreateMessageHandler_->cb),
                samplingCreateMessageHandler_->capability);
            samplingCreateMessageHandler_.reset();
        }
    }

    session_->SetDisconnectedCallback([this](const std::string& reason) { OnSessionDisconnected(reason); });

    if (recovery_.store != nullptr) {
        // Set before initialized_ and before the worker starts, so no request observes
        // a half-recovered session.
        initialRecoveryInProgress_.store(true);
        initialized_ = true;
        return StartInitialRecovery();
    }
    initialized_ = true;
    return session_->Initialize();
}

std::future<std::shared_ptr<ListToolsResult>> McpClientImplement::ListTools(
    const std::optional<std::string>& cursor)
{
    CheckInitialized();
    if (cursor.has_value()) {
        return session_->ListTools(cursor);
    }
    return session_->ListTools();
}

std::future<std::shared_ptr<CallToolResult>> McpClientImplement::CallTool(const std::string& name,
                                                                          const std::optional<std::string>& arguments,
                                                                          int timeout,
                                                                          std::optional<McpClient::ProgressCallback>
                                                                              progressCallback)
{
    CheckInitialized();
    std::optional<ProgressCallback> internalCb;
    if (progressCallback.has_value()) {
        internalCb = std::move(*progressCallback);
    }
    return session_->CallTool(name, arguments, timeout, internalCb);
}

std::future<std::shared_ptr<ListResourcesResult>> McpClientImplement::ListResources(
    const std::optional<std::string>& cursor)
{
    CheckInitialized();
    if (cursor.has_value()) {
        return session_->ListResources(cursor);
    }
    return session_->ListResources();
}

std::future<std::shared_ptr<ReadResourceResult>> McpClientImplement::ReadResource(const std::string& uri)
{
    CheckInitialized();
    return session_->ReadResource(uri);
}

std::future<std::shared_ptr<EmptyResult>> McpClientImplement::SubscribeResource(const std::string& uri)
{
    CheckInitialized();
    return session_->SubscribeResource(uri);
}

std::future<std::shared_ptr<EmptyResult>> McpClientImplement::UnsubscribeResource(const std::string& uri)
{
    CheckInitialized();
    return session_->UnsubscribeResource(uri);
}

std::future<std::shared_ptr<EmptyResult>> McpClientImplement::SetLoggingLevel(const LoggingLevel level)
{
    CheckInitialized();
    return session_->SetLoggingLevel(level);
}

std::future<std::shared_ptr<ListResourceTemplatesResult>> McpClientImplement::ListResourcesTemplates()
{
    CheckInitialized();
    return session_->ListResourcesTemplates();
}

std::future<std::shared_ptr<ListPromptsResult>> McpClientImplement::ListPrompts()
{
    CheckInitialized();
    return session_->ListPrompts();
}

std::future<std::shared_ptr<GetPromptResult>> McpClientImplement::GetPrompt(const std::string& name,
                                                                            const std::optional<std::string>& arguments)
{
    CheckInitialized();
    // Convert string to JsonValue for internal session usage
    std::optional<JsonValue> argsJson = std::nullopt;
    if (arguments.has_value()) {
        argsJson = JsonValue::parse(arguments.value());
    }
    return session_->GetPrompt(name, argsJson);
}

void McpClientImplement::SendRootsListChanged()
{
    CheckInitialized();
    session_->SendRootsListChanged();
}

std::future<std::shared_ptr<EmptyResult>> McpClientImplement::SendPing()
{
    CheckInitialized();
    return session_->SendPing();
}

void McpClientImplement::CloseGracefully()
{
    if (!initialized_) {
        return;
    }
    // The worker uses transport_ and session_; stop it before they are torn down.
    StopRecoveryWorker();
    try {
        // First terminate session, then transport to avoid callbacks to destroyed session
        if (transport_) {
            transport_->TerminateSession();
            transport_->Terminate();
            transport_.reset();
        }
        if (session_) {
            session_.reset();
        }
        initialized_ = false;
        initialRecoveryInProgress_.store(false);
        MCP_LOG(MCP_LOG_LEVEL_INFO, "Client closed gracefully.");
    } catch (const std::exception& e) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, std::string("CloseGracefully failed: ") + e.what());
        transport_.reset();
        session_.reset();
        initialized_ = false;
        initialRecoveryInProgress_.store(false);
    } catch (...) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "CloseGracefully failed: unknown exception");
        transport_.reset();
        session_.reset();
        initialized_ = false;
        initialRecoveryInProgress_.store(false);
    }
}

void McpClientImplement::SetClientCapabilities(const ClientCapabilities& caps)
{
    CheckInitialized();
    (void)caps;
}

ServerCapabilities McpClientImplement::GetServerCapabilities()
{
    CheckInitialized();
    if (session_ == nullptr) {
        throw std::runtime_error("client session is not created.");
    }
    return session_->GetServerCapabilities();
}

std::future<void> McpClientImplement::SendProgressNotification(ProgressToken progressToken, double progress,
                                                               std::optional<double> total,
                                                               std::optional<std::string> message)
{
    CheckInitialized();
    session_->SendProgressNotification(std::move(progressToken), progress, total, message);
    std::promise<void> promise;
    promise.set_value();
    return promise.get_future();
}

std::future<std::shared_ptr<CompleteResult>> McpClientImplement::Complete(
    const CompleteReference& ref, const CompletionArgument& argument,
    const std::optional<CompletionContext>& context)
{
    CheckInitialized();
    return session_->Complete(ref, argument, context);
}

void McpClientImplement::SetListRootsCallback(ListRootsCallback cb)
{
    if (session_) {
        session_->SetListRootsCallback(std::move(cb));
        return;
    }
    listRootsCallback_ = std::move(cb);
}

void McpClientImplement::SetLoggingCallback(LoggingCallback cb)
{
    session_->SetLoggingCallback(std::move(cb));
}

void McpClientImplement::SetElicitCallback(ElicitCallback cb)
{
    session_->SetElicitCallback(std::move(cb));
}

void McpClientImplement::SetElicitUrlCallback(ElicitUrlCallback cb)
{
    session_->SetElicitUrlCallback(std::move(cb));
}

void McpClientImplement::SetSamplingCreateMessageCallback(SamplingCreateMessageCallback cb,
    SamplingCapability capability)
{
    if (session_) {
        session_->SetSamplingCreateMessageCallback(std::move(cb), capability);
        return;
    }
    samplingCreateMessageHandler_ = PreInitSamplingHandler{std::move(cb), capability};
}

void McpClientImplement::SetSessionRecovery(const SessionRecoveryConfig& config)
{
    if (initialized_) {
        throw std::runtime_error("client is initialized.");
    }
    recovery_ = config;
    if (recovery_.key.empty()) {
        recovery_.key = "default";
    }
}

void McpClientImplement::SetSessionRecoveryCallback(SessionRecoveryCallback cb)
{
    std::lock_guard<std::mutex> lock(recoveryMutex_);
    recoveryCallback_ = std::move(cb);
}

void McpClientImplement::OnSessionDisconnected(const std::string& reason)
{
    MCP_LOG(MCP_LOG_LEVEL_INFO, "Client transport disconnected: " + reason);
    if (!initialized_.load() || recovery_.store == nullptr || !recovery_.autoReconnect) {
        return;
    }

    std::thread previous;
    {
        std::lock_guard<std::mutex> lock(recoveryMutex_);
        // A recovery is already under way, or the client is closing: it handles the disconnect itself.
        if (recoveryRunning_.load() || recoveryStop_.load()) {
            return;
        }
        // Claim the slot before dropping the lock so a second disconnect cannot start
        // another worker while this one joins the previous thread.
        recoveryRunning_ = true;
        if (recoveryThread_.joinable()) {
            previous = std::move(recoveryThread_);
        }
    }

    // Join without recoveryMutex_: the previous worker may be inside ReportRecovery, and
    // that callback takes the same mutex (SetSessionRecoveryCallback / CloseGracefully).
    if (previous.joinable()) {
        if (previous.get_id() == std::this_thread::get_id()) {
            previous.detach();
        } else {
            previous.join();
        }
    }

    std::lock_guard<std::mutex> lock(recoveryMutex_);
    if (recoveryStop_.load()) {
        recoveryRunning_ = false;
        return;
    }
    StartReconnect();
}

std::future<std::shared_ptr<InitializeResult>> McpClientImplement::StartInitialRecovery()
{
    auto promise = std::make_shared<std::promise<std::shared_ptr<InitializeResult>>>();
    auto future = promise->get_future();
    std::thread previous;
    {
        std::lock_guard<std::mutex> lock(recoveryMutex_);
        // A retry after a failed initial recovery: that worker has finished, but its thread
        // object is still joinable and must be joined before it is replaced.
        if (recoveryThread_.joinable()) {
            previous = std::move(recoveryThread_);
        }
    }
    if (previous.joinable()) {
        previous.join();
    }
    std::lock_guard<std::mutex> lock(recoveryMutex_);
    recoveryStop_ = false;
    recoveryRunning_ = true;
    recoveryThread_ = std::thread([this, promise]() { RecoveryWorker(false, promise); });
    return future;
}

void McpClientImplement::StartReconnect()
{
    recoveryStop_ = false;
    recoveryRunning_ = true;
    recoveryThread_ = std::thread([this]() { RecoveryWorker(true, nullptr); });
}

void McpClientImplement::RecoveryWorker(
    bool reconnect, std::shared_ptr<std::promise<std::shared_ptr<InitializeResult>>> promise)
{
    // Copied once per run: the callback may be re-registered from the user thread meanwhile.
    SessionRecoveryCallback callback;
    {
        std::lock_guard<std::mutex> lock(recoveryMutex_);
        callback = recoveryCallback_;
    }

    if (!reconnect) {
        RunInitialRecoveryOnWorker(callback, promise);
        return;
    }
    RunReconnectOnWorker(callback);
}

void McpClientImplement::RunInitialRecoveryOnWorker(
    const SessionRecoveryCallback& callback,
    const std::shared_ptr<std::promise<std::shared_ptr<InitializeResult>>>& promise)
{
    std::shared_ptr<InitializeResult> init;
    SessionRecoveryResult result;
    try {
        init = RunRecovery(result);
    } catch (...) {
        recoveryRunning_ = false;
        // Roll back so the caller can call Initialize() again once the server is reachable.
        // Drop initialized_ first so a request cannot pass while the flag is already clear.
        initialized_ = false;
        initialRecoveryInProgress_.store(false);
        promise->set_exception(std::current_exception());
        return;
    }
    // The session is usable now. Clear the gate before the callback so the callback
    // itself may call the client. recoveryRunning_ stays set across that callback so a
    // disconnect on the I/O thread takes the early-return path instead of joining this
    // worker. The caller is woken last, so the result it reads after Initialize() is
    // already there.
    initialRecoveryInProgress_.store(false);
    ReportRecovery(callback, result);
    recoveryRunning_ = false;
    promise->set_value(init);
}

void McpClientImplement::RunReconnectOnWorker(const SessionRecoveryCallback& callback)
{
    SessionRecoveryResult result;
    std::string lastError;
    const uint32_t attempts = recovery_.maxReconnectAttempts;
    for (uint32_t attempt = 1; attempt <= attempts; ++attempt) {
        if (!WaitForReconnectInterval(recovery_.reconnectInterval)) {
            break;
        }
        result = SessionRecoveryResult{};
        try {
            transport_->Connect();
            RunRecovery(result);
            ReportRecovery(callback, result);
            recoveryRunning_ = false;
            return;
        } catch (const std::exception& e) {
            lastError = e.what();
        } catch (...) {
            lastError = "unknown exception";
        }
        MCP_LOG(MCP_LOG_LEVEL_WARN, "Reconnect attempt " + std::to_string(attempt) + " of " + std::to_string(attempts) +
            " failed: " + lastError);
    }

    if (!recoveryStop_.load()) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "Giving up reconnecting after " + std::to_string(attempts) + " attempts");
        result = SessionRecoveryResult{};
        result.status = SessionRecoveryStatus::Failed;
        result.error = lastError;
        ReportRecovery(callback, result);
    }
    recoveryRunning_ = false;
}

void McpClientImplement::ReportRecovery(const SessionRecoveryCallback& callback, const SessionRecoveryResult& result)
{
    try {
        if (callback) {
            callback(result);
        }
    } catch (const std::exception& e) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, std::string("Session recovery callback failed: ") + e.what());
    } catch (...) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "Session recovery callback failed: unknown exception");
    }
}

std::shared_ptr<InitializeResult> McpClientImplement::RunRecovery(SessionRecoveryResult& result)
{
    SessionRecovery recovery(session_, transport_, recovery_, &recoveryStop_);
    return recovery.Run(result);
}

bool McpClientImplement::WaitForReconnectInterval(std::chrono::milliseconds interval)
{
    std::unique_lock<std::mutex> lock(recoveryMutex_);
    recoveryCv_.wait_for(lock, interval, [this]() { return recoveryStop_.load(); });
    return !recoveryStop_.load();
}

void McpClientImplement::StopRecoveryWorker()
{
    {
        std::lock_guard<std::mutex> lock(recoveryMutex_);
        recoveryStop_ = true;
    }
    recoveryCv_.notify_all();

    std::thread worker;
    {
        std::lock_guard<std::mutex> lock(recoveryMutex_);
        worker = std::move(recoveryThread_);
    }
    if (worker.get_id() == std::this_thread::get_id()) {
        // Closed from inside the recovery callback: the worker cannot join itself, and it is
        // about to return anyway.
        worker.detach();
        return;
    }
    if (worker.joinable()) {
        worker.join();
    }
    recoveryRunning_ = false;
}

} // namespace Mcp
