/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
 */

#include "transport/streamable_http_client_transport.h"

#include <cstring>
#include <future>
#include <mutex>
#include <nlohmann/json.hpp>
#include <sstream>
#include <stdexcept>

#include "http_client_service.h"
#include "mcp_auth.h"
#include "mcp_error.h"
#include "mcp_log.h"

namespace Mcp {

constexpr std::chrono::milliseconds MAX_TIMEOUT_MS{30 * 60 * 1000}; // 30 minutes in milliseconds
constexpr int RETRY_ATTEMPT = 1;

StreamableHttpClientTransport::StreamableHttpClientTransport(std::string url,
                                                             std::unordered_map<std::string, std::string> headers,
                                                             std::chrono::milliseconds timeout,
                                                             std::chrono::milliseconds sseReadTimeout,
                                                             const Mcp::TlsConfig& tlsConfig,
                                                             std::shared_ptr<AuthProvider> authProvider)
    : url_(std::move(url)),
      timeout_(timeout),
      sseReadTimeout_(sseReadTimeout),
      sessionId_(""),
      protocolVersion_(""),
      httpClientService_(nullptr),
      callback_(nullptr),
      authProvider_(std::move(authProvider))
{
    if (timeout_.count() <= 0 || timeout_.count() > MAX_TIMEOUT_MS.count()) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR,
                std::string("Invalid timeout value: ") + std::to_string(timeout_.count()) +
                    " milliseconds, max is " + std::to_string(MAX_TIMEOUT_MS.count()) + " milliseconds");
        throw std::invalid_argument("Invalid timeout value");
    }

    if (sseReadTimeout_.count() <= 0 || sseReadTimeout_.count() > MAX_TIMEOUT_MS.count()) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR,
                std::string("Invalid SSE read timeout value: ") + std::to_string(sseReadTimeout_.count()) +
                    " milliseconds, max is " + std::to_string(MAX_TIMEOUT_MS.count()) + " milliseconds");
        throw std::invalid_argument("Invalid SSE read timeout value");
    }
    // Create HttpClientServiceConfig with timeout settings
    Http::HttpClientServiceConfig config{};
    config.connectionTimeoutMs = static_cast<int>(timeout.count());
    config.requestTimeoutMs    = static_cast<int>(sseReadTimeout.count());
    config.tlsVerifyPeer       = tlsConfig.verifyPeer;
    config.tlsVerifyHost       = tlsConfig.verifyPeer;
    config.tlsCaFile           = tlsConfig.caFile;
    config.tlsClientCertFile   = tlsConfig.certFile;
    config.tlsClientKeyFile    = tlsConfig.keyFile;
    httpClientService_ = Http::HttpClientServiceFactory::Create(config);
    // Initialize request headers with Accept and Content-Type, then merge user headers
    requestHeaders_[Http::ACCEPT_HEADER] = std::string(Http::CONTENT_TYPE_JSON) + ", " + Http::CONTENT_TYPE_SSE;
    requestHeaders_[Http::CONTENT_TYPE_HEADER] = Http::CONTENT_TYPE_JSON;
    for (const auto& [key, value] : headers) {
        requestHeaders_[key] = value;
    }

    // Initialize HTTP client service
    if (httpClientService_ == nullptr) {
        throw std::runtime_error("HttpClientService creation failed");
    }
    if (!httpClientService_->Start()) {
        throw std::runtime_error("Failed to start HttpClientService");
    }
}


void StreamableHttpClientTransport::ReportError(const RequestId& requestId, JsonRpcErrorCode errorCode,
                                                const std::string& message, const std::optional<nlohmann::json>& data)
{
    if (callback_ == nullptr) {
        return;
    }

    // Check if requestId is valid (not default int64_t(0))
    if (std::holds_alternative<int64_t>(requestId) && std::get<int64_t>(requestId) == 0) {
        return;
    }

    JSONRPCError error;
    error.jsonrpc_ = JSONRPC_VERSION;
    error.id_ = requestId;
    error.code_ = static_cast<int>(errorCode);
    error.message_ = message;
    error.data_ = data;

    // Send error message via callback
    callback_->OnMessageReceived(error, ctx_);
}


