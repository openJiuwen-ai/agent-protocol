/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include <gtest/gtest.h>

#include <string>

#include <nlohmann/json.hpp>

#include "http_common.h"

#include "transport/http_server_transport.h"

#include "types.h"

namespace A2A::Transport {
namespace {

constexpr int TEST_IO_THREADS = 1;
constexpr int REQUEST_ID = 7;
constexpr const char* UNSUPPORTED_VERSION = "2.0";

Http::HttpRequest MakeVersionRequest(const std::string& version)
{
    Http::HttpRequest request;
    request.method = "POST";
    request.url = "/jsonrpc";
    request.headers[Http::CONTENT_TYPE_HEADER] = Http::CONTENT_TYPE_JSON;
    if (!version.empty()) {
        request.headers[Http::K_PROTOCOL_VERSION_HEADER] = version;
    }
    request.body = R"({"jsonrpc":"2.0","id":7,"method":"message/send","params":{}})";
    return request;
}

TEST(HttpServerTransportVersionTest, AcceptsDefaultAndMissingProtocolVersion)
{
    EXPECT_TRUE(HttpServerTransport::IsSupportedProtocolVersion(""));
    EXPECT_TRUE(HttpServerTransport::IsSupportedProtocolVersion("1.0"));
    EXPECT_TRUE(HttpServerTransport::IsSupportedProtocolVersion(" 1.0 "));
    EXPECT_FALSE(HttpServerTransport::IsSupportedProtocolVersion("0.9"));
    EXPECT_FALSE(HttpServerTransport::IsSupportedProtocolVersion(UNSUPPORTED_VERSION));
}

TEST(HttpServerTransportVersionTest, RejectsUnsupportedVersionBeforeCallingHandler)
{
    Server::HttpConfig config;
    config.ip = "127.0.0.1";
    config.port = 0;
    config.ioThreadNum = TEST_IO_THREADS;
    HttpServerTransport transport(config);
    bool handlerCalled = false;
    transport.SetRpcHandler([&handlerCalled](const std::string&, std::string&,
        std::shared_ptr<Transport::TransportEmitter>) { handlerCalled = true; });

    Http::HttpRequestContext ctx{};
    std::string responseBody;
    ctx.httpSendFunc = [&responseBody](const Http::HttpResponse& response,
        const Http::HttpRequestContext&) { responseBody = response.body; };
    const Http::HttpRequest request = MakeVersionRequest(UNSUPPORTED_VERSION);

    transport.HandleJsonRpcRequest(request, ctx);

    EXPECT_FALSE(handlerCalled);
    const nlohmann::json response = nlohmann::json::parse(responseBody);
    EXPECT_EQ(response.at("id"), REQUEST_ID);
    EXPECT_EQ(response.at("error").at("code"),
        static_cast<int>(A2AErrorCode::VERSION_NOT_SUPPORTED_ERROR));
    EXPECT_EQ(response.at("error").at("data").at("requestedVersion"), UNSUPPORTED_VERSION);
    EXPECT_EQ(response.at("error").at("data").at("supportedVersions").at(0),
        A2A::DEFAULT_PROTOCOL_VERSION);
}

TEST(HttpServerTransportVersionTest, RejectsNonUtf8VersionHeaderAsProtocolError)
{
    Server::HttpConfig config;
    config.ip = "127.0.0.1";
    config.port = 0;
    config.ioThreadNum = TEST_IO_THREADS;
    HttpServerTransport transport(config);
    Http::HttpRequest request = MakeVersionRequest(UNSUPPORTED_VERSION);
    request.headers[Http::K_PROTOCOL_VERSION_HEADER].push_back(static_cast<char>(0xFF));
    Http::HttpRequestContext ctx{};
    Http::HttpResponse captured;
    ctx.httpSendFunc = [&captured](const Http::HttpResponse& response,
        const Http::HttpRequestContext&) { captured = response; };

    EXPECT_NO_THROW(transport.HandleJsonRpcRequest(request, ctx));

    EXPECT_EQ(captured.statusCode, Http::HTTP_STATUS_OK);
    EXPECT_NO_THROW({
        const nlohmann::json response = nlohmann::json::parse(captured.body);
        EXPECT_EQ(response.at("error").at("code"),
            static_cast<int>(A2AErrorCode::VERSION_NOT_SUPPORTED_ERROR));
        EXPECT_NE(response.at("error").at("data").at("requestedVersion").get<std::string>().find("2.0"),
            std::string::npos);
    });
}

TEST(HttpServerTransportVersionTest, ErrorResponseIncludesGlobalHeaders)
{
    Server::HttpConfig config;
    config.ip = "127.0.0.1";
    config.port = 0;
    config.ioThreadNum = TEST_IO_THREADS;
    HttpServerTransport transport(config);
    transport.SetHeader("X-Test", "value");
    Http::HttpRequestContext ctx{};
    Http::HttpResponse captured;
    ctx.httpSendFunc = [&captured](const Http::HttpResponse& response,
        const Http::HttpRequestContext&) { captured = response; };
    transport.HandleJsonRpcRequest(MakeVersionRequest(UNSUPPORTED_VERSION), ctx);
    EXPECT_EQ(captured.statusCode, Http::HTTP_STATUS_OK);
    EXPECT_EQ(captured.headers.at("X-Test"), "value");
    EXPECT_EQ(captured.headers.at(Http::CONTENT_TYPE_HEADER), Http::CONTENT_TYPE_JSON);
}

} // namespace
} // namespace A2A::Transport
