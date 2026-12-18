/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#ifndef A2A_JSON_HANDLER
#define A2A_JSON_HANDLER

#include <nlohmann/json.hpp>

#include "request_handler.h"

namespace A2A::Server {

// Light-weight JSON-RPC handler similar to Python's JSONRPCHandler.
class JSONRPCHandler {
public:
    explicit JSONRPCHandler(std::shared_ptr<RequestHandler> handler) : handler_(handler)
    {
    }

    ~JSONRPCHandler() = default;

    /**
    * @brief handle non-streaming request reveiced
    *
    * @param[in] req requset data in json format
    * @return response json data
    */
    nlohmann::json OnMessageSend(const nlohmann::json& req, StreamEmitter emit, const std::string& method,
        std::shared_ptr<ServerCallContext> context = nullptr);

    /**
    * @brief handle get task request
    *
    * @param[in] req requset data in json format
    * @return response json data
    */
    nlohmann::json OnGetTask(const nlohmann::json& req, std::shared_ptr<ServerCallContext> context = nullptr);

    nlohmann::json OnListTasks(const nlohmann::json& req, const std::optional<TaskListScope>& scope);

    /**
    * @brief handle cancel task request
    *
    * @param[in] req requset data in json format
    * @return response json data
    */
    nlohmann::json OnCancelTask(const nlohmann::json& req, std::shared_ptr<ServerCallContext> context = nullptr);

    /**
    * @brief handle set or update push notification config request reveiced
    *
    * @param[in] req requset data in json format
    * @return response json data
    */
    nlohmann::json OnSetPushNotificationConfig(const nlohmann::json& req,
        std::shared_ptr<ServerCallContext> context = nullptr);

    /**
    * @brief handle get push notification config request reveiced
    *
    * @param[in] req requset data in json format
    * @return response json data
    */
    nlohmann::json OnGetPushNotificationConfig(const nlohmann::json& req,
        std::shared_ptr<ServerCallContext> context = nullptr);

    /**
    * @brief handle get all push notification config request reveiced
    *
    * @param[in] req requset data in json format
    * @return response json data
    */
    nlohmann::json OnListPushNotificationConfig(const nlohmann::json& req,
        std::shared_ptr<ServerCallContext> context = nullptr);

    /**
    * @brief handle delete push notification config request reveiced
    *
    * @param[in] req requset data in json format
    * @return response json data
    */
    nlohmann::json OnDeletePushNotificationConfig(const nlohmann::json& req,
        std::shared_ptr<ServerCallContext> context = nullptr);

    /**
    * @brief handle get agent card request reveiced
    *
    * @param[in] req requset data in json format
    * @return response json data
    */
    nlohmann::json OnGetAgentCard(const nlohmann::json& req);

    /**
    * @brief handle streaming request reveiced
    *
    * @param[in] req requset data in json format
    * @param[in] emit emiter to call to update message status
    * @return response json data
    */
    void OnMessageSendStreaming(const nlohmann::json& req, StreamEmitter emit,
        std::shared_ptr<ServerCallContext> context = nullptr);

    /**
    * @brief handle resubscribe to task request
    *
    * @param[in] req requset data in json format
    * @param[in] emit emiter to call to update message status
    * @return response json data
    */
    void OnResubscribeToTask(const nlohmann::json& req, StreamEmitter emit,
        std::shared_ptr<ServerCallContext> context = nullptr);

private:
    std::shared_ptr<RequestHandler> handler_;
};

} // namespace A2A::Server

#endif