StreamableHttpClientTransport::~StreamableHttpClientTransport()
{
    Terminate();
}

void StreamableHttpClientTransport::SetCallback(std::shared_ptr<TransportCallback> callback)
{
    callback_ = std::move(callback);
}

void StreamableHttpClientTransport::NotifyDisconnected(const std::string& reason)
{
    if (callback_ == nullptr) {
        return;
    }
    if (disconnectReported_.exchange(true)) {
        return;
    }
    callback_->OnDisconnected(reason);
}

void StreamableHttpClientTransport::BeginSessionProbe()
{
    std::lock_guard<std::mutex> lock(probeMutex_);
    sessionProbeActive_ = true;
}

void StreamableHttpClientTransport::EndSessionProbe()
{
    std::lock_guard<std::mutex> lock(probeMutex_);
    // Responses can arrive after the probe returns. They are recognized by request id.
    sessionProbeActive_ = false;
}

UserData StreamableHttpClientTransport::UserDataFromMessage(const JSONRPCMessage& message)
{
    UserData userData{};
    constexpr int64_t unsetRequestId = 0;
    userData.requestId = unsetRequestId;
    std::visit(
        [&userData](const auto& msg) {
            using T = std::decay_t<decltype(msg)>;
            if constexpr (std::is_same_v<T, JSONRPCRequest>) {
                userData.requestId = msg.id_;
                userData.method = msg.method_;
            }
        },
        message);
    NoteProbeRequest(userData.requestId);
    return userData;
}

void StreamableHttpClientTransport::NoteProbeRequest(const RequestId& requestId)
{
    constexpr int64_t unsetRequestId = 0;
    if (std::holds_alternative<int64_t>(requestId) && std::get<int64_t>(requestId) == unsetRequestId) {
        return;
    }
    std::lock_guard<std::mutex> lock(probeMutex_);
    if (!sessionProbeActive_) {
        return;
    }
    probeRequestIds_.insert(requestId);
}

bool StreamableHttpClientTransport::HoldsProbeRequest(const RequestId& requestId)
{
    std::lock_guard<std::mutex> lock(probeMutex_);
    return probeRequestIds_.find(requestId) != probeRequestIds_.end();
}

void StreamableHttpClientTransport::ReleaseProbeRequest(const RequestId& requestId)
{
    std::lock_guard<std::mutex> lock(probeMutex_);
    probeRequestIds_.erase(requestId);
}

void StreamableHttpClientTransport::NotifyDisconnectedUnlessProbe(const RequestId& requestId, const std::string& reason)
{
    if (HoldsProbeRequest(requestId)) {
        return;
    }
    NotifyDisconnected(reason);
}

bool StreamableHttpClientTransport::ReportGetStreamFailure(const HttpResponse& response, const char* what)
{
    if (response.success) {
        return false;
    }
    std::string reason = what;
    if (!response.errorMessage.empty()) {
        reason += ": ";
        reason += response.errorMessage;
    }
    MCP_LOG(MCP_LOG_LEVEL_ERROR, reason);
    NotifyDisconnected(reason);
    return true;
}

std::string StreamableHttpClientTransport::GetSessionId() const
{
    std::lock_guard<std::mutex> lock(sessionMutex_);
    return sessionId_;
}

bool StreamableHttpClientTransport::SetSessionId(const std::string& sessionId, const std::string& protocolVersion)
{
    {
        std::lock_guard<std::mutex> lock(sessionMutex_);
        sessionId_ = sessionId;
        protocolVersion_ = protocolVersion;
    }
    // A candidate that is only being probed must not leave a GET stream open.
    // The accepted session opens one from OpenServerMessageStream, or from
    // notifications/initialized after a fresh handshake.
    CloseServerMessageStream();
    return true;
}

void StreamableHttpClientTransport::OpenServerMessageStream()
{
    StartGetStream();
}

void StreamableHttpClientTransport::CloseServerMessageStream()
{
    if (httpClientService_ == nullptr) {
        return;
    }
    httpClientService_->CloseGetStreams();
}

bool StreamableHttpClientTransport::IsCurrentGetStream(uint64_t generation) const
{
    return generation == getStreamGeneration_.load();
}

