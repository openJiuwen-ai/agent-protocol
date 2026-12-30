/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "oauth_mock_server.h"

#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <cctype>

namespace Mcp::Test {

namespace {

constexpr int LISTEN_BACKLOG = 16;
constexpr int RECV_TIMEOUT_SECONDS = 3;
constexpr int BUFFER_SIZE = 4096;
constexpr size_t CONTENT_LENGTH_PREFIX_SIZE = 15;
constexpr size_t HEADER_END_SIZE = 4;
constexpr int HTTP_OK = 200;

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

std::string ExtractQueryParam(const std::string& url, const std::string& name)
{
    const size_t queryPos = url.find('?');
    if (queryPos == std::string::npos) {
        return "";
    }
    std::string query = url.substr(queryPos + 1);
    size_t start = 0;
    while (start < query.size()) {
        const size_t amp = query.find('&', start);
        const std::string pair = query.substr(
            start, amp == std::string::npos ? std::string::npos : amp - start);
        const size_t eq = pair.find('=');
        if (eq != std::string::npos && pair.substr(0, eq) == name) {
            return pair.substr(eq + 1);
        }
        if (amp == std::string::npos) {
            break;
        }
        start = amp + 1;
    }
    return "";
}

std::string TokenResponse(const std::string& body)
{
    const std::string grant = ExtractQueryParam("?" + body, "grant_type");
    if (grant == "authorization_code") {
        return "{\"access_token\":\"at-1\",\"token_type\":\"Bearer\","
            "\"expires_in\":3600,\"refresh_token\":\"rt-1\"}";
    }
    if (grant == "refresh_token") {
        return "{\"access_token\":\"at-refreshed\",\"token_type\":\"Bearer\","
            "\"expires_in\":3600}";
    }
    if (grant == "client_credentials") {
        return "{\"access_token\":\"at-client\",\"token_type\":\"Bearer\","
            "\"expires_in\":3600}";
    }
    return "{\"error\":\"unsupported_grant_type\"}";
}

void SendHttpResponse(int clientFd, const std::string& responseBody)
{
    const std::string response = "HTTP/1.1 " + std::to_string(HTTP_OK) +
        " OK\r\nContent-Type: application/json\r\nContent-Length: " +
        std::to_string(responseBody.size()) + "\r\nConnection: close\r\n\r\n" + responseBody;
    send(clientFd, response.data(), response.size(), 0);
}

} // namespace

OAuthMockServer::OAuthMockServer(std::string resourceUrl) : resourceUrl_(std::move(resourceUrl))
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
    metadataIssuer_ = BaseUrl();
    listen(listenFd_, LISTEN_BACKLOG);
    worker_ = std::thread([this]() { Serve(); });
}

OAuthMockServer::~OAuthMockServer()
{
    stopped_.store(true);
    shutdown(listenFd_, SHUT_RDWR);
    close(listenFd_);
    if (worker_.joinable()) {
        worker_.join();
    }
}

int OAuthMockServer::Port() const
{
    return port_;
}

std::string OAuthMockServer::BaseUrl() const
{
    return "http://127.0.0.1:" + std::to_string(port_);
}

void OAuthMockServer::SetResourceUrl(std::string url)
{
    std::lock_guard<std::mutex> lock(mutex_);
    resourceUrl_ = std::move(url);
}

void OAuthMockServer::SetMetadataIssuer(std::string issuer)
{
    std::lock_guard<std::mutex> lock(mutex_);
    metadataIssuer_ = std::move(issuer);
}

int OAuthMockServer::TokenRequestCount()
{
    std::lock_guard<std::mutex> lock(mutex_);
    return static_cast<int>(tokenRequests_.size());
}

std::vector<std::string> OAuthMockServer::TokenRequests()
{
    std::lock_guard<std::mutex> lock(mutex_);
    return tokenRequests_;
}

void OAuthMockServer::Serve()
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

void OAuthMockServer::HandleClient(int clientFd)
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
    SendHttpResponse(clientFd, RouteRequest(method, path, body));
}

std::string OAuthMockServer::RouteRequest(const std::string& method, const std::string& path,
    const std::string& body)
{
    if (method == "GET" && path.find("/.well-known/oauth-protected-resource") == 0) {
        std::string resource;
        {
            std::lock_guard<std::mutex> lock(mutex_);
            resource = resourceUrl_;
        }
        return "{\"resource\":\"" + resource +
            "\",\"authorization_servers\":[\"" + BaseUrl() + "\"]}";
    }
    if (method == "GET" && path.find("/.well-known/oauth-authorization-server") == 0) {
        std::string issuer;
        {
            std::lock_guard<std::mutex> lock(mutex_);
            issuer = metadataIssuer_;
        }
        std::string issuerPath;
        if (issuer.rfind(BaseUrl(), 0) == 0) {
            issuerPath = issuer.substr(BaseUrl().size());
            while (!issuerPath.empty() && issuerPath.back() == '/') {
                issuerPath.pop_back();
            }
        }
        const std::string expectedPath = "/.well-known/oauth-authorization-server" + issuerPath;
        if (path != expectedPath) {
            return "{\"error\":\"not_found\"}";
        }
        return "{\"issuer\":\"" + issuer +
            "\",\"authorization_endpoint\":\"" + BaseUrl() +
            "/authorize\",\"token_endpoint\":\"" + BaseUrl() + "/token\"}";
    }
    if (method == "POST" && path == "/token") {
        {
            std::lock_guard<std::mutex> lock(mutex_);
            tokenRequests_.push_back(body);
        }
        return TokenResponse(body);
    }
    return "{\"error\":\"not_found\"}";
}

} // namespace Mcp::Test
