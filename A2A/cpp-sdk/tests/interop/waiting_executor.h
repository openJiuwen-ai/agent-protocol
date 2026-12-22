/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#pragma once

#include <server/agent_executor.h>

namespace A2A {
class WaitingExecutor final : public Server::AgentExecutor {
public:
    void Execute(std::shared_ptr<Server::RequestContext>, std::shared_ptr<Server::TaskUpdater> updater) override
    {
        updater->StartWork();
        Server::TaskArtifactParam artifact{};
        artifact.parts.emplace_back().text = "hello";
        artifact.lastChunk = true;
        updater->AddArtifact(artifact);
        updater->RequiresInput();
    }

    void Cancel(std::shared_ptr<Server::RequestContext>, std::shared_ptr<Server::TaskUpdater> updater) override
    {
        updater->Cancel();
    }
};
} // namespace A2A
