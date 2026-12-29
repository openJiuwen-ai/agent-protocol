/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
 */

#ifndef MCP_STREAMABLE_HTTP_CLIENT_TRANSPORT_INCLUDE_H_
#define MCP_STREAMABLE_HTTP_CLIENT_TRANSPORT_INCLUDE_H_

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <unordered_map>
#include <unordered_set>

#include "http_client_service.h"
#include "mcp_auth.h"
#include "mcp_error.h"
#include "mcp_type.h"
#include "shared/http_common.h"
#include "shared/jsonrpc.h"
#include "transport/transport.h"

namespace Mcp {

using UserData = Http::UserData;
using HttpRequest = Http::HttpRequest;
using HttpResponse = Http::HttpResponse;
using HttpCallback = Http::HttpCallback;


// HTTP Timeout constants (in milliseconds)
constexpr int DEFAULT_HTTP_TIMEOUT_MS = 30000; // 30 seconds
constexpr int DEFAULT_SSE_READ_TIMEOUT_MS = 60000; // 60 seconds

class StreamableHttpClientTransport : public ClientTransport {
public:
    StreamableHttpClientTransport(
        std::string url, std::unordered_map<std::string, std::string> headers = {},
        std::chrono::milliseconds timeout = std::chrono::milliseconds{DEFAULT_HTTP_TIMEOUT_MS},
        std::chrono::milliseconds sseReadTimeout = std::chrono::milliseconds{DEFAULT_SSE_READ_TIMEOUT_MS},
        const Mcp::TlsConfig& tlsConfig = Mcp::TlsConfig{},
        std::shared_ptr<AuthProvider> authProvider = nullptr);
    virtual ~StreamableHttpClientTransport();

    // Send message to server
    void SendMessage(const JSONRPCMessage& message, std::optional<std::string> method = std::nullopt) override;

    void Connect() override;

    void Terminate() override;

    void TerminateSession(std::chrono::milliseconds timeout = std::chrono::milliseconds{1000}) override;

    void SetCallback(std::shared_ptr<TransportCallback> callback) override;

    std::string GetSessionId() const override;

    bool SetSessionId(const std::string& sessionId, const std::string& protocolVersion) override;

    void OpenServerMessageStream() override;

    void BeginSessionProbe() override;

    void EndSessionProbe() override;

private:
    struct PendingPost {
        HttpRequest request;
        UserData userData;
        int timeoutMs = 0;
        bool retried = false;
    };

    void PrepareRequestHeaders(HttpRequest& httpRequest);
    bool IsInitializationRequest(const JSONRPCMessage& message) const;
    bool IsInitializedNotification(const JSONRPCMessage& message) const;
    void HandleJsonResponse(const HttpResponse& response, bool isInitialization);
    bool HandleSseResponse(const HttpResponse& response, bool isInitialization);
    bool HandleSseEvent(const Http::ServerSentEvent& sse, const std::string& method = "",
        bool isInitialization = false);
    void HandleUnexpectedContentType(const HttpResponse& response);
    void MayExtractSessionIdFromResponse(const HttpResponse& response);
    void MayExtractProtocolVersionFromMessage(const JSONRPCMessage& message);
    void NotifyDisconnected(const std::string& reason);
    UserData UserDataFromMessage(const JSONRPCMessage& message);
    void NoteProbeRequest(const RequestId& requestId);
    bool HoldsProbeRequest(const RequestId& requestId);
    void ReleaseProbeRequest(const RequestId& requestId);
    void NotifyDisconnectedUnlessProbe(const RequestId& requestId, const std::string& reason);
    // True when a failed POST or HTTP 404 has been handled. A probe request does not
    // report a disconnect; the mark is kept across a 404 so the abort that follows
    // is recognized as the same probe.
    bool ReportPostFailure(const HttpResponse& response);
    bool RetryUnauthorized(const HttpResponse& response);
    bool ConsumeIgnoredUnauthorizedAbort(const RequestId& requestId);
    void MarkIgnoredUnauthorizedAbort(const RequestId& requestId);
    bool QueueUnauthorizedRetry(const std::shared_ptr<PendingPost>& pending);
    void RunRetryWorker();
    void CompleteUnauthorizedRetry(const std::shared_ptr<PendingPost>& pending);
    void StopRetryWorker();
    bool IsRetryStopping();
    void ClearPendingPost(const RequestId& requestId);
    static std::string RequestIdKey(const RequestId& requestId);
    bool ReportGetStreamFailure(const HttpResponse& response, const char* what);
    void ReportError(const RequestId& requestId, JsonRpcErrorCode errorCode, const std::string& message,
                     const std::optional<nlohmann::json>& data = std::nullopt);

    // Handle response from server (called internally when response received, triggers session callback)
    bool HandleResponseHeader(const HttpResponse& response);
    bool HandleResponseBody(const HttpResponse& response);

    // SSE stream handling methods
    void StartGetStream();
    void SendGetStream(uint64_t generation);
    void CloseServerMessageStream();
    bool IsCurrentGetStream(uint64_t generation) const;
    bool HandleGetStreamHeader(const HttpResponse& response);
    bool HandleGetStreamBody(const HttpResponse& response);

    std::string url_;
    std::unordered_map<std::string, std::string> requestHeaders_;
    std::chrono::milliseconds timeout_;
    std::chrono::milliseconds sseReadTimeout_;

    std::string sessionId_;
    std::string protocolVersion_;

    // Guards sessionId_ and protocolVersion_: they are written by the I/O thread when the
    // initialize response arrives, and by the recovery thread when a stored session is resumed.
    mutable std::mutex sessionMutex_;

    std::unique_ptr<Http::HttpClientService> httpClientService_;
    std::shared_ptr<TransportCallback> callback_;
    std::shared_ptr<AuthProvider> authProvider_;
    RequestContext ctx_;

    // One report per outage. Cleared when a new GET stream is started or its header succeeds,
    // so the same header/body failure is not delivered twice and a later outage still is.
    std::atomic<bool> disconnectReported_{false};
    // Set when a GET SSE response is 405. The close aborts the transfer, and that abort
    // must not be reported as a disconnect. Cleared when the next GET stream starts.
    std::atomic<bool> ignoreGetStreamAbort_{false};
    // Callbacks captured with an older value ignore events after a replacement stream starts.
    std::atomic<uint64_t> getStreamGeneration_{0};

    // POST requests sent between BeginSessionProbe and EndSessionProbe. Recorded at send
    // time, so a late 404 or transport failure is still the probe being rejected.
    // Guarded by probeMutex_, including sessionProbeActive_.
    bool sessionProbeActive_{false};
    std::unordered_set<RequestId> probeRequestIds_;
    std::mutex probeMutex_;

    std::mutex pendingPostMutex_;
    std::unordered_map<std::string, std::shared_ptr<PendingPost>> pendingPosts_;
    std::unordered_set<std::string> ignoredAbortRequests_;

    std::mutex retryMutex_;
    std::condition_variable retryCv_;
    std::deque<std::shared_ptr<PendingPost>> retryQueue_;
    bool retryStopping_{false};
    std::thread retryWorker_;
};

} // namespace Mcp

#endif // MCP_STREAMABLE_HTTP_CLIENT_TRANSPORT_INCLUDE_H_
