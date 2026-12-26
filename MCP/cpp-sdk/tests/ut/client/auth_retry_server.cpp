/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "auth_retry_server.h"

#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <cctype>
#include <chrono>
#include <nlohmann/json.hpp>

#include "shared/http_common.h"

namespace Mcp::Test {

namespace {

constexpr int LISTEN_BACKLOG = 8;
constexpr int RECV_TIMEOUT_SECONDS = 3;
constexpr int BUFFER_SIZE = 4096;
constexpr size_t CONTENT_LENGTH_PREFIX_SIZE = 15;
constexpr size_t HEADER_END_SIZE = 4;
constexpr int HTTP_NOT_FOUND = 404;
constexpr int JSON_RPC_ERROR_ID = 0;
constexpr int JSON_RPC_REQUEST_ID = 1;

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
    return static_cast<size_t>(std::stoul(headers.substr(pos + CONTENT_LENGTH_PREFIX_SIZE)));
}

bool ReadHttpRequest(int clientFd, std::string& method, std::string& path,
    std::string& headers, std::string& body)
{
    std::string request;
    char buf[BUFFER_SIZE];
    size_t headerEnd = std::string::npos;
    while (headerEnd == std::string::npos) {
        const ssize_t n = recv(clientFd, buf, sizeof(buf), 0);
        if (n <= 0) {
            return false;
        }
        request.append(buf, static_cast<size_t>(n));
        headerEnd = request.find("\r\n\r\n");
    }
    headers = request.substr(0, headerEnd);
    const size_t lineEnd = headers.find("\r\n");
    const std::string requestLine = headers.substr(0, lineEnd);
    const size_t firstSpace = requestLine.find(' ');
    const size_t secondSpace = requestLine.find(' ', firstSpace + 1);
    if (firstSpace == std::string::npos || secondSpace == std::string::npos) {
        return false;
    }
    method = requestLine.substr(0, firstSpace);
    path = requestLine.substr(firstSpace + 1, secondSpace - firstSpace - 1);
    const size_t contentLength = FindContentLength(headers);
    const size_t bodyStart = headerEnd + HEADER_END_SIZE;
    while (request.size() < bodyStart + contentLength) {
        const ssize_t n = recv(clientFd, buf, sizeof(buf), 0);
        if (n <= 0) {
            break;
        }
        request.append(buf, static_cast<size_t>(n));
    }
    body = request.size() >= bodyStart + contentLength
        ? request.substr(bodyStart, contentLength) : request.substr(bodyStart);
    return true;
}

void SendHttpResponse(int clientFd, int status, const std::string& body)
{
    std::string reason = "Not Found";
    if (status == Http::HTTP_STATUS_OK) {
        reason = "OK";
    } else if (status == Http::HTTP_STATUS_UNAUTHORIZED) {
        reason = "Unauthorized";
    }
    const std::string response = "HTTP/1.1 " + std::to_string(status) + " " + reason +
        "\r\nContent-Type: application/json\r\nContent-Length: " +
        std::to_string(body.size()) + "\r\nConnection: close\r\n\r\n" + body;
    send(clientFd, response.data(), response.size(), 0);
}

std::string BuildJsonRpcResponse(const std::string& requestBody)
{
    nlohmann::json id = JSON_RPC_REQUEST_ID;
    try {
        const nlohmann::json request = nlohmann::json::parse(requestBody);
        if (request.contains("id")) {
            id = request.at("id");
        }
    } catch (const std::exception&) {
        id = JSON_RPC_ERROR_ID;
    }
    nlohmann::json response;
    response["jsonrpc"] = "2.0";
    response["id"] = id;
    response["result"] = nlohmann::json{{"content", nlohmann::json::array()}, {"isError", false}};
    return response.dump();
}

} // namespace

AuthRetryServer::AuthRetryServer()
{
    listenFd_ = socket(AF_INET, SOCK_STREAM, 0);
    int reuse = 1;
    setsockopt(listenFd_, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;
    sockaddr* sockAddr = static_cast<sockaddr*>(static_cast<void*>(&addr));
    bind(listenFd_, sockAddr, sizeof(addr));
    socklen_t len = sizeof(addr);
    getsockname(listenFd_, sockAddr, &len);
    port_ = ntohs(addr.sin_port);
    listen(listenFd_, LISTEN_BACKLOG);
    worker_ = std::thread([this]() { Serve(); });
}

AuthRetryServer::~AuthRetryServer()
{
    stopped_.store(true);
    shutdown(listenFd_, SHUT_RDWR);
    close(listenFd_);
    if (worker_.joinable()) {
        worker_.join();
    }
}

std::string AuthRetryServer::Endpoint() const
{
    return "http://127.0.0.1:" + std::to_string(port_) + "/mcp";
}

std::string AuthRetryServer::TokenEndpoint() const
{
    return "http://127.0.0.1:" + std::to_string(port_) + "/token";
}

bool AuthRetryServer::WaitForRequests(size_t count, int timeoutMs)
{
    std::unique_lock<std::mutex> lock(mutex_);
    return cv_.wait_for(lock, std::chrono::milliseconds(timeoutMs),
        [this, count]() { return requests_.size() >= count; });
}

std::vector<std::string> AuthRetryServer::Requests()
{
    std::lock_guard<std::mutex> lock(mutex_);
    return requests_;
}

int AuthRetryServer::TokenRequestCount()
{
    std::lock_guard<std::mutex> lock(mutex_);
    return tokenRequestCount_;
}

void AuthRetryServer::Serve()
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

void AuthRetryServer::HandleClient(int clientFd)
{
    timeval timeout{};
    timeout.tv_sec = RECV_TIMEOUT_SECONDS;
    setsockopt(clientFd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    std::string method;
    std::string path;
    std::string headers;
    std::string body;
    if (!ReadHttpRequest(clientFd, method, path, headers, body)) {
        return;
    }
    if (method == "POST" && path == "/token") {
        HandleTokenRequest(clientFd);
        return;
    }
    if (method == "POST" && path == "/mcp") {
        HandleMcpRequest(clientFd, headers + "\r\n\r\n" + body, body);
        return;
    }
    SendHttpResponse(clientFd, HTTP_NOT_FOUND, "{\"error\":\"not_found\"}");
}

void AuthRetryServer::HandleTokenRequest(int clientFd)
{
    {
        std::lock_guard<std::mutex> lock(mutex_);
        ++tokenRequestCount_;
    }
    SendHttpResponse(clientFd, Http::HTTP_STATUS_OK,
        "{\"access_token\":\"at-refreshed\",\"token_type\":\"Bearer\",\"expires_in\":3600}");
}

void AuthRetryServer::HandleMcpRequest(int clientFd, const std::string& rawRequest,
    const std::string& body)
{
    bool unauthorized = false;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        requests_.push_back(rawRequest);
        unauthorized = requests_.size() == 1;
    }
    cv_.notify_all();
    if (unauthorized) {
        SendHttpResponse(clientFd, Http::HTTP_STATUS_UNAUTHORIZED, "");
        return;
    }
    SendHttpResponse(clientFd, Http::HTTP_STATUS_OK, BuildJsonRpcResponse(body));
}

} // namespace Mcp::Test
