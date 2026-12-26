/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "static_headers_interceptor.h"

#include <utility>

namespace A2A::Client {

StaticHeadersInterceptor::StaticHeadersInterceptor(std::map<std::string, std::string> headers)
    : headers_(std::move(headers))
{
}

void StaticHeadersInterceptor::Intercept(const std::string& /* methodName */, std::string& /* payload */,
    std::map<std::string, std::string>& headers, const A2A::AgentCard* /* agentCard */,
    const ClientCallContext* /* context */)
{
    for (const auto& [name, value] : headers_) {
        headers[name] = value;
    }
}

} // namespace A2A::Client
