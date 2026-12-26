/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include <gtest/gtest.h>

#include <chrono>
#include <memory>
#include <string>
#include <thread>
#include <unordered_map>

#include <nlohmann/json.hpp>

#include "auth_retry_callback.h"
#include "auth_retry_server.h"
#include "client/transport/streamable_http_client_transport.h"
#include "mcp_auth.h"
#include "shared/http_common.h"
#include "shared/jsonrpc.h"

namespace Mcp {
namespace {

constexpr int TEST_TIMEOUT_MS = 3000;
constexpr int WAIT_STEP_MS = 10;
constexpr int64_t REQUEST_ID = 1;
constexpr size_t EXPECTED_MCP_REQUESTS = 2;
constexpr int EXPECTED_TOKEN_REQUESTS = 1;
constexpr int EXPECTED_MESSAGES = 1;

bool WaitForMessages(const std::shared_ptr<Mcp::Test::AuthRetryCallback>& callback, int expected)
{
    const auto deadline =
        std::chrono::steady_clock::now() + std::chrono::milliseconds(TEST_TIMEOUT_MS);
    while (std::chrono::steady_clock::now() < deadline) {
        if (callback->MessageCount() >= expected) {
            return true;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(WAIT_STEP_MS));
    }
    return false;
}

JSONRPCMessage MakeCallToolMessage()
{
    JSONRPCRequest rpc;
    rpc.jsonrpc_ = JSONRPC_VERSION;
    rpc.id_ = REQUEST_ID;
    rpc.method_ = "tools/call";
    rpc.request_ = std::make_unique<CallToolRequest>();
    rpc.request_->protocolVersion = "2025-03-26";
    rpc.request_->params_ = std::make_unique<CallToolParams>("echo", nlohmann::json::object());
    return JSONRPCMessage{std::in_place_type<JSONRPCRequest>, std::move(rpc)};
}

TEST(OAuth401RetryTest, RefreshesTokenAndPreservesDiscoveryHeaders)
{
    Mcp::Test::AuthRetryServer server;
    OAuth2Config oauthConfig;
    oauthConfig.tokenEndpoint = server.TokenEndpoint();
    oauthConfig.clientId = "client-1";
    oauthConfig.refreshToken = "rt-1";
    oauthConfig.accessToken = "stale";
    oauthConfig.allowInsecureHttp = true;
    oauthConfig.httpTimeoutMs = TEST_TIMEOUT_MS;
    auto provider = std::make_shared<OAuth2AuthProvider>(oauthConfig);
    auto callback = std::make_shared<Mcp::Test::AuthRetryCallback>();
    StreamableHttpClientTransport transport(server.Endpoint(),
        std::unordered_map<std::string, std::string>{},
        std::chrono::milliseconds(TEST_TIMEOUT_MS),
        std::chrono::milliseconds(TEST_TIMEOUT_MS), Mcp::TlsConfig{}, provider);
    transport.SetCallback(callback);
    transport.Connect();
    transport.SendMessage(MakeCallToolMessage());

    ASSERT_TRUE(server.WaitForRequests(EXPECTED_MCP_REQUESTS));
    const std::vector<std::string> requests = server.Requests();
    ASSERT_EQ(requests.size(), EXPECTED_MCP_REQUESTS);
    EXPECT_NE(requests[0].find("authorization: Bearer stale"), std::string::npos);
    EXPECT_NE(requests[1].find("authorization: Bearer at-refreshed"), std::string::npos);
    EXPECT_NE(requests[1].find("mcp-method: tools/call"), std::string::npos);
    EXPECT_NE(requests[1].find("mcp-name: echo"), std::string::npos);
    EXPECT_NE(requests[1].find("mcp-protocol-version: 2025-03-26"), std::string::npos);
    EXPECT_EQ(server.TokenRequestCount(), EXPECTED_TOKEN_REQUESTS);
    ASSERT_TRUE(WaitForMessages(callback, EXPECTED_MESSAGES));
    EXPECT_EQ(callback->MessageCount(), EXPECTED_MESSAGES);
    EXPECT_EQ(callback->DisconnectCount(), 0);
    transport.Terminate();
}

} // namespace
} // namespace Mcp
