/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "http_push_notification_sender.h"

#include <arpa/inet.h>
#include <netdb.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <chrono>
#include <cctype>
#include <cstring>
#include <thread>
#include <vector>

#include <curl/curl.h>
#include <nlohmann/json.hpp>
#include <openssl/evp.h>
#include <openssl/hmac.h>

#include "a2a_log.h"
#include "jsonrpc.h"

namespace A2A::Server {

namespace {

constexpr uint8_t IPV4_FIRST_ZERO = 0;
constexpr uint8_t IPV4_FIRST_LOOPBACK = 127;
constexpr uint8_t IPV4_FIRST_PRIVATE_A = 10;
constexpr uint8_t IPV4_FIRST_LINK_LOCAL = 169;
constexpr uint8_t IPV4_SECOND_LINK_LOCAL = 254;
constexpr uint8_t IPV4_FIRST_PRIVATE_B = 172;
constexpr uint8_t IPV4_SECOND_PRIVATE_B_MIN = 16;
constexpr uint8_t IPV4_SECOND_PRIVATE_B_MAX = 31;
constexpr uint8_t IPV4_FIRST_PRIVATE_C = 192;
constexpr uint8_t IPV4_SECOND_PRIVATE_C = 168;
constexpr uint8_t IPV4_MULTICAST_START = 224;
constexpr uint8_t IPV4_FIRST_CGNAT = 100;
constexpr uint8_t IPV4_SECOND_CGNAT_MIN = 64;
constexpr uint8_t IPV4_SECOND_CGNAT_MAX = 127;
constexpr uint8_t IPV4_MASK = 0xFF;
constexpr int IPV4_SHIFT_24 = 24;
constexpr int IPV4_SHIFT_16 = 16;
constexpr int IPV4_SHIFT_8 = 8;
constexpr size_t IPV6_BYTE_LENGTH = 16;
constexpr int IPV6_INDEX_10 = 10;
constexpr int IPV6_INDEX_11 = 11;
constexpr int IPV6_INDEX_12 = 12;
constexpr int IPV6_INDEX_13 = 13;
constexpr int IPV6_INDEX_14 = 14;
constexpr unsigned char IPV6_LOOPBACK_LAST = 1;
constexpr unsigned char IPV6_UNIQUE_LOCAL_PREFIX = 0xFC;
constexpr unsigned char IPV6_UNIQUE_LOCAL_MASK = 0xFE;
constexpr unsigned char IPV6_LINK_LOCAL_FIRST = 0xFE;
constexpr unsigned char IPV6_LINK_LOCAL_SECOND = 0x80;
constexpr unsigned char IPV6_LINK_LOCAL_MASK = 0xC0;
constexpr unsigned char IPV6_MULTICAST_FIRST = 0xFF;
constexpr unsigned char IPV6_MAPPED_PREFIX = 0xFF;
constexpr int DEFAULT_HTTP_PORT = 80;
constexpr int DEFAULT_HTTPS_PORT = 443;
constexpr int MIN_PORT = 1;
constexpr int MAX_PORT = 65535;
constexpr size_t IPV6_BRACKET_END_OFFSET = 1;
constexpr size_t IPV6_PORT_SEPARATOR_OFFSET = 2;
constexpr int DEFAULT_TIMEOUT_MS = 5000;
constexpr int HEX_SHIFT = 4;
constexpr int HEX_MASK = 0xF;
constexpr int HMAC_SHA256_SIZE = 2;
constexpr long HTTP_SUCCESS_MIN = 200;
constexpr long HTTP_SUCCESS_MAX = 300;

bool IsPrivateIpv4(uint32_t address)
{
    const uint8_t octet1 = static_cast<uint8_t>((address >> IPV4_SHIFT_24) & IPV4_MASK);
    const uint8_t octet2 = static_cast<uint8_t>((address >> IPV4_SHIFT_16) & IPV4_MASK);
    if (octet1 == IPV4_FIRST_ZERO || octet1 == IPV4_FIRST_PRIVATE_A || octet1 == IPV4_FIRST_LOOPBACK) {
        return true;
    }
    if (octet1 == IPV4_FIRST_LINK_LOCAL && octet2 == IPV4_SECOND_LINK_LOCAL) {
        return true;
    }
    if (octet1 == IPV4_FIRST_PRIVATE_B &&
        octet2 >= IPV4_SECOND_PRIVATE_B_MIN && octet2 <= IPV4_SECOND_PRIVATE_B_MAX) {
        return true;
    }
    if (octet1 == IPV4_FIRST_PRIVATE_C && octet2 == IPV4_SECOND_PRIVATE_C) {
        return true;
    }
    if (octet1 >= IPV4_MULTICAST_START) {
        return true;
    }
    return octet1 == IPV4_FIRST_CGNAT &&
        octet2 >= IPV4_SECOND_CGNAT_MIN && octet2 <= IPV4_SECOND_CGNAT_MAX;
}

bool IsPrivateIpv6(const std::vector<unsigned char>& bytes)
{
    if (bytes.size() != IPV6_BYTE_LENGTH) {
        return true;
    }
    bool loopback = true;
    for (size_t i = 0; i + 1 < bytes.size(); ++i) {
        if (bytes[i] != 0) {
            loopback = false;
            break;
        }
    }
    if (loopback && bytes.back() == IPV6_LOOPBACK_LAST) {
        return true;
    }
    bool unspecified = true;
    for (const unsigned char value : bytes) {
        if (value != 0) {
            unspecified = false;
            break;
        }
    }
    if (unspecified) {
        return true;
    }
    if ((bytes[0] & IPV6_UNIQUE_LOCAL_MASK) == IPV6_UNIQUE_LOCAL_PREFIX) {
        return true;
    }
    if (bytes[0] == IPV6_LINK_LOCAL_FIRST &&
        (bytes[1] & IPV6_LINK_LOCAL_MASK) == IPV6_LINK_LOCAL_SECOND) {
        return true;
    }
    if (bytes[0] == IPV6_MULTICAST_FIRST) {
        return true;
    }
    bool mapped = true;
    for (int i = 0; i < IPV6_INDEX_10; ++i) {
        if (bytes[static_cast<size_t>(i)] != 0) {
            mapped = false;
            break;
        }
    }
    if (mapped && bytes[IPV6_INDEX_10] == IPV6_MAPPED_PREFIX && bytes[IPV6_INDEX_11] == IPV6_MAPPED_PREFIX) {
        const uint32_t addr = (static_cast<uint32_t>(bytes[IPV6_INDEX_12]) << IPV4_SHIFT_24) |
            (static_cast<uint32_t>(bytes[IPV6_INDEX_13]) << IPV4_SHIFT_16) |
            (static_cast<uint32_t>(bytes[IPV6_INDEX_14]) << IPV4_SHIFT_8) | bytes[IPV6_INDEX_14 + 1];
        return IsPrivateIpv4(addr);
    }
    return false;
}

bool IsPrivateSockaddr(const sockaddr* addr, std::string& literal, std::string& error)
{
    char buffer[INET6_ADDRSTRLEN] = {0};
    if (addr->sa_family == AF_INET) {
        const auto* in = static_cast<const sockaddr_in*>(static_cast<const void*>(addr));
        if (inet_ntop(AF_INET, &in->sin_addr, buffer, sizeof(buffer)) == nullptr) {
            error = "failed to format resolved IPv4 address";
            return true;
        }
        literal = buffer;
        return IsPrivateIpv4(ntohl(in->sin_addr.s_addr));
    }
    if (addr->sa_family == AF_INET6) {
        const auto* in6 = static_cast<const sockaddr_in6*>(static_cast<const void*>(addr));
        if (inet_ntop(AF_INET6, &in6->sin6_addr, buffer, sizeof(buffer)) == nullptr) {
            error = "failed to format resolved IPv6 address";
            return true;
        }
        literal = buffer;
        std::vector<unsigned char> bytes(in6->sin6_addr.s6_addr, in6->sin6_addr.s6_addr + IPV6_BYTE_LENGTH);
        return IsPrivateIpv6(bytes);
    }
    return true;
}

std::string ToLower(std::string value)
{
    std::transform(value.begin(), value.end(), value.begin(),
        [](unsigned char ch) { return static_cast<char>(std::tolower(ch)); });
    return value;
}

bool IsSafeHeaderValue(const std::string& value)
{
    for (const char ch : value) {
        if (ch == '\r' || ch == '\n' || ch == '\0') {
            return false;
        }
    }
    return true;
}

std::string BuildSignature(const std::string& secret, const std::string& payload)
{
    unsigned char digest[EVP_MAX_MD_SIZE] = {0};
    unsigned int digestLen = 0;
    HMAC(EVP_sha256(), secret.data(), static_cast<int>(secret.size()),
        static_cast<const unsigned char*>(static_cast<const void*>(payload.data())), payload.size(),
        digest, &digestLen);
    static constexpr char kHex[] = "0123456789abcdef";
    std::string hex;
    hex.reserve(digestLen * HMAC_SHA256_SIZE);
    for (unsigned int i = 0; i < digestLen; ++i) {
        hex.push_back(kHex[(digest[i] >> HEX_SHIFT) & HEX_MASK]);
        hex.push_back(kHex[digest[i] & HEX_MASK]);
    }
    return hex;
}

struct ParsedUrl {
    std::string scheme;
    std::string host;
    int port = 0;
};

bool ParsePort(const std::string& text, int& port, std::string& error)
{
    try {
        size_t consumed = 0;
        const int value = std::stoi(text, &consumed);
        if (consumed != text.size() || value < MIN_PORT || value > MAX_PORT) {
            error = "webhook URL port out of range";
            return false;
        }
        port = value;
        return true;
    } catch (...) {
        error = "invalid webhook URL port";
        return false;
    }
}

bool ParseHostPort(const std::string& authority, ParsedUrl& parsed, std::string& error)
{
    if (authority.find('@') != std::string::npos) {
        error = "webhook URL userinfo is not allowed";
        return false;
    }
    if (authority.front() == '[') {
        const size_t close = authority.find(']');
        if (close == std::string::npos) {
            error = "invalid IPv6 webhook host";
            return false;
        }
        parsed.host = authority.substr(1, close - 1);
        if (close + IPV6_BRACKET_END_OFFSET < authority.size()) {
            if (authority[close + IPV6_BRACKET_END_OFFSET] != ':') {
                error = "invalid webhook URL authority";
                return false;
            }
            return ParsePort(authority.substr(close + IPV6_PORT_SEPARATOR_OFFSET), parsed.port, error);
        }
        return true;
    }
    const size_t colon = authority.rfind(':');
    if (colon != std::string::npos) {
        parsed.host = authority.substr(0, colon);
        return ParsePort(authority.substr(colon + 1), parsed.port, error);
    }
    parsed.host = authority;
    return true;
}

bool ParseUrl(const std::string& url, ParsedUrl& parsed, std::string& error)
{
    const size_t schemeEnd = url.find("://");
    if (schemeEnd == std::string::npos) {
        error = "webhook URL missing scheme";
        return false;
    }
    parsed.scheme = ToLower(url.substr(0, schemeEnd));
    if (parsed.scheme != "http" && parsed.scheme != "https") {
        error = "webhook URL scheme must be http or https";
        return false;
    }
    const size_t authorityStart = schemeEnd + 3;
    size_t authorityEnd = url.find_first_of("/?#", authorityStart);
    if (authorityEnd == std::string::npos) {
        authorityEnd = url.size();
    }
    const std::string authority = url.substr(authorityStart, authorityEnd - authorityStart);
    if (authority.empty()) {
        error = "webhook URL host is empty";
        return false;
    }
    parsed.port = parsed.scheme == "https" ? DEFAULT_HTTPS_PORT : DEFAULT_HTTP_PORT;
    if (!ParseHostPort(authority, parsed, error)) {
        return false;
    }
    if (parsed.host.empty()) {
        error = "webhook URL host is empty";
        return false;
    }
    return true;
}

bool IsIpLiteral(const std::string& host)
{
    in_addr ipv4{};
    if (inet_pton(AF_INET, host.c_str(), &ipv4) == 1) {
        return true;
    }
    in6_addr ipv6{};
    return inet_pton(AF_INET6, host.c_str(), &ipv6) == 1;
}

std::string BuildResolveEntry(const ParsedUrl& parsed, const std::string& resolvedAddress)
{
    std::string entry = parsed.host + ":" + std::to_string(parsed.port) + ":";
    const bool ipv6Host = parsed.host.find(':') != std::string::npos;
    const bool ipv6Address = resolvedAddress.find(':') != std::string::npos;
    if (ipv6Host || ipv6Address) {
        entry += "[" + resolvedAddress + "]";
    } else {
        entry += resolvedAddress;
    }
    return entry;
}

void AppendAuthHeaders(curl_slist*& headers, const PushNotificationConfig& config)
{
    if (config.token && !config.token->empty() && IsSafeHeaderValue(*config.token)) {
        headers = curl_slist_append(headers, ("X-A2A-Notification-Token: " + *config.token).c_str());
    }
    if (config.authentication) {
        const auto& auth = *config.authentication;
        if (auth.credentials && !auth.credentials->empty() && !auth.schemes.empty()) {
            const std::string& scheme = auth.schemes.front();
            if (!IsSafeHeaderValue(scheme) || !IsSafeHeaderValue(*auth.credentials)) {
                return;
            }
            std::string value = *auth.credentials;
            if (scheme.size() > value.size() ||
                ToLower(value.substr(0, scheme.size())) != ToLower(scheme)) {
                value = scheme + " " + value;
            }
            headers = curl_slist_append(headers, ("Authorization: " + value).c_str());
        }
    }
}

curl_slist* BuildRequestHeaders(const HttpPushNotificationSenderConfig& senderConfig,
    const PushNotificationConfig& config, const std::string& payload)
{
    curl_slist* headers = nullptr;
    headers = curl_slist_append(headers, "Content-Type: application/a2a+json");
    headers = curl_slist_append(headers, "Accept: application/a2a+json");
    headers = curl_slist_append(headers, "Expect:");
    AppendAuthHeaders(headers, config);
    if (!senderConfig.signingSecret.empty()) {
        headers = curl_slist_append(headers,
            ("X-A2A-Signature: sha256=" +
                BuildSignature(senderConfig.signingSecret, payload)).c_str());
    }
    return headers;
}

bool ValidateResponse(CURLcode rc, long status, std::string& error)
{
    if (rc != CURLE_OK) {
        error = std::string("HTTP request failed: ") + curl_easy_strerror(rc);
        return false;
    }
    if (status < HTTP_SUCCESS_MIN || status >= HTTP_SUCCESS_MAX) {
        error = "webhook returned HTTP " + std::to_string(status);
        return false;
    }
    return true;
}

} // namespace

bool ValidateWebhookUrl(const std::string& url, bool allowPrivateAddresses,
    std::string& resolvedAddress, std::string& error)
{
    ParsedUrl parsed;
    if (!ParseUrl(url, parsed, error)) {
        return false;
    }
    addrinfo hints{};
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    addrinfo* results = nullptr;
    const int rc = getaddrinfo(parsed.host.c_str(), nullptr, &hints, &results);
    if (rc != 0 || results == nullptr) {
        error = "webhook host resolution failed";
        if (results != nullptr) {
            freeaddrinfo(results);
        }
        return false;
    }
    bool allowed = false;
    std::string chosen;
    for (addrinfo* item = results; item != nullptr; item = item->ai_next) {
        std::string literal;
        std::string itemError;
        const bool isPrivate = IsPrivateSockaddr(item->ai_addr, literal, itemError);
        if (!itemError.empty()) {
            error = itemError;
            allowed = false;
            chosen.clear();
            break;
        }
        if (!isPrivate || allowPrivateAddresses) {
            if (chosen.empty() || item->ai_family == AF_INET) {
                chosen = literal;
                allowed = true;
            }
        }
    }
    freeaddrinfo(results);
    if (!allowed || chosen.empty()) {
        error = allowPrivateAddresses ? "webhook host resolution produced no usable address"
                                      : "webhook URL resolves to a blocked private/loopback address";
        return false;
    }
    resolvedAddress = chosen;
    return true;
}

HttpPushNotificationSender::HttpPushNotificationSender(
    std::shared_ptr<PushNotificationConfigStore> configStore,
    HttpPushNotificationSenderConfig config)
    : configStore_(std::move(configStore)), config_(std::move(config))
{
    if (config_.timeoutMs <= 0) {
        config_.timeoutMs = DEFAULT_TIMEOUT_MS;
    }
    if (config_.maxRetries < 0) {
        config_.maxRetries = 0;
    }
    if (config_.retryDelayMs < 0) {
        config_.retryDelayMs = 0;
    }
    worker_ = std::thread([this]() { Run(); });
}

HttpPushNotificationSender::~HttpPushNotificationSender()
{
    {
        std::lock_guard<std::mutex> lock(mutex_);
        stopping_.store(true);
    }
    cv_.notify_all();
    if (worker_.joinable()) {
        worker_.join();
    }
}

void HttpPushNotificationSender::SendNotification(const std::shared_ptr<Task>& task)
{
    if (!task || task->id.empty() || stopping_.load()) {
        return;
    }
    auto snapshot = std::make_shared<Task>(*task);
    {
        std::lock_guard<std::mutex> lock(mutex_);
        queue_.push_back(std::move(snapshot));
    }
    cv_.notify_one();
}

void HttpPushNotificationSender::Run()
{
    while (!stopping_.load()) {
        std::shared_ptr<Task> task;
        {
            std::unique_lock<std::mutex> lock(mutex_);
            cv_.wait(lock, [this]() { return stopping_.load() || !queue_.empty(); });
            if (stopping_.load()) {
                return;
            }
            task = std::move(queue_.front());
            queue_.pop_front();
        }
        if (!task || !configStore_) {
            continue;
        }
        std::vector<PushNotificationConfig> configs;
        try {
            configs = configStore_->GetInfo(task->id);
        } catch (const std::exception& e) {
            A2A_LOG(A2A_LOG_LEVEL::WARN, std::string("push notification config lookup failed: ") + e.what());
            continue;
        }
        for (const auto& config : configs) {
            try {
                Deliver(*task, config);
            } catch (const std::exception& e) {
                A2A_LOG(A2A_LOG_LEVEL::WARN, std::string("push notification delivery failed: ") + e.what());
            }
        }
    }
}

void HttpPushNotificationSender::Deliver(const Task& task, const PushNotificationConfig& config)
{
    std::string resolvedAddress;
    std::string validationError;
    if (!ValidateWebhookUrl(config.url, config_.allowPrivateAddresses, resolvedAddress, validationError)) {
        A2A_LOG(A2A_LOG_LEVEL::WARN, "push notification rejected: " + validationError);
        return;
    }
    nlohmann::json payload = nlohmann::json{{"task", task}};
    const std::string body = payload.dump();
    const int attempts = 1 + config_.maxRetries;
    for (int attempt = 0; attempt < attempts && !stopping_.load(); ++attempt) {
        std::string error;
        if (DeliverOnce(config.url, body, config, resolvedAddress, error)) {
            return;
        }
        A2A_LOG(A2A_LOG_LEVEL::WARN, "push notification attempt " + std::to_string(attempt + 1) +
            "/" + std::to_string(attempts) + " failed: " + error);
        if (attempt + 1 < attempts && config_.retryDelayMs > 0) {
            std::this_thread::sleep_for(std::chrono::milliseconds(
                static_cast<long long>(config_.retryDelayMs) * (attempt + 1)));
        }
    }
}

bool HttpPushNotificationSender::DeliverOnce(const std::string& url, const std::string& payload,
    const PushNotificationConfig& config, const std::string& resolvedAddress, std::string& error)
{
    ParsedUrl parsed;
    std::string parseError;
    if (!ParseUrl(url, parsed, parseError)) {
        error = parseError;
        return false;
    }
    CURL* curl = curl_easy_init();
    if (curl == nullptr) {
        error = "failed to initialize HTTP client";
        return false;
    }
    curl_slist* headers = BuildRequestHeaders(config_, config, payload);
    curl_slist* resolveList = nullptr;
    if (!IsIpLiteral(parsed.host)) {
        const std::string resolveEntry = BuildResolveEntry(parsed, resolvedAddress);
        resolveList = curl_slist_append(nullptr, resolveEntry.c_str());
    }
    curl_easy_setopt(curl, CURLOPT_URL, url.c_str());
    curl_easy_setopt(curl, CURLOPT_POST, 1L);
    curl_easy_setopt(curl, CURLOPT_POSTFIELDS, payload.data());
    curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE, static_cast<long>(payload.size()));
    curl_easy_setopt(curl, CURLOPT_HTTPHEADER, headers);
    if (resolveList != nullptr) {
        curl_easy_setopt(curl, CURLOPT_RESOLVE, resolveList);
    }
    curl_easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 0L);
    curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, static_cast<long>(config_.timeoutMs));
    curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT_MS, static_cast<long>(config_.timeoutMs));
    curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L);
#if LIBCURL_VERSION_NUM >= 0x075500
    curl_easy_setopt(curl, CURLOPT_PROTOCOLS_STR, "http,https");
#else
    curl_easy_setopt(curl, CURLOPT_PROTOCOLS, CURLPROTO_HTTP | CURLPROTO_HTTPS);
#endif
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, [](char*, size_t size, size_t nmemb, void*) -> size_t {
        return size * nmemb;
    });
    const CURLcode rc = curl_easy_perform(curl);
    long status = 0;
    curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &status);
    curl_slist_free_all(resolveList);
    curl_slist_free_all(headers);
    curl_easy_cleanup(curl);
    return ValidateResponse(rc, status, error);
}

} // namespace A2A::Server