void StreamableHttpClientTransport::Connect()
{
    MCP_LOG(MCP_LOG_LEVEL_INFO, "HTTP client transport initialized");
    // For HTTP client transport, no persistent connection is required
    // The connection is established on each request
}

void StreamableHttpClientTransport::StartGetStream()
{
    if (GetSessionId().empty()) {
        MCP_LOG(MCP_LOG_LEVEL_DEBUG, "Session ID is empty while starting get stream");
        return;
    }
    const uint64_t generation = getStreamGeneration_.fetch_add(1) + 1;
    disconnectReported_.store(false);
    ignoreGetStreamAbort_.store(false);
    SendGetStream(generation);
}

void StreamableHttpClientTransport::SendGetStream(uint64_t generation)
{
    HttpRequest httpRequest{};
    httpRequest.method = "GET";
    httpRequest.url = url_;
    PrepareRequestHeaders(httpRequest);
    httpRequest.body = "";

    HttpCallback headerCallback = [this, generation](const HttpResponse& response) {
        if (!IsCurrentGetStream(generation)) {
            return true;
        }
        return HandleGetStreamHeader(response);
    };
    HttpCallback bodyCallback = [this, generation](const HttpResponse& response) {
        if (!IsCurrentGetStream(generation)) {
            return true;
        }
        return HandleGetStreamBody(response);
    };

    UserData userData;
    const bool replaceExistingGet = true;
    // Idle gap, not a total-duration cap: a live stream must survive longer than sseReadTimeout_.
    const bool idleReadTimeout = true;
    try {
        httpClientService_->Send(httpRequest, userData, static_cast<int>(sseReadTimeout_.count()), headerCallback,
            bodyCallback, replaceExistingGet, idleReadTimeout);
    } catch (const std::exception& e) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, std::string("Failed to enqueue HTTP request: ") + e.what());
        throw std::runtime_error(std::string("Failed to enqueue HTTP request: ") + e.what());
    }
}

bool StreamableHttpClientTransport::HandleGetStreamHeader(const HttpResponse& response)
{
    // Closing a 405 aborts the transfer. That abort is not a lost session.
    if (!response.success && ignoreGetStreamAbort_.exchange(false)) {
        return true;
    }
    if (ReportGetStreamFailure(response, "SSE header request failed")) {
        return true;
    }

    // Check if status code is 2xx (success) : 100 is used to get the first digit, and the result is compared with 2
    if (response.statusCode / 100 != 2) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "HTTP error status " + std::to_string(response.statusCode));
        // 405 means this server does not offer a GET SSE stream. An idle client must not reconnect.
        if (response.statusCode == Http::HTTP_STATUS_METHOD_NOT_ALLOWED) {
            ignoreGetStreamAbort_.store(true);
            return true;
        }
        NotifyDisconnected("HTTP error status " + std::to_string(response.statusCode));
        return true; // Close connection on status code error
    }

    disconnectReported_.store(false);
    MCP_LOG(MCP_LOG_LEVEL_DEBUG, "GET SSE connection established");
    return false; // Continue processing
}

bool StreamableHttpClientTransport::HandleGetStreamBody(const HttpResponse& response)
{
    if (ReportGetStreamFailure(response, "SSE body request failed")) {
        return true;
    }

    HandleSseEvent(response.sseEvent);
    return false; // Continue processing
}

static void SetDiscoveryHeaders(const JSONRPCMessage& message, HttpRequest& httpRequest)
{
    const auto* rpc = std::get_if<JSONRPCRequest>(&message);
    if (rpc && rpc->request_ && rpc->request_->protocolVersion) {
        httpRequest.headers[Http::MCP_PROTOCOL_VERSION_HEADER] = *rpc->request_->protocolVersion;
        httpRequest.headers["mcp-method"] = rpc->method_;
        if (rpc->method_ == "tools/call") {
            const auto* params = dynamic_cast<const CallToolParams*>(rpc->request_->params_.get());
            constexpr size_t maxToolName = 128;
            constexpr auto allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-";
            if (!params || params->name.empty() || params->name.size() > maxToolName ||
                params->name.find_first_not_of(allowed) != std::string::npos) {
                throw std::invalid_argument("Invalid MCP tool name");
            }
            httpRequest.headers["mcp-name"] = params->name;
        }
    }
}

