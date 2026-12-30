/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#ifndef A2A_TEST_SIGNED_CARD_HTTP_STUB
#define A2A_TEST_SIGNED_CARD_HTTP_STUB

#include <arpa/inet.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <atomic>
#include <cerrno>
#include <cstdint>
#include <mutex>
#include <string>
#include <thread>

namespace A2A::Client {

/** @brief Minimal loopback HTTP server serving one Agent Card document per GET. */
class SignedCardHttpStub {
public:
    static constexpr int listenBacklog = 16;
    static constexpr int pollIntervalMs = 50;
    static constexpr int ioTimeoutSeconds = 2;
    static constexpr size_t readBufferSize = 1024;
    static constexpr size_t maxRequestHeaderSize = 16384;

    SignedCardHttpStub() = default;
    ~SignedCardHttpStub() { Stop(); }

    bool Start()
    {
        listenFd_ = ::socket(AF_INET, SOCK_STREAM, 0);
        if (listenFd_ < 0) {
            return false;
        }
        int reuse = 1;
        ::setsockopt(listenFd_, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        addr.sin_port = 0;
        if (::bind(listenFd_, static_cast<const sockaddr*>(static_cast<const void*>(&addr)), sizeof(addr)) != 0 ||
            ::listen(listenFd_, listenBacklog) != 0) {
            ::close(listenFd_);
            listenFd_ = -1;
            return false;
        }
        socklen_t addrLen = sizeof(addr);
        if (::getsockname(listenFd_, static_cast<sockaddr*>(static_cast<void*>(&addr)), &addrLen) != 0) {
            ::close(listenFd_);
            listenFd_ = -1;
            return false;
        }
        port_ = ntohs(addr.sin_port);
        running_.store(true);
        acceptThread_ = std::thread([this]() { AcceptLoop(); });
        return true;
    }

    void Stop()
    {
        if (running_.exchange(false) && listenFd_ >= 0) {
            ::shutdown(listenFd_, SHUT_RDWR);
        }
        if (acceptThread_.joinable()) {
            acceptThread_.join();
        }
        if (listenFd_ >= 0) {
            ::close(listenFd_);
            listenFd_ = -1;
        }
    }

    void SetBody(const std::string& body)
    {
        std::lock_guard<std::mutex> lock(bodyMutex_);
        body_ = body;
    }

    std::string BaseUrl() const
    {
        return "http://127.0.0.1:" + std::to_string(port_);
    }

    size_t RequestCount() const
    {
        return requestCount_.load();
    }

private:
    void AcceptLoop()
    {
        while (running_.load()) {
            pollfd pfd{};
            pfd.fd = listenFd_;
            pfd.events = POLLIN;
            const int ready = ::poll(&pfd, 1, pollIntervalMs);
            if (ready <= 0) {
                continue;
            }
            const int connFd = ::accept(listenFd_, nullptr, nullptr);
            if (connFd < 0) {
                if (errno == EINTR) {
                    continue;
                }
                break;
            }
            HandleConnection(connFd);
        }
    }

    void HandleConnection(int connFd)
    {
        timeval timeout{};
        timeout.tv_sec = ioTimeoutSeconds;
        ::setsockopt(connFd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
        ::setsockopt(connFd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));

        std::string request;
        char buffer[readBufferSize];
        while (request.find("\r\n\r\n") == std::string::npos && request.size() < maxRequestHeaderSize) {
            const ssize_t received = ::recv(connFd, buffer, readBufferSize, 0);
            if (received <= 0) {
                break;
            }
            request.append(buffer, static_cast<size_t>(received));
        }

        std::string body;
        {
            std::lock_guard<std::mutex> lock(bodyMutex_);
            body = body_;
        }
        ++requestCount_;
        const std::string response = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " +
            std::to_string(body.size()) + "\r\nConnection: close\r\n\r\n" + body;
        size_t sent = 0;
        while (sent < response.size()) {
#ifdef MSG_NOSIGNAL
            const int flags = MSG_NOSIGNAL;
#else
            const int flags = 0;
#endif
            const ssize_t count = ::send(connFd, response.data() + sent, response.size() - sent, flags);
            if (count <= 0) {
                break;
            }
            sent += static_cast<size_t>(count);
        }
        ::shutdown(connFd, SHUT_RDWR);
        ::close(connFd);
    }

    int listenFd_ = -1;
    uint16_t port_ = 0;
    std::atomic<bool> running_{false};
    std::atomic<size_t> requestCount_{0};
    std::mutex bodyMutex_;
    std::string body_;
    std::thread acceptThread_;
};

} // namespace A2A::Client

#endif
