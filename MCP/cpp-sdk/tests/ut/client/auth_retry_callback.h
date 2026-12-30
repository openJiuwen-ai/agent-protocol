/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#ifndef MCP_TEST_AUTH_RETRY_CALLBACK_H
#define MCP_TEST_AUTH_RETRY_CALLBACK_H

#include <atomic>
#include <string>

#include "transport/transport.h"

namespace Mcp::Test {

class AuthRetryCallback : public TransportCallback {
public:
    AuthRetryCallback() = default;
    ~AuthRetryCallback() override = default;

    void OnMessageReceived(const JSONRPCMessage& message, RequestContext& ctx) override
    {
        (void)message;
        (void)ctx;
        messageCount_.fetch_add(1);
    }

    void OnDisconnected(const std::string& reason) override
    {
        (void)reason;
        disconnectCount_.fetch_add(1);
    }

    int MessageCount() const
    {
        return messageCount_.load();
    }

    int DisconnectCount() const
    {
        return disconnectCount_.load();
    }

private:
    std::atomic<int> messageCount_{0};
    std::atomic<int> disconnectCount_{0};
};

} // namespace Mcp::Test

#endif