void StreamableHttpClientTransport::SendMessage(const JSONRPCMessage& message, std::optional<std::string> method)
{
    if (IsInitializedNotification(message)) {
        StartGetStream();
    }

    // Serialize the JSON-RPC message
    std::string messageBody = SerializeJSONRPCMessage(message, method);

    // Prepare HTTP request for HttpClientService
    HttpRequest httpRequest{};
    httpRequest.method = "POST";
    httpRequest.url = url_;
    httpRequest.body = std::move(messageBody);
    PrepareRequestHeaders(httpRequest);
    SetDiscoveryHeaders(message, httpRequest);

    if (httpClientService_ == nullptr || !httpClientService_->IsRunning()) {
        throw std::runtime_error("HttpClientService is not running");
    }

    // Build user data from JSON-RPC message (only requests have id/method)
    UserData userData = UserDataFromMessage(message);

    // Bind response callback to HandleResponseHeader
    HttpCallback responseHeaderCallback = [this](const HttpResponse& response) {
        return HandleResponseHeader(response); // Return bool from HandleResponseHeader
    };
    HttpCallback responseBodyCallback = [this](const HttpResponse& response) {
        return HandleResponseBody(response); // Return bool from HandleResponseBody
    };

    try {
        {
            auto pending = std::make_shared<PendingPost>();
            pending->request = httpRequest;
            pending->userData = userData;
            pending->timeoutMs = static_cast<int>(sseReadTimeout_.count());
            std::lock_guard<std::mutex> lock(pendingPostMutex_);
            pendingPosts_[RequestIdKey(userData.requestId)] = std::move(pending);
        }
        // POST keeps CURLOPT_TIMEOUT_MS as a cap on the whole request.
        httpClientService_->Send(httpRequest, userData, static_cast<int>(sseReadTimeout_.count()),
            responseHeaderCallback, responseBodyCallback);
    } catch (const std::exception& e) {
        ReleaseProbeRequest(userData.requestId);
        MCP_LOG(MCP_LOG_LEVEL_ERROR, std::string("Failed to enqueue HTTP request: ") + e.what());
        throw std::runtime_error(std::string("Failed to enqueue HTTP request: ") + e.what());
    }
}

std::string StreamableHttpClientTransport::RequestIdKey(const RequestId& requestId)
{
    if (std::holds_alternative<int64_t>(requestId)) {
        return "i:" + std::to_string(std::get<int64_t>(requestId));
    }
    return "s:" + std::get<std::string>(requestId);
}

void StreamableHttpClientTransport::ClearPendingPost(const RequestId& requestId)
{
    std::lock_guard<std::mutex> lock(pendingPostMutex_);
    pendingPosts_.erase(RequestIdKey(requestId));
}

bool StreamableHttpClientTransport::RetryUnauthorized(const HttpResponse& response)
{
    if (authProvider_ == nullptr || httpClientService_ == nullptr ||
        !httpClientService_->IsRunning()) {
        ClearPendingPost(response.userData.requestId);
        return false;
    }
    const std::string key = RequestIdKey(response.userData.requestId);
    std::shared_ptr<PendingPost> pending;
    {
        std::lock_guard<std::mutex> lock(pendingPostMutex_);
        auto it = pendingPosts_.find(key);
        if (it != pendingPosts_.end() && it->second != nullptr && !it->second->retried) {
            pending = it->second;
            pending->retried = true;
        }
    }
    if (pending == nullptr) {
        ClearPendingPost(response.userData.requestId);
        return false;
    }
    if (!QueueUnauthorizedRetry(pending)) {
        MCP_LOG(MCP_LOG_LEVEL_WARN, "OAuth retry worker is stopping; not retrying request");
        ClearPendingPost(response.userData.requestId);
        return false;
    }
    MarkIgnoredUnauthorizedAbort(response.userData.requestId);
    return true;
}

bool StreamableHttpClientTransport::ConsumeIgnoredUnauthorizedAbort(const RequestId& requestId)
{
    std::lock_guard<std::mutex> lock(pendingPostMutex_);
    return ignoredAbortRequests_.erase(RequestIdKey(requestId)) > 0;
}

