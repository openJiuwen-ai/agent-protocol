/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include <gtest/gtest.h>

#include <openssl/sha.h>

#include <atomic>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>

#include "mcp_auth.h"
#include "oauth_mock_server.h"
#include "shared/http_common.h"

namespace Mcp {
namespace {

constexpr size_t B64_GROUP_SIZE = 3;
constexpr uint32_t B64_MASK = 63;
constexpr int B64_SHIFT_18 = 18;
constexpr int B64_SHIFT_16 = 16;
constexpr int B64_SHIFT_8 = 8;
constexpr int B64_SHIFT_12 = 12;
constexpr int B64_SHIFT_6 = 6;
constexpr int CLIENT_THREAD_COUNT = 4;
constexpr int TEST_TIMEOUT_MS = 3000;

std::string B64Url(const std::vector<unsigned char>& data)
{
    static constexpr char kAlphabet[] =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    std::string out;
    size_t i = 0;
    while (i + B64_GROUP_SIZE <= data.size()) {
        const uint32_t v = (static_cast<uint32_t>(data[i]) << B64_SHIFT_16) |
            (static_cast<uint32_t>(data[i + 1]) << B64_SHIFT_8) | data[i + 2];
        out.push_back(kAlphabet[(v >> B64_SHIFT_18) & B64_MASK]);
        out.push_back(kAlphabet[(v >> B64_SHIFT_12) & B64_MASK]);
        out.push_back(kAlphabet[(v >> B64_SHIFT_6) & B64_MASK]);
        out.push_back(kAlphabet[v & B64_MASK]);
        i += B64_GROUP_SIZE;
    }
    if (i < data.size()) {
        uint32_t v = static_cast<uint32_t>(data[i]) << B64_SHIFT_16;
        if (i + 1 < data.size()) {
            v |= static_cast<uint32_t>(data[i + 1]) << B64_SHIFT_8;
        }
        out.push_back(kAlphabet[(v >> B64_SHIFT_18) & B64_MASK]);
        out.push_back(kAlphabet[(v >> B64_SHIFT_12) & B64_MASK]);
        if (i + 1 < data.size()) {
            out.push_back(kAlphabet[(v >> B64_SHIFT_6) & B64_MASK]);
        }
    }
    return out;
}

std::string Sha256B64Url(const std::string& value)
{
    unsigned char digest[SHA256_DIGEST_LENGTH];
    SHA256(static_cast<const unsigned char*>(static_cast<const void*>(value.data())),
        value.size(), digest);
    return B64Url(std::vector<unsigned char>(digest, digest + SHA256_DIGEST_LENGTH));
}

std::string ExtractQueryParam(const std::string& url, const std::string& name)
{
    const size_t queryPos = url.find('?');
    if (queryPos == std::string::npos) {
        return "";
    }
    const std::string query = url.substr(queryPos + 1);
    size_t start = 0;
    while (start < query.size()) {
        const size_t amp = query.find('&', start);
        const std::string pair = query.substr(
            start, amp == std::string::npos ? std::string::npos : amp - start);
        const size_t eq = pair.find('=');
        if (eq != std::string::npos && pair.substr(0, eq) == name) {
            return pair.substr(eq + 1);
        }
        if (amp == std::string::npos) {
            break;
        }
        start = amp + 1;
    }
    return "";
}

std::string FormParam(const std::string& body, const std::string& name)
{
    return ExtractQueryParam("?" + body, name);
}

TEST(OAuth2AuthProviderTest, DiscoversPkceExchangesCodeAndRefreshesOn401)
{
    Mcp::Test::OAuthMockServer server("http://127.0.0.1:0/mcp");
    server.SetResourceUrl(server.BaseUrl() + "/mcp");
    OAuth2Config config;
    config.resourceUrl = server.BaseUrl() + "/mcp";
    config.clientId = "client-1";
    config.redirectUri = "http://127.0.0.1/callback";
    config.scope = "mcp:tools";
    config.authorizationCode = "test-code";
    config.allowInsecureHttp = true;
    config.httpTimeoutMs = TEST_TIMEOUT_MS;
    OAuth2AuthProvider provider(config);

    const std::string authUrl = provider.BuildAuthorizationUrl("state-1");
    EXPECT_NE(authUrl.find("response_type=code"), std::string::npos);
    EXPECT_NE(authUrl.find("code_challenge_method=S256"), std::string::npos);
    EXPECT_NE(authUrl.find("state=state-1"), std::string::npos);
    const std::string challenge = ExtractQueryParam(authUrl, "code_challenge");
    ASSERT_FALSE(challenge.empty());

    std::unordered_map<std::string, std::string> headers;
    provider.Apply(headers);
    EXPECT_EQ(headers[Mcp::Http::AUTHORIZATION_HEADER], "Bearer at-1");
    const auto requests = server.TokenRequests();
    ASSERT_EQ(requests.size(), 1u);
    EXPECT_NE(requests[0].find("grant_type=authorization_code"), std::string::npos);
    EXPECT_EQ(Sha256B64Url(FormParam(requests[0], "code_verifier")), challenge);
    EXPECT_EQ(FormParam(requests[0], "scope"), "mcp%3Atools");

    EXPECT_TRUE(provider.HandleUnauthorized());
    headers.clear();
    provider.Apply(headers);
    EXPECT_EQ(headers[Mcp::Http::AUTHORIZATION_HEADER], "Bearer at-refreshed");
    const auto refreshed = server.TokenRequests();
    ASSERT_EQ(refreshed.size(), 2u);
    EXPECT_NE(refreshed[1].find("grant_type=refresh_token"), std::string::npos);
    EXPECT_NE(refreshed[1].find("refresh_token=rt-1"), std::string::npos);
}

TEST(OAuth2AuthProviderTest, ClientCredentialsAndConcurrentInitialFetch)
{
    Mcp::Test::OAuthMockServer server("http://127.0.0.1:0/mcp");
    OAuth2Config config;
    config.tokenEndpoint = server.BaseUrl() + "/token";
    config.clientId = "client-1";
    config.clientSecret = "secret-1";
    config.allowInsecureHttp = true;
    config.httpTimeoutMs = TEST_TIMEOUT_MS;
    OAuth2AuthProvider provider(config);

    std::vector<std::thread> threads;
    std::atomic<int> failures{0};
    for (int i = 0; i < CLIENT_THREAD_COUNT; ++i) {
        threads.emplace_back([&]() {
            try {
                std::unordered_map<std::string, std::string> headers;
                provider.Apply(headers);
                if (headers[Mcp::Http::AUTHORIZATION_HEADER] != "Bearer at-client") {
                    ++failures;
                }
            } catch (...) {
                ++failures;
            }
        });
    }
    for (auto& thread : threads) {
        thread.join();
    }
    EXPECT_EQ(failures.load(), 0);
    EXPECT_EQ(server.TokenRequestCount(), 1);

    EXPECT_TRUE(provider.HandleUnauthorized());
    std::unordered_map<std::string, std::string> headers;
    provider.Apply(headers);
    EXPECT_EQ(headers[Mcp::Http::AUTHORIZATION_HEADER], "Bearer at-client");
    EXPECT_EQ(server.TokenRequestCount(), 2);
}

TEST(OAuth2AuthProviderTest, ConfidentialAuthorizationCodePrefersCodeGrant)
{
    Mcp::Test::OAuthMockServer server("http://127.0.0.1:0/mcp");
    OAuth2Config config;
    config.tokenEndpoint = server.BaseUrl() + "/token";
    config.clientId = "client-1";
    config.clientSecret = "secret-1";
    config.authorizationCode = "code-1";
    config.codeVerifier = "verifier-1";
    config.redirectUri = "http://127.0.0.1/callback";
    config.allowInsecureHttp = true;
    config.httpTimeoutMs = TEST_TIMEOUT_MS;
    OAuth2AuthProvider provider(config);

    std::unordered_map<std::string, std::string> headers;
    provider.Apply(headers);
    EXPECT_EQ(headers[Mcp::Http::AUTHORIZATION_HEADER], "Bearer at-1");
    const auto requests = server.TokenRequests();
    ASSERT_EQ(requests.size(), 1u);
    EXPECT_NE(requests[0].find("grant_type=authorization_code"), std::string::npos);
    EXPECT_EQ(requests[0].find("grant_type=client_credentials"), std::string::npos);
}

TEST(OAuth2AuthProviderTest, RejectsAuthorizationServerIssuerMismatch)
{
    Mcp::Test::OAuthMockServer server("http://127.0.0.1:0/mcp");
    server.SetResourceUrl(server.BaseUrl() + "/mcp");
    server.SetMetadataIssuer("https://attacker.example.com");
    OAuth2Config config;
    config.resourceUrl = server.BaseUrl() + "/mcp";
    config.clientId = "client-1";
    config.clientSecret = "secret-1";
    config.allowInsecureHttp = true;
    config.httpTimeoutMs = TEST_TIMEOUT_MS;
    OAuth2AuthProvider provider(config);

    std::unordered_map<std::string, std::string> headers;
    EXPECT_THROW(provider.Apply(headers), std::runtime_error);
    EXPECT_EQ(server.TokenRequestCount(), 0);
}

TEST(OAuth2AuthProviderTest, BuildAuthorizationUrlRejectsInsecureNonLoopbackEndpoint)
{
    OAuth2Config config;
    config.authorizationEndpoint = "http://auth.example.com/authorize";
    config.tokenEndpoint = "http://127.0.0.1:1/token";
    config.clientId = "client-1";
    config.redirectUri = "http://127.0.0.1/callback";
    OAuth2AuthProvider provider(config);
    EXPECT_THROW(provider.BuildAuthorizationUrl("state-1"), std::runtime_error);
}

TEST(OAuth2AuthProviderTest, MissingCredentialsFailsClosed)
{
    OAuth2Config config;
    config.tokenEndpoint = "https://auth.example.com/token";
    OAuth2AuthProvider provider(config);
    std::unordered_map<std::string, std::string> headers;
    EXPECT_THROW(provider.Apply(headers), std::runtime_error);
}

TEST(OAuth2AuthProviderTest, ExplicitAuthorizationEndpointOverridesDiscoveredMetadata)
{
    Mcp::Test::OAuthMockServer server("http://127.0.0.1:0/mcp");
    server.SetResourceUrl(server.BaseUrl() + "/mcp");
    const std::string explicitEndpoint = server.BaseUrl() + "/explicit-authorize";
    OAuth2Config config;
    config.resourceUrl = server.BaseUrl() + "/mcp";
    config.authorizationEndpoint = explicitEndpoint;
    config.clientId = "client-1";
    config.redirectUri = "http://127.0.0.1/callback";
    config.allowInsecureHttp = true;
    config.httpTimeoutMs = TEST_TIMEOUT_MS;
    OAuth2AuthProvider provider(config);

    const std::string authUrl = provider.BuildAuthorizationUrl("state-1");

    EXPECT_EQ(authUrl.find(explicitEndpoint + "?"), 0u);
    EXPECT_EQ(authUrl.find("/authorize?"), std::string::npos);
}

TEST(OAuth2AuthProviderTest, PkceCodeSetAfterBuildingAuthorizationUrlUsesRetainedVerifier)
{
    Mcp::Test::OAuthMockServer server("http://127.0.0.1:0/mcp");
    server.SetResourceUrl(server.BaseUrl() + "/mcp");
    OAuth2Config config;
    config.resourceUrl = server.BaseUrl() + "/mcp";
    config.clientId = "client-1";
    config.redirectUri = "http://127.0.0.1/callback";
    config.allowInsecureHttp = true;
    config.httpTimeoutMs = TEST_TIMEOUT_MS;
    OAuth2AuthProvider provider(config);

    const std::string authUrl = provider.BuildAuthorizationUrl("state-1");
    const std::string challenge = ExtractQueryParam(authUrl, "code_challenge");
    ASSERT_FALSE(challenge.empty());

    provider.SetAuthorizationCode("callback-code");
    std::unordered_map<std::string, std::string> headers;
    provider.Apply(headers);
    EXPECT_EQ(headers[Mcp::Http::AUTHORIZATION_HEADER], "Bearer at-1");
    const auto requests = server.TokenRequests();
    ASSERT_EQ(requests.size(), 1u);
    EXPECT_NE(requests[0].find("grant_type=authorization_code"), std::string::npos);
    EXPECT_EQ(FormParam(requests[0], "code"), "callback-code");
    EXPECT_EQ(Sha256B64Url(FormParam(requests[0], "code_verifier")), challenge);
}

TEST(OAuth2AuthProviderTest, DiscoversMetadataForIssuerWithPath)
{
    Mcp::Test::OAuthMockServer server("http://127.0.0.1:0/mcp");
    const std::string issuer = server.BaseUrl() + "/realms/acme";
    server.SetMetadataIssuer(issuer);
    OAuth2Config config;
    config.authorizationServer = issuer;
    config.clientId = "client-1";
    config.redirectUri = "http://127.0.0.1/callback";
    config.allowInsecureHttp = true;
    config.httpTimeoutMs = TEST_TIMEOUT_MS;
    OAuth2AuthProvider provider(config);

    const std::string authUrl = provider.BuildAuthorizationUrl("state-1");

    EXPECT_EQ(authUrl.find(server.BaseUrl() + "/authorize?"), 0u);
}

} // namespace
} // namespace Mcp
