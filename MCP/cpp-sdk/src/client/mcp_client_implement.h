/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
 */

#ifndef MCP_CLIENT_IMPLEMENT_INCLUDE_H_
#define MCP_CLIENT_IMPLEMENT_INCLUDE_H_

#include <future>
#include <optional>
#include <string>

#include "client_session.h"
#include "mcp_client.h"
#include "mcp_type.h"
#include "shared/common_type.h"

namespace Mcp {

class McpClientImplement : public McpClient {
public:
    explicit McpClientImplement(const ClientConfig config, std::shared_ptr<ClientTransport> transport);
    ~McpClientImplement() override;

    std::future<std::shared_ptr<InitializeResult>> Initialize() override;

    std::future<std::shared_ptr<ListToolsResult>> ListTools(
        const std::optional<std::string>& cursor = std::nullopt) override;
    std::future<std::shared_ptr<CallToolResult>> CallTool(const std::string& name,
                                                          const std::optional<std::string>& arguments = std::nullopt,
                                                          int timeout = 0,
                                                          std::optional<McpClient::ProgressCallback> progressCallback
                                                              = std::nullopt) override;

    std::future<std::shared_ptr<ListResourcesResult>> ListResources(
        const std::optional<std::string>& cursor = std::nullopt) override;
    std::future<std::shared_ptr<ReadResourceResult>> ReadResource(const std::string& uri) override;
    std::future<std::shared_ptr<EmptyResult>> SubscribeResource(const std::string& uri) override;
    std::future<std::shared_ptr<EmptyResult>> UnsubscribeResource(const std::string& uri) override;
    std::future<std::shared_ptr<EmptyResult>> SetLoggingLevel(const LoggingLevel level) override;
    std::future<std::shared_ptr<ListResourceTemplatesResult>> ListResourcesTemplates() override;

    std::future<std::shared_ptr<ListPromptsResult>> ListPrompts() override;
    std::future<std::shared_ptr<GetPromptResult>> GetPrompt(
        const std::string& name, const std::optional<std::string>& arguments = std::nullopt) override;

    void SendRootsListChanged() override;
    std::future<std::shared_ptr<EmptyResult>> SendPing() override;
    void CloseGracefully() override;

    void SetClientCapabilities(const ClientCapabilities& caps);

    ServerCapabilities GetServerCapabilities() override;

    std::future<void> SendProgressNotification(ProgressToken progressToken, double progress,
                                               std::optional<double> total = std::nullopt,
                                               std::optional<std::string> message = std::nullopt) override;

    std::future<std::shared_ptr<CompleteResult>> Complete(
        const CompleteReference& ref, const CompletionArgument& argument,
        const std::optional<CompletionContext>& context = std::nullopt) override;

    void SetListRootsCallback(ListRootsCallback cb) override;

    void SetElicitCallback(ElicitCallback cb) override;

    void SetElicitUrlCallback(ElicitUrlCallback cb) override;

    void SetLoggingCallback(LoggingCallback cb) override;

    void SetSamplingCreateMessageCallback(SamplingCreateMessageCallback cb,
        SamplingCapability capability = SamplingCapability{}) override;
private:
    void CheckInitialized();

    std::shared_ptr<ClientSession> session_;
    std::shared_ptr<ClientTransport> transport_;

    // Configuration
    ClientConfig config_;
    std::mutex initializationMutex_;
    std::shared_future<std::shared_ptr<InitializeResult>> discovery_;
    bool initialized_ = false;

    // Allows SetListRootsCallback() to be called before Initialize() creates session_.
    // Once session_ is created, this callback is applied to the session and cleared.
    std::optional<ListRootsCallback> listRootsCallback_{std::nullopt};

    // Allows SetSamplingCreateMessageCallback() to be called before Initialize() creates session_.
    // Once session_ is created, this callback is applied to the session and cleared.
    struct PreInitSamplingHandler {
        SamplingCreateMessageCallback cb;
        SamplingCapability capability;
    };
    std::optional<PreInitSamplingHandler> samplingCreateMessageHandler_{std::nullopt};
};

} // namespace Mcp

#endif // MCP_CLIENT_IMPLEMENT_INCLUDE_H_
