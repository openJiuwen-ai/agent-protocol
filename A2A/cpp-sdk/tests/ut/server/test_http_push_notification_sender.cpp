/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include <gtest/gtest.h>

#include <openssl/evp.h>
#include <openssl/hmac.h>

#include <memory>
#include <string>
#include <vector>

#include "local_webhook_server.h"
#include "tasks/http_push_notification_sender.h"
#include "tasks/inmemory_push_notification_config_store.h"
#include "types.h"

namespace A2A::Server {
namespace {

constexpr int HTTP_OK = 200;
constexpr int HTTP_INTERNAL_ERROR = 500;
constexpr int TIMEOUT_MS = 2000;
constexpr int RETRY_DELAY_MS = 10;
constexpr int WAIT_MS = 400;
constexpr int HEX_SHIFT = 4;
constexpr int HEX_MASK = 0xF;
constexpr size_t HEX_CHARS_PER_BYTE = 2;

std::string HmacSha256(const std::string& secret, const std::string& body)
{
    unsigned char digest[EVP_MAX_MD_SIZE] = {0};
    unsigned int len = 0;
    HMAC(EVP_sha256(), secret.data(), static_cast<int>(secret.size()),
        reinterpret_cast<const unsigned char*>(body.data()), body.size(), digest, &len);
    static constexpr char kHex[] = "0123456789abcdef";
    std::string hex;
    hex.reserve(len * HEX_CHARS_PER_BYTE);
    for (unsigned int i = 0; i < len; ++i) {
        hex.push_back(kHex[(digest[i] >> HEX_SHIFT) & HEX_MASK]);
        hex.push_back(kHex[digest[i] & HEX_MASK]);
    }
    return hex;
}

Task MakeTask(const std::string& id)
{
    Task task;
    task.id = id;
    task.contextId = "ctx-1";
    task.status.state = TaskState::COMPLETED;
    return task;
}

PushNotificationConfig MakeConfig(const std::string& url)
{
    PushNotificationConfig config;
    config.url = url;
    config.token = "notify-token";
    PushNotificationAuthenticationInfo auth;
    auth.schemes = {"Bearer"};
    auth.credentials = "auth-token";
    config.authentication = auth;
    return config;
}

std::string LocalUrl(const A2A::Server::Test::LocalWebhookServer& server)
{
    return "http://127.0.0.1:" + std::to_string(server.Port()) + "/hook";
}

TEST(WebhookUrlValidationTest, RejectsUnsafeSchemesAndPrivateTargets)
{
    std::string resolved;
    std::string error;
    EXPECT_FALSE(ValidateWebhookUrl("file:///etc/passwd", false, resolved, error));
    EXPECT_FALSE(ValidateWebhookUrl("ftp://example.com/hook", false, resolved, error));
    EXPECT_FALSE(ValidateWebhookUrl("http://127.0.0.1:8080/hook", false, resolved, error));
    EXPECT_FALSE(ValidateWebhookUrl("http://10.1.2.3/hook", false, resolved, error));
    EXPECT_FALSE(ValidateWebhookUrl("http://169.254.169.254/latest/meta-data", false, resolved, error));
    EXPECT_FALSE(ValidateWebhookUrl("http://[::1]:8080/hook", false, resolved, error));
    EXPECT_FALSE(ValidateWebhookUrl("http://user:pass@example.com/hook", false, resolved, error));

    EXPECT_TRUE(ValidateWebhookUrl("http://127.0.0.1:8080/hook", true, resolved, error));
    EXPECT_TRUE(ValidateWebhookUrl("http://8.8.8.8/hook", false, resolved, error));
}

TEST(HttpPushNotificationSenderTest, DeliversPayloadWithAuthTokenAndSignature)
{
    A2A::Server::Test::LocalWebhookServer server;
    auto store = std::make_shared<InMemoryPushNotificationConfigStore>();
    store->SetInfo("task-1", MakeConfig(LocalUrl(server)));
    HttpPushNotificationSenderConfig config;
    config.allowPrivateAddresses = true;
    config.timeoutMs = TIMEOUT_MS;
    config.maxRetries = 0;
    config.signingSecret = "s3cret";
    HttpPushNotificationSender sender(store, config);
    sender.SendNotification(std::make_shared<Task>(MakeTask("task-1")));
    ASSERT_TRUE(server.WaitForRequests(1));
    const std::string request = server.Requests().front();
    EXPECT_NE(request.find("POST /hook HTTP/1.1"), std::string::npos);
    EXPECT_NE(request.find("Content-Type: application/a2a+json"), std::string::npos);
    EXPECT_NE(request.find("X-A2A-Notification-Token: notify-token"), std::string::npos);
    EXPECT_NE(request.find("Authorization: Bearer auth-token"), std::string::npos);
    EXPECT_NE(request.find("\"task\""), std::string::npos);
    EXPECT_NE(request.find("\"id\":\"task-1\""), std::string::npos);
    const size_t marker = request.find("\r\n\r\n");
    ASSERT_NE(marker, std::string::npos);
    const std::string body = request.substr(marker + 4);
    const std::string expectedSig = "X-A2A-Signature: sha256=" + HmacSha256("s3cret", body);
    EXPECT_NE(request.find(expectedSig), std::string::npos);
}

TEST(HttpPushNotificationSenderTest, BlocksPrivateWebhookByDefault)
{
    A2A::Server::Test::LocalWebhookServer server;
    auto store = std::make_shared<InMemoryPushNotificationConfigStore>();
    store->SetInfo("task-1", MakeConfig(LocalUrl(server)));
    HttpPushNotificationSenderConfig config;
    config.maxRetries = 0;
    HttpPushNotificationSender sender(store, config);
    sender.SendNotification(std::make_shared<Task>(MakeTask("task-1")));
    EXPECT_FALSE(server.WaitForRequests(1, WAIT_MS));
}

TEST(HttpPushNotificationSenderTest, DeliversToIpv6LiteralWebhook)
{
    A2A::Server::Test::LocalWebhookServer server({HTTP_OK}, true);
    auto store = std::make_shared<InMemoryPushNotificationConfigStore>();
    const std::string url = "http://[::1]:" + std::to_string(server.Port()) + "/hook";
    store->SetInfo("task-1", MakeConfig(url));
    HttpPushNotificationSenderConfig config;
    config.allowPrivateAddresses = true;
    config.timeoutMs = TIMEOUT_MS;
    config.maxRetries = 0;
    HttpPushNotificationSender sender(store, config);
    sender.SendNotification(std::make_shared<Task>(MakeTask("task-1")));
    ASSERT_TRUE(server.WaitForRequests(1));
    const std::string request = server.Requests().front();
    EXPECT_NE(request.find("POST /hook HTTP/1.1"), std::string::npos);
    EXPECT_NE(request.find("\"id\":\"task-1\""), std::string::npos);
}

TEST(HttpPushNotificationSenderTest, RetriesFailedDelivery)
{
    A2A::Server::Test::LocalWebhookServer server({HTTP_INTERNAL_ERROR, HTTP_OK});
    auto store = std::make_shared<InMemoryPushNotificationConfigStore>();
    store->SetInfo("task-1", MakeConfig(LocalUrl(server)));
    HttpPushNotificationSenderConfig config;
    config.allowPrivateAddresses = true;
    config.timeoutMs = TIMEOUT_MS;
    config.maxRetries = 1;
    config.retryDelayMs = RETRY_DELAY_MS;
    HttpPushNotificationSender sender(store, config);
    sender.SendNotification(std::make_shared<Task>(MakeTask("task-1")));
    ASSERT_TRUE(server.WaitForRequests(2));
    EXPECT_EQ(server.Requests().size(), 2u);
}

} // namespace
} // namespace A2A::Server