void StreamableHttpClientTransport::MarkIgnoredUnauthorizedAbort(const RequestId& requestId)
{
    std::lock_guard<std::mutex> lock(pendingPostMutex_);
    ignoredAbortRequests_.insert(RequestIdKey(requestId));
}

bool StreamableHttpClientTransport::QueueUnauthorizedRetry(const std::shared_ptr<PendingPost>& pending)
{
    std::lock_guard<std::mutex> lock(retryMutex_);
    if (retryStopping_) {
        return false;
    }
    retryQueue_.push_back(pending);
    if (!retryWorker_.joinable()) {
        retryWorker_ = std::thread([this]() { RunRetryWorker(); });
    }
    retryCv_.notify_one();
    return true;
}

void StreamableHttpClientTransport::RunRetryWorker()
{
    while (!IsRetryStopping()) {
        std::shared_ptr<PendingPost> pending;
        {
            std::unique_lock<std::mutex> lock(retryMutex_);
            retryCv_.wait(lock, [this]() { return retryStopping_ || !retryQueue_.empty(); });
            if (retryStopping_) {
                break;
            }
            pending = retryQueue_.front();
            retryQueue_.pop_front();
        }
        CompleteUnauthorizedRetry(pending);
    }
}

bool StreamableHttpClientTransport::IsRetryStopping()
{
    std::lock_guard<std::mutex> lock(retryMutex_);
    return retryStopping_;
}

void StreamableHttpClientTransport::CompleteUnauthorizedRetry(
    const std::shared_ptr<PendingPost>& pending)
{
    if (pending == nullptr || authProvider_ == nullptr) {
        return;
    }
    if (!authProvider_->HandleUnauthorized()) {
        MCP_LOG(MCP_LOG_LEVEL_WARN, "OAuth refresh failed after HTTP 401; not retrying request");
        ClearPendingPost(pending->userData.requestId);
        ReportError(pending->userData.requestId, JsonRpcErrorCode::INVALID_REQUEST, "HTTP error: 401");
        return;
    }
    if (IsRetryStopping() || httpClientService_ == nullptr || !httpClientService_->IsRunning()) {
        ClearPendingPost(pending->userData.requestId);
        return;
    }
    HttpRequest retryRequest = pending->request;
    try {
        authProvider_->Apply(retryRequest.headers);
    } catch (const std::exception& e) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, std::string("Failed to refresh OAuth header: ") + e.what());
        ClearPendingPost(pending->userData.requestId);
        ReportError(pending->userData.requestId, JsonRpcErrorCode::INVALID_REQUEST, "HTTP error: 401");
        return;
    }
    UserData retryUserData = pending->userData;
    retryUserData.attempt = RETRY_ATTEMPT;
    HttpCallback headerCallback = [this](const HttpResponse& response) {
        return HandleResponseHeader(response);
    };
    HttpCallback bodyCallback = [this](const HttpResponse& response) {
        return HandleResponseBody(response);
    };
    try {
        httpClientService_->Send(retryRequest, retryUserData, pending->timeoutMs,
            headerCallback, bodyCallback);
        MCP_LOG(MCP_LOG_LEVEL_INFO, "Retrying request once after OAuth token refresh");
    } catch (const std::exception& e) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, std::string("Failed to enqueue retry request: ") + e.what());
        ClearPendingPost(pending->userData.requestId);
        ReportError(pending->userData.requestId, JsonRpcErrorCode::INVALID_REQUEST, "HTTP error: 401");
    }
}

void StreamableHttpClientTransport::StopRetryWorker()
{
    std::thread worker;
    {
        std::lock_guard<std::mutex> lock(retryMutex_);
        retryStopping_ = true;
        retryQueue_.clear();
        retryCv_.notify_all();
        worker = std::move(retryWorker_);
    }
    if (worker.joinable()) {
        worker.join();
    }
}

