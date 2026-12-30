/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "loopback_card_server.h"

#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

namespace A2A::Client::Test {

namespace {

constexpr int RECV_TIMEOUT_SECONDS = 5;
constexpr int LISTEN_BACKLOG = 1;
constexpr int BUFFER_SIZE = 4096;
constexpr int HTTP_OK = 200;
constexpr const char* CARD_JSON =
    R"({"name":"Header Test Agent","description":"header test","version":"1.0.0",)"
    R"("capabilities":{"streaming":false,"pushNotifications":false,"extendedAgentCard":false},)"
    R"("defaultInputModes":["text/plain"],"defaultOutputModes":["text/plain"],"skills":[],)"
    R"("supportedInterfaces":[{"url":"http://127.0.0.1:1/jsonrpc","protocolBinding":"JSONRPC",)"
    R"("protocolVersion":"1.0"}]})";

} // namespace

LoopbackCardServer::~LoopbackCardServer()
{
    Stop();
}

bool LoopbackCardServer::Start(const std::string& header)
{
    expectedHeader_ = header;
    if (!InitListener()) {
        return false;
    }
    worker_ = std::thread([this]() { ServeOne(); });
    return true;
}

uint16_t LoopbackCardServer::Port() const
{
    return port_;
}

bool LoopbackCardServer::HeaderSeen() const
{
    return headerSeen_.load();
}

void LoopbackCardServer::Stop()
{
    CloseListener();
    if (worker_.joinable()) {
        worker_.join();
    }
}

bool LoopbackCardServer::InitListener()
{
    listenFd_ = socket(AF_INET, SOCK_STREAM, 0);
    if (listenFd_ < 0) {
        return false;
    }
    int reuse = 1;
    setsockopt(listenFd_, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;
    sockaddr* sockAddr = static_cast<sockaddr*>(static_cast<void*>(&addr));
    if (bind(listenFd_, sockAddr, sizeof(addr)) < 0) {
        CloseListener();
        return false;
    }
    socklen_t len = sizeof(addr);
    if (getsockname(listenFd_, sockAddr, &len) < 0 || listen(listenFd_, LISTEN_BACKLOG) < 0) {
        CloseListener();
        return false;
    }
    port_ = ntohs(addr.sin_port);
    return true;
}

void LoopbackCardServer::CloseListener()
{
    if (listenFd_ >= 0) {
        shutdown(listenFd_, SHUT_RDWR);
        close(listenFd_);
        listenFd_ = -1;
    }
}

void LoopbackCardServer::ServeOne()
{
    const int clientFd = accept(listenFd_, nullptr, nullptr);
    if (clientFd < 0) {
        return;
    }
    timeval timeout{};
    timeout.tv_sec = RECV_TIMEOUT_SECONDS;
    setsockopt(clientFd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    std::string request;
    char buf[BUFFER_SIZE];
    while (request.find("\r\n\r\n") == std::string::npos) {
        const ssize_t n = recv(clientFd, buf, sizeof(buf), 0);
        if (n <= 0) {
            break;
        }
        request.append(buf, static_cast<size_t>(n));
    }
    headerSeen_.store(request.find(expectedHeader_) != std::string::npos);
    SendResponse(clientFd);
    close(clientFd);
}

void LoopbackCardServer::SendResponse(int clientFd)
{
    const std::string body(CARD_JSON);
    const std::string response = "HTTP/1.1 " + std::to_string(HTTP_OK) +
        " OK\r\nContent-Type: application/json\r\nContent-Length: " +
        std::to_string(body.size()) + "\r\nConnection: close\r\n\r\n" + body;
    size_t sent = 0;
    while (sent < response.size()) {
        const ssize_t n = send(clientFd, response.data() + sent, response.size() - sent, 0);
        if (n <= 0) {
            break;
        }
        sent += static_cast<size_t>(n);
    }
}

} // namespace A2A::Client::Test
