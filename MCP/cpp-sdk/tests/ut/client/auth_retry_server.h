/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#ifndef MCP_TEST_AUTH_RETRY_SERVER_H
#define MCP_TEST_AUTH_RETRY_SERVER_H

#include <atomic>
#include <condition_variable>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace Mcp::Test {

constexpr int DEFAULT_RETRY_WAIT_TIMEOUT_MS = 3000;

class AuthRetryServer {
public:
    AuthRetryServer();
    ~AuthRetryServer();

    AuthRetryServer(const AuthRetryServer&) = delete;
    AuthRetryServer& operator=(const AuthRetryServer&) = delete;

    std::string Endpoint() const;
    std::string TokenEndpoint() const;
    bool WaitForRequests(size_t count, int timeoutMs = DEFAULT_RETRY_WAIT_TIMEOUT_MS);
    std::vector<std::string> Requests();
    int TokenRequestCount();

private:
    void Serve();
    void HandleClient(int clientFd);
    void HandleMcpRequest(int clientFd, const std::string& rawRequest, const std::string& body);
    void HandleTokenRequest(int clientFd);

    int listenFd_ = -1;
    int port_ = 0;
    std::atomic<bool> stopped_{false};
    std::thread worker_;
    std::mutex mutex_;
    std::condition_variable cv_;
    std::vector<std::string> requests_;
    int tokenRequestCount_ = 0;
};

} // namespace Mcp::Test

#endif
