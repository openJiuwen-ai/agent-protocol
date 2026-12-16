/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include <chrono>
#include <thread>
#include <server/agent_executor.h>
#include <server/http_server_builder.h>
#include <server/server.h>

#include "waiting_executor.h"

using namespace A2A;

int main()
{
    Server::HttpConfig config;
    config.ip = "127.0.0.1";
    constexpr int port = 18765;
    config.port = port;
    config.publicTaskScope = Server::TaskListScope{"", "interop"};
    AgentInterface endpoint;
    endpoint.protocolBinding = "JSONRPC";
    endpoint.protocolVersion = "1.0";
    endpoint.url = "http://127.0.0.1:18765/jsonrpc";
    AgentCard card{};
    card.name = "Interop";
    card.skills = {AgentSkill{"wait", "Wait", "Wait for input", {"test"}}};
    card.description = "Wait for a follow-up message";
    card.version = "1.0.0";
    card.defaultInputModes = {"text/plain"};
    card.defaultOutputModes = {"text/plain"};
    card.capabilities.streaming = true;
    card.supportedInterfaces = {endpoint};
    auto server = Server::HttpServerBuilder::Build(config, card, {}, std::make_shared<WaitingExecutor>(), nullptr);
    if (!server || server->Start() != 0) {
        return 1;
    }
    constexpr int lifetimeMinutes = 2;
    std::this_thread::sleep_for(std::chrono::minutes(lifetimeMinutes));
    server->Stop();
}