bool StreamableHttpClientTransport::ReportPostFailure(const HttpResponse& response)
{
    if (!response.success) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "HTTP request failed: " + response.errorMessage);
        std::string reason = "HTTP request failed";
        if (!response.errorMessage.empty()) {
            reason += ": " + response.errorMessage;
        }
        ReportError(response.userData.requestId, JsonRpcErrorCode::INTERNAL_ERROR, reason);
        NotifyDisconnectedUnlessProbe(response.userData.requestId, reason);
        // Last callback for this request, including the abort that follows a 404.
        ReleaseProbeRequest(response.userData.requestId);
        ClearPendingPost(response.userData.requestId);
        return true;
    }

    if (response.statusCode != Http::HTTP_STATUS_NOT_FOUND) {
        return false;
    }

    MCP_LOG(MCP_LOG_LEVEL_WARN, "Session not found or expired (" + std::to_string(Http::HTTP_STATUS_NOT_FOUND) + ")");
    ReportError(response.userData.requestId, JsonRpcErrorCode::INVALID_REQUEST, "Session terminated");
    // Closing the 404 aborts the transfer and reports HTTP request failed for this same id.
    NotifyDisconnectedUnlessProbe(response.userData.requestId, "Session terminated");
    ClearPendingPost(response.userData.requestId);
    return true;
}

bool StreamableHttpClientTransport::HandleResponseHeader(const HttpResponse& response)
{
    MCP_LOG(MCP_LOG_LEVEL_DEBUG, "Received HTTP status " + std::to_string(response.statusCode));

    if (!response.success && response.userData.attempt == 0 &&
        ConsumeIgnoredUnauthorizedAbort(response.userData.requestId)) {
        return true;
    }
    if (ReportPostFailure(response)) {
        return true;
    }

    if (response.statusCode == Http::HTTP_STATUS_UNAUTHORIZED && RetryUnauthorized(response)) {
        return true;
    }
    ClearPendingPost(response.userData.requestId);

    // Check status code
    if (response.statusCode == Http::HTTP_STATUS_ACCEPTED) {
        MCP_LOG(MCP_LOG_LEVEL_INFO, "Received " + std::to_string(Http::HTTP_STATUS_ACCEPTED) + " Accepted");
        ReleaseProbeRequest(response.userData.requestId);
        return false; // Continue processing
    }

    // Check if status code is 2xx (success): 100 is used to get the first digit, and the result is compared with 2
    if (response.statusCode / 100 != 2) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "HTTP error status " + std::to_string(response.statusCode));
        ReportError(response.userData.requestId, JsonRpcErrorCode::INVALID_REQUEST,
                    "HTTP error: " + std::to_string(response.statusCode));
        return true; // Close connection on status code error
    }

    ReleaseProbeRequest(response.userData.requestId);

    // Determine if this response corresponds to an initialization request
    bool isInitialization = (response.userData.method == "initialize");
    // Extract session ID from response headers if this is initialization response
    if (isInitialization) {
        MayExtractSessionIdFromResponse(response);
        const std::string sessionId = GetSessionId();
        if (!sessionId.empty()) {
            MCP_LOG(MCP_LOG_LEVEL_INFO, "Extracted session ID: " + sessionId);
        }
    }

    return false; // Success, continue processing
}

bool StreamableHttpClientTransport::HandleResponseBody(const HttpResponse& response)
{
    if (!response.success) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "HTTP request failed");
        ReportError(response.userData.requestId, JsonRpcErrorCode::INTERNAL_ERROR, "HTTP request failed");
        return true; // Request failed, close connection
    }

    // Determine content type
    auto contentTypeIter = response.headers.find(Http::CONTENT_TYPE_HEADER);
    if (contentTypeIter == response.headers.end()) {
        HandleUnexpectedContentType(response);
        return true;
    }

    // handle based on contentType
    const std::string& contentType = getContentType(response);

    bool isInitialization = (response.userData.method == "initialize");
    if (contentType.find(Http::CONTENT_TYPE_JSON) != std::string::npos) {
        HandleJsonResponse(response, isInitialization);
    } else if (contentType.find(Http::CONTENT_TYPE_SSE) != std::string::npos) {
        return HandleSseResponse(response, isInitialization);
    } else {
        HandleUnexpectedContentType(response);
        return true;
    }

    return false; // Continue processing
}

