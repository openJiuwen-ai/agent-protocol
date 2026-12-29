/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "local_webhook_server.h"

#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <chrono>
#include <cctype>
#include <cstring>

namespace A2A::Server::Test {

namespace {

constexpr int LISTEN_BACKLOG = 8;
constexpr int RECV_TIMEOUT_SECONDS = 3;
constexpr int BUFFER_SIZE = 4096;
constexpr int HEADER_LINE_PREFIX = 15;
constexpr int HTTP_OK = 200;
constexpr int HTTP_BAD_REQUEST = 400;
constexpr size_t HEADER_END_SIZE = 4;

std::string ToLower(std::string value)
{
    std::transform(value.begin(), value.end(), value.begin(),
        [](unsigned char ch) { return static_cast<char>(std::tolower(ch)); });
    return value;
}

size_t FindContentLength(const std::string& headers)
{
    const std::string lower = ToLower(headers);
    const size_t pos = lower.find("content-length:");
    if (pos == std::string::npos) {
        return 0;
    }
    return static_cast<size_t>(std::stoul(headers.substr(pos + HEADER_LINE_PREFIX)));
}

} // namespace

LocalWebhookServer::LocalWebhookServer(std::vector<int> statuses, bool ipv6)
    : statuses_(std::move(statuses)), ipv6_(ipv6)
{
    listenFd_ = socket(ipv6_ ? AF_INET6 : AF_INET, SOCK_STREAM, 0);
    int reuse = 1;
    setsockopt(listenFd_, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
    if (ipv6_) {
        sockaddr_in6 addr{};
        addr.sin6_family = AF_INET6;
        addr.sin6_addr = in6addr_loopback;
        addr.sin6_port = 0;
        sockaddr* sockAddr = static_cast<sockaddr*>(static_cast<void*>(&addr));
        bind(listenFd_, sockAddr, sizeof(addr));
        socklen_t len = sizeof(addr);
        getsockname(listenFd_, sockAddr, &len);
        port_ = ntohs(addr.sin6_port);
    } else {
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        addr.sin_port = 0;
        sockaddr* sockAddr = static_cast<sockaddr*>(static_cast<void*>(&addr));
        bind(listenFd_, sockAddr, sizeof(addr));
        socklen_t len = sizeof(addr);
        getsockname(listenFd_, sockAddr, &len);
        port_ = ntohs(addr.sin_port);
    }
    listen(listenFd_, LISTEN_BACKLOG);
    worker_ = std::thread([this]() { Serve(); });
}

LocalWebhookServer::~LocalWebhookServer()
{
    Stop();
}

void LocalWebhookServer::Stop()
{
    if (stopped_.exchange(true)) {
        return;
    }
    if (listenFd_ >= 0) {
        shutdown(listenFd_, SHUT_RDWR);
        close(listenFd_);
        listenFd_ = -1;
    }
    if (worker_.joinable()) {
        worker_.join();
    }
}

int LocalWebhookServer::Port() const
{
    return port_;
}

bool LocalWebhookServer::WaitForRequests(size_t count, int timeoutMs)
{
    std::unique_lock<std::mutex> lock(mutex_);
    return cv_.wait_for(lock, std::chrono::milliseconds(timeoutMs),
        [this, count]() { return requests_.size() >= count; });
}

std::vector<std::string> LocalWebhookServer::Requests()
{
    std::lock_guard<std::mutex> lock(mutex_);
    return requests_;
}

void LocalWebhookServer::Serve()
{
    while (!stopped_.load()) {
        const int clientFd = accept(listenFd_, nullptr, nullptr);
        if (clientFd < 0) {
            return;
        }
        HandleClient(clientFd);
        close(clientFd);
    }
}

void LocalWebhookServer::HandleClient(int clientFd)
{
    timeval timeout{};
    timeout.tv_sec = RECV_TIMEOUT_SECONDS;
    setsockopt(clientFd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    size_t contentLength = 0;
    size_t bodyStart = 0;
    std::string request = ReadRequest(clientFd, contentLength, bodyStart);
    char buf[BUFFER_SIZE];
    while (request.size() < bodyStart + contentLength) {
        const ssize_t n = recv(clientFd, buf, sizeof(buf), 0);
        if (n <= 0) {
            break;
        }
        request.append(buf, static_cast<size_t>(n));
    }
    int status = HTTP_OK;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        const size_t index = requests_.size();
        if (index < statuses_.size()) {
            status = statuses_[index];
        }
        requests_.push_back(std::move(request));
    }
    cv_.notify_all();
    SendResponse(clientFd, status);
}

std::string LocalWebhookServer::ReadRequest(int clientFd, size_t& contentLength, size_t& bodyStart)
{
    std::string request;
    char buf[BUFFER_SIZE];
    size_t headerEnd = std::string::npos;
    while (headerEnd == std::string::npos) {
        const ssize_t n = recv(clientFd, buf, sizeof(buf), 0);
        if (n <= 0) {
            break;
        }
        request.append(buf, static_cast<size_t>(n));
        headerEnd = request.find("\r\n\r\n");
    }
    if (headerEnd == std::string::npos) {
        contentLength = 0;
        bodyStart = request.size();
        return request;
    }
    contentLength = FindContentLength(request.substr(0, headerEnd));
    bodyStart = headerEnd + HEADER_END_SIZE;
    return request;
}

void LocalWebhookServer::SendResponse(int clientFd, int status)
{
    const char* reason = status == HTTP_OK ? "OK" : "Error";
    const std::string response = "HTTP/1.1 " + std::to_string(status) + " " + reason +
        "\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok";
    send(clientFd, response.data(), response.size(), 0);
}

} // namespace A2A::Server::Test
