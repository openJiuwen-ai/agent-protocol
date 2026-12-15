#include <cassert>
#include <error.h>
#include <client/client_factory.h>
#include <client/http_card_resolver_builder.h>

using namespace A2A;

int main()
{
    Client::HttpCardResolverBuilder builder;
    auto resolver = builder.Build("http://127.0.0.1:18765", "/.well-known/agent-card.json", {});
    auto card = resolver->GetAgentCard().get();
    assert(card.supportedInterfaces.at(0).protocolVersion == "1.0");
    Client::ClientConfig config;
    config.supportedTransports = {"JSONRPC"};
    for (bool stream : {false, true}) {
        config.streaming = stream;
        auto client = Client::ClientFactory::Create(card, config);
        Message message{};
        message.role = Role::USER;
        message.messageId = stream ? "stream" : "single";
        Part part{};
        part.text = "hello";
        message.parts.push_back(part);
        Task task{};
        client->SendMessage(message, nullptr, [&](const Client::ClientEvent& event, const AgentCard&) {
            task = std::get<std::pair<Task, Client::UpdateEvent>>(event).first;
        }).get();
        assert(!task.id.empty());
        TaskQueryParams query{};
        query.id = task.id;
        assert(client->GetTask(query).get().id == task.id);
        ListTasksRequest list{};
        list.pageSize = 1;
        list.contextId = task.contextId;
        auto page = client->ListTasks(list).get();
        assert(page.tasks.at(0).id == task.id);
        assert(!page.tasks.front().artifacts || page.tasks.front().artifacts->empty());
        list.includeArtifacts = true;
        auto expanded = client->ListTasks(list).get();
        assert(expanded.tasks.at(0).artifacts.value().at(0).parts.at(0).text == "hello");
        if (stream) {
            list.contextId.reset();
            auto first = client->ListTasks(list).get();
            assert(first.totalSize == 2 && !first.nextPageToken.empty());
            list.pageToken = first.nextPageToken;
            auto last = client->ListTasks(list).get();
            assert(last.tasks.at(0).id != first.tasks.at(0).id && last.nextPageToken.empty());
        }
        TaskIdParams cancel{};
        cancel.id = task.id;
        if (stream) {
            auto snapshot = std::make_shared<std::promise<std::string>>();
            auto received = snapshot->get_future();
            client->Resubscribe(cancel, nullptr, [snapshot](const Client::ClientEvent& event, const AgentCard&) {
                if (auto update = std::get_if<std::pair<Task, Client::UpdateEvent>>(&event)) {
                    snapshot->set_value(update->first.id);
                }
            });
            assert(received.wait_for(std::chrono::seconds(5)) == std::future_status::ready);
            assert(received.get() == task.id);
        }
        assert(client->CancelTask(cancel).get().status.state == TaskState::CANCELED);
        assert(client->GetTask(query).get().status.state == TaskState::CANCELED);
        query.id = "missing";
        try {
            client->GetTask(query).get();
            assert(false);
        } catch (const A2AClientException& error) {
            assert(error.errorCode == -32001);
        }
        list.pageSize = 101;
        try {
            client->ListTasks(list).get();
            assert(false);
        } catch (const A2AClientException& error) {
            assert(error.errorCode == -32602);
        }
        client->Close();
    }
}
