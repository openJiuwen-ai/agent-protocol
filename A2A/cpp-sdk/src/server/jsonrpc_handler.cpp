/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include <utility>

#include "types.h"
#include "error.h"
#include "jsonrpc.h"
#include "common_types.h"
#include "utils_helpers.h"
#include "jsonrpc_handler.h"

namespace A2A::Server {

using nlohmann::json;

namespace {

template <typename T>
bool ParseRequiredParams(const json& req, T& out, json& errorResponse)
{
    try {
        out = req.at(JSON_FIELD_PARAMS).get<T>();
        return true;
    } catch (const std::exception& e) {
        errorResponse = MakeError(req.value(JSON_FIELD_ID, json{}),
            static_cast<int>(A2AErrorCode::JSONRPC_INVALID_PARAMS), e.what());
        return false;
    }
}

template <typename T>
T ParseStreamingParams(const json& req)
{
    try {
        return req.at(JSON_FIELD_PARAMS).get<T>();
    } catch (const std::exception& e) {
        throw A2AServerError(e.what(), static_cast<int>(A2AErrorCode::JSONRPC_INVALID_PARAMS));
    }
}

int ExceptionErrorCode(const std::exception& e)
{
    if (dynamic_cast<const std::invalid_argument*>(&e) != nullptr ||
        dynamic_cast<const nlohmann::json::exception*>(&e) != nullptr) {
        return static_cast<int>(A2AErrorCode::JSONRPC_INVALID_PARAMS);
    }
    return static_cast<int>(A2AErrorCode::JSONRPC_INTERNAL_ERROR);
}

ListTasksRequest ParseListTasksRequest(const json& req)
{
    try {
        return req.value(JSON_FIELD_PARAMS, json::object()).get<ListTasksRequest>();
    } catch (const std::exception&) {
        throw std::invalid_argument("Invalid ListTasks parameters");
    }
}

} // namespace

json JSONRPCHandler::OnMessageSend(const json& req, StreamEmitter emit, const std::string& method,
    std::shared_ptr<ServerCallContext> context)
{
    auto id = req.value(JSON_FIELD_ID, json{});
    MessageSendParams p;
    json parseError;
    if (!ParseRequiredParams(req, p, parseError)) {
        return parseError;
    }
    try {
        handler_->OnSendMessage(p, context, std::move(emit), method);
        // 正常处理场景，通过emit发送
        return {};
    } catch (const A2AServerError& e) {
        return MakeError(id, e.statusCode, e.what());
    } catch (const std::exception& e) {
        return MakeError(id, ExceptionErrorCode(e), e.what());
    }
}

json JSONRPCHandler::OnGetTask(const json& req, std::shared_ptr<ServerCallContext> context)
{
    auto id = req.value(JSON_FIELD_ID, json{});
    TaskQueryParams p;
    json parseError;
    if (!ParseRequiredParams(req, p, parseError)) {
        return parseError;
    }
    try {
        auto t = handler_->OnGetTask(p, context);
        return json{{JSON_FIELD_JSONRPC, JSON_VERSION}, {JSON_FIELD_ID, id}, {JSON_FIELD_RESULT, t}};
    } catch (const A2AServerError& e) {
        return MakeError(id, e.statusCode, e.what());
    } catch (const std::exception& e) {
        return MakeError(id, ExceptionErrorCode(e), e.what());
    }
}

json JSONRPCHandler::OnListTasks(const json& req, const std::optional<TaskListScope>& scope)
{
    const auto id = req.value(JSON_FIELD_ID, json{});
    try {
        const auto request = ParseListTasksRequest(req);
        const auto result = handler_->OnListTasks(request, scope);
        return json{{JSON_FIELD_JSONRPC, JSON_VERSION}, {JSON_FIELD_ID, id}, {JSON_FIELD_RESULT, result}};
    } catch (const A2AServerError& e) {
        return MakeError(id, e.statusCode, e.what());
    } catch (const std::exception& e) {
        const int code = ExceptionErrorCode(e);
        return MakeError(id, code, code == static_cast<int>(A2AErrorCode::JSONRPC_INVALID_PARAMS)
            ? e.what() : "ListTasks failed");
    }
}

json JSONRPCHandler::OnCancelTask(const json& req, std::shared_ptr<ServerCallContext> context)
{
    auto id = req.value(JSON_FIELD_ID, json{});
    TaskIdParams p;
    json parseError;
    if (!ParseRequiredParams(req, p, parseError)) {
        return parseError;
    }
    try {
        auto t = handler_->OnCancelTask(p, context);
        return json{{JSON_FIELD_JSONRPC, JSON_VERSION}, {JSON_FIELD_ID, id}, {JSON_FIELD_RESULT, t}};
    } catch (const A2AServerError& e) {
        return MakeError(id, e.statusCode, e.what());
    } catch (const std::exception& e) {
        return MakeError(id, ExceptionErrorCode(e), e.what());
    }
}

json JSONRPCHandler::OnSetPushNotificationConfig(const json& req,
    std::shared_ptr<ServerCallContext> context)
{
    auto id = req.value(JSON_FIELD_ID, json{});
    TaskPushNotificationConfig cfg;
    json parseError;
    if (!ParseRequiredParams(req, cfg, parseError)) {
        return parseError;
    }
    try {
        handler_->OnSetTaskPushNotificationConfig(cfg, context);
        return json{{JSON_FIELD_JSONRPC, JSON_VERSION}, {JSON_FIELD_ID, id}, {JSON_FIELD_RESULT, cfg}};
    } catch (const A2AServerError& e) {
        return MakeError(id, e.statusCode, e.what());
    } catch (const std::exception& e) {
        return MakeError(id, ExceptionErrorCode(e), e.what());
    }
}

json JSONRPCHandler::OnGetPushNotificationConfig(const json& req,
    std::shared_ptr<ServerCallContext> context)
{
    auto id = req.value(JSON_FIELD_ID, json{});
    GetTaskPushNotificationConfigParams p;
    json parseError;
    if (!ParseRequiredParams(req, p, parseError)) {
        return parseError;
    }
    try {
        auto r = handler_->OnGetTaskPushNotificationConfig(p, context);
        return json{{JSON_FIELD_JSONRPC, JSON_VERSION}, {JSON_FIELD_ID, id}, {JSON_FIELD_RESULT, r}};
    } catch (const A2AServerError& e) {
        return MakeError(id, e.statusCode, e.what());
    } catch (const std::exception& e) {
        return MakeError(id, ExceptionErrorCode(e), e.what());
    }
}

json JSONRPCHandler::OnListPushNotificationConfig(const json& req,
    std::shared_ptr<ServerCallContext> context)
{
    auto id = req.value(JSON_FIELD_ID, json{});
    ListTaskPushNotificationConfigParams p;
    json parseError;
    if (!ParseRequiredParams(req, p, parseError)) {
        return parseError;
    }
    try {
        auto r = handler_->OnListTaskPushNotificationConfigs(p, context);
        return json{{JSON_FIELD_JSONRPC, JSON_VERSION}, {JSON_FIELD_ID, id}, {JSON_FIELD_RESULT, r}};
    } catch (const A2AServerError& e) {
        return MakeError(id, e.statusCode, e.what());
    } catch (const std::exception& e) {
        return MakeError(id, ExceptionErrorCode(e), e.what());
    }
}

json JSONRPCHandler::OnDeletePushNotificationConfig(const json& req,
    std::shared_ptr<ServerCallContext> context)
{
    auto id = req.value(JSON_FIELD_ID, json{});
    DeleteTaskPushNotificationConfigParams p;
    json parseError;
    if (!ParseRequiredParams(req, p, parseError)) {
        return parseError;
    }
    try {
        handler_->OnDeleteTaskPushNotificationConfig(p, context);
        return json{{JSON_FIELD_JSONRPC, JSON_VERSION}, {JSON_FIELD_ID, id}, {JSON_FIELD_RESULT, nullptr}};
    } catch (const A2AServerError& e) {
        return MakeError(id, e.statusCode, e.what());
    } catch (const std::exception& e) {
        return MakeError(id, ExceptionErrorCode(e), e.what());
    }
}

json JSONRPCHandler::OnGetAgentCard(const json& req)
{
    auto id = req.value(JSON_FIELD_ID, json{});
    try {
        auto c = handler_->OnGetCard(nullptr);
        return json{{JSON_FIELD_JSONRPC, JSON_VERSION}, {JSON_FIELD_ID, id}, {JSON_FIELD_RESULT, c}};
    } catch (const A2AServerError& e) {
        return MakeError(id, e.statusCode, e.what());
    } catch (const std::exception& e) {
        return MakeError(id, static_cast<int>(A2AErrorCode::JSONRPC_INTERNAL_ERROR), e.what());
    }
}

void JSONRPCHandler::OnMessageSendStreaming(const json& req, StreamEmitter emit,
    std::shared_ptr<ServerCallContext> context)
{
    const MessageSendParams p = ParseStreamingParams<MessageSendParams>(req);
    handler_->OnSendMessageStreaming(p, std::move(emit), context);
}

void JSONRPCHandler::OnResubscribeToTask(const json& req, StreamEmitter emit,
    std::shared_ptr<ServerCallContext> context)
{
    const TaskIdParams p = ParseStreamingParams<TaskIdParams>(req);
    handler_->OnResubscribeToTask(p, std::move(emit), context);
}

} // namespace A2A::Server
