/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include <algorithm>
#include <fstream>
#include <thread>
#include "mcp_client.h"
#include "mcp_server.h"

using namespace Mcp;
constexpr int SERVER_ARGUMENTS = 3;
constexpr int CLIENT_ARGUMENTS = 4;
constexpr int COMMAND_INDEX = 3;
constexpr int USAGE_ERROR = 2;
constexpr int VERSION_ERROR = 3;
constexpr int LIST_ERROR = 4;
constexpr int TOOL_ERROR = 5;
constexpr auto POLL_INTERVAL = std::chrono::milliseconds(50);
constexpr auto ENDPOINT = "http://127.0.0.1:18764/mcp";

int Serve(bool usePipe)
{
    ServerConfig config;
    config.name = "interop";
    config.version = "1.0";
    StreamableHttpServerConfig http;
    http.endpoint = ENDPOINT;
    auto server = usePipe ? McpServerFactory::CreateStdioServer(config) :
        McpServerFactory::CreateStreamableHttpServer(config, http);
    std::string schema = R"({"type":"object","properties":{"user_query":{"type":"string"}}})";
    AddToolOptionalParams params;
    params.inputSchema = std::cref(schema);
    server->AddTool("echo", [](const ServerContext&, const std::string&, const std::string& args) {
        std::ofstream("calls", std::ios::app) << args << std::endl;
        TextContent text;
        text.text = args;
        CallToolResult result;
        result.isError = false;
        result.content.push_back(text);
        return result;
    }, params);
    if (!server->Run()) {
        return 1;
    }
    while (server->IsRunning()) {
        std::this_thread::sleep_for(POLL_INTERVAL);
    }
    server->Stop();
    return 0;
}

int main(int argc, char** argv)
{
    if (argc < SERVER_ARGUMENTS) {
        return USAGE_ERROR;
    }
    bool usePipe = std::string(argv[2]) == "stdio";
    if (std::string(argv[1]) == "serve") {
        return Serve(usePipe);
    }
    if (argc != CLIENT_ARGUMENTS) {
        return USAGE_ERROR;
    }
    ClientConfig config;
    config.name = "interop";
    config.version = "1.0";
    bool modern = std::string(argv[1]) == "modern";
    config.protocolMode = modern ? ProtocolMode::RequireDiscovery : ProtocolMode::Legacy;
    StdioClientConfig pipeConfig;
    pipeConfig.command = argv[COMMAND_INDEX];
    pipeConfig.args = {"matrix.py", "serve", "stdio"};
    StreamableHttpClientConfig http;
    http.endpoint = ENDPOINT;
    auto client = usePipe ? McpClientFactory::CreateStdioClient(config, pipeConfig) :
        McpClientFactory::CreateStreamableHttpClient(config, http, nullptr);
    auto info = client->Initialize().get();
    if (!info || info->protocolVersion != (modern ? "2026-07-28" : "2025-06-18")) {
        return VERSION_ERROR;
    }
    auto list = client->ListTools().get();
    if (!list || std::none_of(list->tools.begin(), list->tools.end(), [](const Tool& t) { return t.name == "echo"; })) {
        return LIST_ERROR;
    }
    constexpr auto TOOL_TIMEOUT = std::chrono::seconds(10);
    auto pending = client->CallTool("echo", R"({"user_query":"matrix"})");
    if (pending.wait_for(TOOL_TIMEOUT) != std::future_status::ready) {
        client->CloseGracefully();
        return TOOL_ERROR;
    }
    auto result = pending.get();
    client->CloseGracefully();
    return result && result->content.size() == 1 &&
        std::get<TextContent>(result->content.front()).text == "matrix" ? 0 : TOOL_ERROR;
}
