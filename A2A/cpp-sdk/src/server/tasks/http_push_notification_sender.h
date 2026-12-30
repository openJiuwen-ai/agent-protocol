/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#ifndef A2A_HTTP_PUSH_NOTIFICATION_SENDER
#define A2A_HTTP_PUSH_NOTIFICATION_SENDER

#include <atomic>
#include <condition_variable>
#include <deque>
#include <memory>
#include <mutex>
#include <string>
#include <thread>

#include "push_notification_config_store.h"
#include "push_notification_sender.h"

namespace A2A::Server {

/**
 * @brief Configuration for the default HTTP webhook push-notification sender.
 */
struct HttpPushNotificationSenderConfig {
    /** @brief Allow webhook URLs resolving to loopback/private/link-local addresses.
     *  Default false blocks SSRF targets. Should only be enabled for trusted internal
     *  deployments or loopback tests. */
    bool allowPrivateAddresses = false;
    /** @brief Per-attempt HTTP timeout in milliseconds (default 5000). */
    int timeoutMs = 5000;
    /** @brief Number of retries after the first failed attempt (default 1). */
    int maxRetries = 1;
    /** @brief Base retry delay in milliseconds; scaled linearly by attempt (default 100). */
    int retryDelayMs = 100;
    /** @brief Optional HMAC-SHA256 secret used to sign the request body. */
    std::string signingSecret;
};

/**
 * @brief Validate a webhook URL against scheme, host and SSRF address rules.
 * @param[in] url Webhook URL.
 * @param[in] allowPrivateAddresses Whether private/loopback/link-local resolved
 *            addresses are permitted.
 * @param[out] resolvedAddress Vetted IPv4/IPv6 literal for pinning the connection.
 * @param[out] error Error description on failure.
 * @return true when the URL can be used safely; false otherwise.
 */
bool ValidateWebhookUrl(const std::string& url, bool allowPrivateAddresses,
    std::string& resolvedAddress, std::string& error);

/**
 * @brief Default asynchronous HTTP push-notification sender.
 *
 * Sends StreamResponse JSON payloads ({"task": ...}) to each configured webhook
 * for a task. Delivery happens on a dedicated worker thread so task updates do
 * not block request handling. Supports SSRF protection, bounded retries and
 * optional HMAC-SHA256 request signing.
 */
class HttpPushNotificationSender : public PushNotificationSender {
public:
    explicit HttpPushNotificationSender(std::shared_ptr<PushNotificationConfigStore> configStore,
        HttpPushNotificationSenderConfig config = {});
    ~HttpPushNotificationSender() override;

    HttpPushNotificationSender(const HttpPushNotificationSender&) = delete;
    HttpPushNotificationSender& operator=(const HttpPushNotificationSender&) = delete;

    void SendNotification(const std::shared_ptr<Task>& task) override;

private:
    struct DeliveryTask {
        std::shared_ptr<Task> task;
    };

    std::shared_ptr<PushNotificationConfigStore> configStore_;
    HttpPushNotificationSenderConfig config_;
    std::mutex mutex_;
    std::condition_variable cv_;
    std::deque<std::shared_ptr<Task>> queue_;
    std::atomic<bool> stopping_{false};
    std::thread worker_;

    void Run();
    void Deliver(const Task& task, const PushNotificationConfig& config);
    bool DeliverOnce(const std::string& url, const std::string& payload,
        const PushNotificationConfig& config, const std::string& resolvedAddress,
        std::string& error);
};

} // namespace A2A::Server

#endif
