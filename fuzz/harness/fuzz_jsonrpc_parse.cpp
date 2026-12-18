/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

/*
 * fuzz_jsonrpc_parse.cpp — A2A cpp-sdk JSON-RPC 请求反序列化 harness
 *
 * 目标：服务端入站请求的真实解析路径（http_server_transport → jsonrpc_handler）：
 *   1. nlohmann::json::parse(reqBody)   —— 原始请求体 JSON 解析
 *   2. req.at("params").get<T>()        —— 按 method 分发后的参数反序列化
 *
 * harness 完整镜像 src/server/jsonrpc_handler.cpp 的分发表，把任意字节
 * 先当作 JSON-RPC 请求体、再当作各 method 的 params 反序列化。类型转换
 * 抛出的 std::exception 属正常协议拒绝（服务端会 catch 并回错），不视为
 * 崩溃；libFuzzer + ASan 捕获的内存错误才是目标 bug。
 */

#include <cstddef>
#include <cstdint>
#include <string>

#include <nlohmann/json.hpp>

#include "common_types.h"
#include "jsonrpc.h"

namespace {

// 镜像 JsonRpcHandler 分发表：params 反序列化（req.at 抛出视为协议拒绝）
void FuzzParamsDispatch(const nlohmann::json& req)
{
    try {
        const std::string method = req.value("method", "");
        const auto& params = req.at(A2A::JSON_FIELD_PARAMS);

        if (method == A2A::METHOD_MESSAGE_SEND) {
            auto p = params.get<A2A::MessageSendParams>();
            (void)p;
        } else if (method == A2A::METHOD_TASK_GET) {
            auto p = params.get<A2A::TaskQueryParams>();
            (void)p;
        } else if (method == A2A::METHOD_TASK_CANCEL) {
            auto p = params.get<A2A::TaskIdParams>();
            (void)p;
        } else if (method == A2A::METHOD_TASK_RESUBSCRIBE) {
            auto p = params.get<A2A::TaskIdParams>();
            (void)p;
        } else if (method == A2A::METHOD_TASK_PUSH_NOTIFICATION_CONFIG_SET) {
            auto p = params.get<A2A::TaskPushNotificationConfig>();
            (void)p;
        } else if (method == A2A::METHOD_TASK_PUSH_NOTIFICATION_CONFIG_GET) {
            auto p = params.get<A2A::GetTaskPushNotificationConfigParams>();
            (void)p;
        } else if (method == A2A::METHOD_TASK_PUSH_NOTIFICATION_CONFIG_LIST) {
            auto p = params.get<A2A::ListTaskPushNotificationConfigParams>();
            (void)p;
        } else if (method == A2A::METHOD_TASK_PUSH_NOTIFICATION_CONFIG_DELETE) {
            auto p = params.get<A2A::DeleteTaskPushNotificationConfigParams>();
            (void)p;
        } else if (method == A2A::METHOD_MESSAGE_STREAM) {
            auto p = params.get<A2A::MessageSendParams>();
            (void)p;
        }
    } catch (const std::exception&) {
        // 反序列化拒绝：与 default_request_handler 的错误回包路径一致
    } catch (...) {
        // 非 std 异常同样按协议拒绝处理（服务端 catch(...) 兜底）
    }
}

} // namespace

extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size)
{
    if (size == 0) {
        return 0;
    }
    std::string body(data, data + size);

    nlohmann::json req;
    try {
        req = nlohmann::json::parse(body);
    } catch (...) {
        return 0; // 非法 JSON：服务端按解析失败回错，属正常路径
    }

    // 镜像 IsStreamingMethod：method 字段反序列化
    if (req.is_object() && req.contains("method")) {
        try {
            std::string method = req["method"];
            (void)method;
        } catch (...) {
            // method 非字符串：服务端 IsStreamingMethod 同样会 catch
        }
    }

    if (!req.is_object()) {
        return 0;
    }

    FuzzParamsDispatch(req);

    // 附带响应侧路径：把同一输入当结果体反序列化，覆盖 client 侧 from_json。
    // req 必为 JSON 对象（上方分支提前返回），直接复用避免重复解析
    try {
        auto r = req.get<A2A::SendMessageSuccessResponse>();
        (void)r;
    } catch (...) {
        // 响应侧反序列化失败属正常协议拒绝：fuzz 输入为任意字节，非法输入
        // 被 from_json 抛出是预期路径，无需额外处理
    }
    return 0;
}
