/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include <mutex>
#include <stdexcept>
#include <error.h>
#include <client/client_factory.h>
#include <client/http_card_resolver_builder.h>

using namespace A2A;

void Require(bool condition, const char* detail)
{
    if (!condition) {
        throw std::runtime_error(detail);
    }
}

template<typename ClientPtr>
void CheckCancellation(ClientPtr& client, const Task& task, bool stream, TaskQueryParams query, ListTasksRequest list)
{
    constexpr int snapshotTimeoutSeconds = 5;
    constexpr int notFound = -32001;
    constexpr int invalidParams = -32602;
    TaskIdParams cancel{};
    cancel.id = task.id;
    if (stream) {
        auto snapshot = std::make_shared<std::promise<std::string>>();
        auto received = snapshot->get_future();
        auto once = std::make_shared<std::once_flag>();
        client->Resubscribe(cancel, nullptr, [snapshot, once](const Client::ClientEvent& event, const AgentCard&) {
            if (auto update = std::get_if<std::pair<Task, Client::UpdateEvent>>(&event)) {
                std::call_once(*once, [snapshot, update] { snapshot->set_value(update->first.id); });
            }
        });
        Require(received.wait_for(std::chrono::seconds(snapshotTimeoutSeconds)) == std::future_status::ready,
            "Snapshot timeout");
        Require(received.get() == task.id,
            "Wrong snapshot");
    }
    Require(client->CancelTask(cancel).get().status.state == TaskState::CANCELED,
        "Cancel failed");
    Require(client->GetTask(query).get().status.state == TaskState::CANCELED,
        "Cancellation not persisted");
    query.id = "missing";
    try {
        client->GetTask(query).get();
        Require(false,
            "Missing task accepted");
    } catch (const A2AClientException& error) {
        Require(error.errorCode == notFound,
            "Unexpected task error");
    }
    list.pageSize = ListTasksRequest::MAX_PAGE_SIZE + 1;
    try {
        client->ListTasks(list).get();
        Require(false,
            "Invalid page accepted");
    } catch (const A2AClientException& error) {
        Require(error.errorCode == invalidParams,
            "Unexpected list error");
    }
}

template<typename ClientPtr>
Task SendGreeting(ClientPtr& client, bool stream)
{
    Message message{};
    message.role = Role::USER;
    message.messageId = stream ? "stream" : "single";
    Part part{};
    part.text = "hello";
    message.parts.push_back(part);
    Task task{};
    client->SendMessage(message, nullptr, [&task](const Client::ClientEvent& event, const AgentCard&) {
        if (auto update = std::get_if<std::pair<Task, Client::UpdateEvent>>(&event)) {
            task = update->first;
        }
    }).get();
    return task;
}

int main()
{
    Client::HttpCardResolverBuilder builder;
    auto resolver = builder.Build("http://127.0.0.1:18765", "/.well-known/agent-card.json", {});
    auto card = resolver->GetAgentCard().get();
    Require(card.supportedInterfaces.at(0).protocolVersion == "1.0",
        "Unsupported version");
    Client::ClientConfig config;
    config.supportedTransports = {"JSONRPC"};
    for (bool stream : {false, true}) {
        config.streaming = stream;
        auto client = Client::ClientFactory::Create(card, config);
        const auto task = SendGreeting(client, stream);
        Require(!task.id.empty(),
            "Missing task ID");
        TaskQueryParams query{};
        query.id = task.id;
        Require(client->GetTask(query).get().id == task.id,
            "Wrong task");
        ListTasksRequest list{};
        list.pageSize = 1;
        list.contextId = task.contextId;
        auto page = client->ListTasks(list).get();
        Require(page.tasks.at(0).id == task.id,
            "Wrong page");
        Require(!page.tasks.front().artifacts || page.tasks.front().artifacts->empty(),
            "Unexpected artifacts");
        list.includeArtifacts = true;
        auto expanded = client->ListTasks(list).get();
        Require(expanded.tasks.at(0).artifacts.value().at(0).parts.at(0).text == "hello",
            "Missing artifact");
        if (stream) {
            list.contextId.reset();
            auto first = client->ListTasks(list).get();
            constexpr int expectedTasks = 2;
            Require(first.totalSize == expectedTasks && !first.nextPageToken.empty(),
                "Missing cursor");
            list.pageToken = first.nextPageToken;
            auto last = client->ListTasks(list).get();
            Require(last.tasks.at(0).id != first.tasks.at(0).id && last.nextPageToken.empty(),
                "Invalid final page");
        }
        CheckCancellation(client, task, stream, query, list);
        client->Close();
    }
}