void StreamableHttpClientTransport::Terminate()
{
    StopRetryWorker();
    // Stop HTTP client service if running
    if (httpClientService_ != nullptr) {
        httpClientService_->Stop();
    }

    // Clear session state
    {
        std::lock_guard<std::mutex> lock(sessionMutex_);
        sessionId_.clear();
        protocolVersion_.clear();
    }
    callback_ = nullptr;
}

void StreamableHttpClientTransport::TerminateSession(std::chrono::milliseconds timeout)
{
    // Check if session ID is set, if not, return early
    if (GetSessionId().empty()) {
        MCP_LOG(MCP_LOG_LEVEL_DEBUG, "No session ID set, skipping session termination");
        return;
    }

    MCP_LOG(MCP_LOG_LEVEL_INFO, "Terminating session");
    try {
        // Create termination request
        HttpRequest terminateRequest;
        terminateRequest.method = "DELETE";
        terminateRequest.url = url_;

        PrepareRequestHeaders(terminateRequest);

        // Send synchronous termination request
        if (httpClientService_ != nullptr) {
            UserData userData;

            // Create promise/future for synchronous operation
            auto promise = std::make_shared<std::promise<void>>();
            std::future<void> future = promise->get_future();

            // Create callbacks for termination response
            HttpCallback headerCallback = [promise](const HttpResponse& response) -> bool {
                if (response.statusCode >= Http::HTTP_STATUS_OK &&
                    response.statusCode <= Http::HTTP_STATUS_NO_CONTENT) {
                    MCP_LOG(MCP_LOG_LEVEL_INFO, "Session terminated successfully");
                } else if (response.statusCode == Http::HTTP_STATUS_METHOD_NOT_ALLOWED) {
                    MCP_LOG(MCP_LOG_LEVEL_WARN, "Server does not allow session termination");
                } else {
                    MCP_LOG(MCP_LOG_LEVEL_WARN,
                            "Session termination returned status: " + std::to_string(response.statusCode));
                }
                promise->set_value(); // Signal completion
                return false; // Don't continue processing
            };

            HttpCallback bodyCallback = [](const HttpResponse& response) -> bool {
                return false; // Don't continue processing
            };

            httpClientService_->Send(terminateRequest, userData, static_cast<int>(timeout.count()), headerCallback,
                                     bodyCallback);

            // Wait for completion with timeout
            if (future.wait_for(timeout) == std::future_status::timeout) {
                MCP_LOG(MCP_LOG_LEVEL_WARN, "Session termination request timed out");
            }
        }
    } catch (const std::exception& e) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "Session termination failed: " + std::string(e.what()));
    }
}

void StreamableHttpClientTransport::PrepareRequestHeaders(HttpRequest& httpRequest)
{
    httpRequest.headers = requestHeaders_;

    // Apply authentication provider (e.g., bearer token) if available
    if (authProvider_ != nullptr) {
        authProvider_->Apply(httpRequest.headers);
    }

    // Add MCP session ID and protocol version if available
    std::string sessionId;
    std::string protocolVersion;
    {
        std::lock_guard<std::mutex> lock(sessionMutex_);
        sessionId = sessionId_;
        protocolVersion = protocolVersion_;
    }
    if (!sessionId.empty()) {
        httpRequest.headers[Http::MCP_SESSION_ID_HEADER] = sessionId;
    }
    if (!protocolVersion.empty()) {
        httpRequest.headers[Http::MCP_PROTOCOL_VERSION_HEADER] = protocolVersion;
    }
}

bool StreamableHttpClientTransport::IsInitializationRequest(const JSONRPCMessage& message) const
{
    return std::visit(
        [](const auto& msg) -> bool {
            if constexpr (std::is_same_v<std::decay_t<decltype(msg)>, JSONRPCRequest>) {
                return msg.method_ == "initialize";
            }
            return false;
        },
        message);
}

bool StreamableHttpClientTransport::IsInitializedNotification(const JSONRPCMessage& message) const
{
    return std::visit(
        [](const auto& msg) -> bool {
            if constexpr (std::is_same_v<std::decay_t<decltype(msg)>, JSONRPCNotification>) {
                return msg.method_ == "notifications/initialized";
            }
            return false;
        },
        message);
}

