/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#ifndef A2A_STATIC_HEADERS_INTERCEPTOR
#define A2A_STATIC_HEADERS_INTERCEPTOR

#include <map>
#include <string>

#include "client/client_call_interceptor.h"

namespace A2A::Client {

/**
 * @brief Interceptor that merges a fixed set of HTTP headers into each call.
 */
class StaticHeadersInterceptor : public ClientCallInterceptor {
public:
    explicit StaticHeadersInterceptor(std::map<std::string, std::string> headers);
    ~StaticHeadersInterceptor() override = default;

    void Intercept(const std::string& methodName, std::string& payload,
        std::map<std::string, std::string>& headers, const A2A::AgentCard* agentCard,
        const ClientCallContext* context) override;

private:
    std::map<std::string, std::string> headers_;
};

} // namespace A2A::Client

#endif
