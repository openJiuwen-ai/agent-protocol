/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#ifndef A2A_TEST_LOOPBACK_CARD_SERVER_H
#define A2A_TEST_LOOPBACK_CARD_SERVER_H

#include <atomic>
#include <cstdint>
#include <string>
#include <thread>

namespace A2A::Client::Test {

class LoopbackCardServer {
public:
    ~LoopbackCardServer();

    bool Start(const std::string& header);
    uint16_t Port() const;
    bool HeaderSeen() const;

private:
    bool InitListener();
    void CloseListener();
    void Stop();
    void ServeOne();
    static void SendResponse(int clientFd);

    int listenFd_ = -1;
    uint16_t port_ = 0;
    std::atomic<bool> headerSeen_{false};
    std::string expectedHeader_;
    std::thread worker_;
};

} // namespace A2A::Client::Test

#endif
