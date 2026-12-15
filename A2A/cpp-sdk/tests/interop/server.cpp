#include <chrono>
#include <thread>
#include <server/agent_executor.h>
#include <server/http_server_builder.h>
#include <server/server.h>

using namespace A2A;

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

#ifdef A2A_ENABLE_SQLITE
#include "server/sqlite_task_store.h"
#endif

int main(int argc, char** argv)
{
    Server::HttpConfig config;
    config.ip = "127.0.0.1";
    config.port = 18765;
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
    std::shared_ptr<Server::TaskStore> store;
#ifdef A2A_ENABLE_SQLITE
    if (argc == 2) {
        store = Server::CreateSqliteTaskStore(argv[1]);
    }
#endif
    auto server = Server::HttpServerBuilder::Build(config, card, {}, std::make_shared<WaitingExecutor>(), store);
    if (!server || server->Start() != 0) {
        return 1;
    }
    std::this_thread::sleep_for(std::chrono::minutes(2));
    server->Stop();
}
