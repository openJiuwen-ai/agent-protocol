/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#ifndef MCP_TEST_OAUTH_MOCK_SERVER_H
#define MCP_TEST_OAUTH_MOCK_SERVER_H

#include <atomic>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace Mcp::Test {

constexpr int DEFAULT_SERVER_WAIT_TIMEOUT_MS = 3000;

class OAuthMockServer {
public:
    explicit OAuthMockServer(std::string resourceUrl);
    ~OAuthMockServer();

    OAuthMockServer(const OAuthMockServer&) = delete;
    OAuthMockServer& operator=(const OAuthMockServer&) = delete;

    int Port() const;
    std::string BaseUrl() const;
    void SetResourceUrl(std::string url);
    void SetMetadataIssuer(std::string issuer);
    int TokenRequestCount();
    std::vector<std::string> TokenRequests();

private:
    void Serve();
    void HandleClient(int clientFd);
    std::string RouteRequest(const std::string& method, const std::string& path,
        const std::string& body);

    std::string resourceUrl_;
    std::string metadataIssuer_;
    int listenFd_ = -1;
    int port_ = 0;
    std::atomic<bool> stopped_{false};
    std::thread worker_;
    std::mutex mutex_;
    std::vector<std::string> tokenRequests_;
};

} // namespace Mcp::Test

#endif
