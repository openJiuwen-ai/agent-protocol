/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#ifndef A2A_TEST_LOCAL_WEBHOOK_SERVER_H
#define A2A_TEST_LOCAL_WEBHOOK_SERVER_H

#include <atomic>
#include <condition_variable>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace A2A::Server::Test {

constexpr int DEFAULT_WAIT_TIMEOUT_MS = 3000;

class LocalWebhookServer {
public:
    explicit LocalWebhookServer(std::vector<int> statuses = {200}, bool ipv6 = false);
    ~LocalWebhookServer();

    LocalWebhookServer(const LocalWebhookServer&) = delete;
    LocalWebhookServer& operator=(const LocalWebhookServer&) = delete;

    int Port() const;
    bool WaitForRequests(size_t count, int timeoutMs = DEFAULT_WAIT_TIMEOUT_MS);
    std::vector<std::string> Requests();
    void Stop();

private:
    void Serve();
    void HandleClient(int clientFd);
    std::string ReadRequest(int clientFd, size_t& contentLength, size_t& bodyStart);
    void SendResponse(int clientFd, int status);

    int listenFd_ = -1;
    int port_ = 0;
    bool ipv6_ = false;
    std::vector<int> statuses_;
    std::atomic<bool> stopped_{false};
    std::thread worker_;
    std::mutex mutex_;
    std::condition_variable cv_;
    std::vector<std::string> requests_;
};

} // namespace A2A::Server::Test

#endif