void StreamableHttpClientTransport::HandleJsonResponse(const HttpResponse& response, bool isInitialization)
{
    // Deserialize JSON-RPC message
    JSONRPCMessage message = DeserializeJSONRPCMessage(response.body, response.userData.method);

    // Extract protocol version from initialization response if needed
    if (isInitialization) {
        MayExtractProtocolVersionFromMessage(message);
    }

    // Invoke transport callback
    if (callback_ != nullptr) {
        callback_->OnMessageReceived(message, ctx_);
    }
}

bool StreamableHttpClientTransport::HandleSseResponse(const HttpResponse& response, bool isInitialization)
{
    if (response.statusCode != Http::HTTP_STATUS_OK) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, "SSE response error status " + std::to_string(response.statusCode));
        // Handle error response
        return true;
    }

    bool iscomplete = HandleSseEvent(response.sseEvent, response.userData.method, isInitialization);
    MCP_LOG(MCP_LOG_LEVEL_DEBUG, "response finish: " + std::to_string(iscomplete));
    return iscomplete;
}

bool StreamableHttpClientTransport::HandleSseEvent(const Http::ServerSentEvent& sse, const std::string& method,
    bool isInitialization)
{
    // Per MCP spec: Only process "message" events
    if (sse.event != "message") {
        MCP_LOG(MCP_LOG_LEVEL_WARN, "Unknown SSE event: " + sse.event);
        return false;
    }

    JSONRPCMessage message = JSONRPCRequest();
    try {
        message = DeserializeJSONRPCMessage(sse.data, method);

        // Extract protocol version from initialization response if applicable
        if (isInitialization) {
            MayExtractProtocolVersionFromMessage(message);
            std::string protocolVersion;
            {
                std::lock_guard<std::mutex> lock(sessionMutex_);
                protocolVersion = protocolVersion_;
            }
            if (!protocolVersion.empty()) {
                MCP_LOG(MCP_LOG_LEVEL_INFO, "Extracted protocol version: " + protocolVersion);
            }
        }
    } catch (const std::exception& e) {
        MCP_LOG(MCP_LOG_LEVEL_ERROR, std::string("Error parsing SSE message: ") + e.what());
        return false;
    }

    // Forward the message to the transport callback
    if (callback_ != nullptr) {
        callback_->OnMessageReceived(message, ctx_);
    }

    return std::holds_alternative<JSONRPCResponse>(message) || std::holds_alternative<JSONRPCError>(message);
}

void StreamableHttpClientTransport::HandleUnexpectedContentType(const HttpResponse& response)
{
    auto contentTypeIter = response.headers.find(Http::CONTENT_TYPE_HEADER);
    std::string contentType = contentTypeIter != response.headers.end() ? contentTypeIter->second : "<missing>";
    MCP_LOG(MCP_LOG_LEVEL_ERROR, "Unexpected content type: " + contentType);
}

void StreamableHttpClientTransport::MayExtractSessionIdFromResponse(const HttpResponse& response)
{
    auto sessionIdIter = response.headers.find(Http::MCP_SESSION_ID_HEADER);
    if (sessionIdIter != response.headers.end() && !sessionIdIter->second.empty()) {
        std::lock_guard<std::mutex> lock(sessionMutex_);
        sessionId_ = sessionIdIter->second;
    }
}

void StreamableHttpClientTransport::MayExtractProtocolVersionFromMessage(const JSONRPCMessage& message)
{
    // Extract protocol version from initialization response
    // Per MCP spec: protocolVersion is in the result field of the initialize response
    std::visit(
        [this](const auto& msg) {
            using T = std::decay_t<decltype(msg)>;
            if constexpr (std::is_same_v<T, JSONRPCResponse>) {
                if (msg.result_ != nullptr) {
                    auto* initResult = dynamic_cast<InitializeResult*>(msg.result_.get());
                    if (initResult != nullptr) {
                        std::lock_guard<std::mutex> lock(sessionMutex_);
                        protocolVersion_ = initResult->protocolVersion;
                    }
                }
            }
        },
        message);
}

} // namespace Mcp
