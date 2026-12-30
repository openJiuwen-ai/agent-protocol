/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "mcp_auth.h"

#include <curl/curl.h>
#include <openssl/evp.h>
#include <openssl/rand.h>
#include <openssl/sha.h>

#include <algorithm>
#include <chrono>
#include <cctype>
#include <cstdint>
#include <ctime>
#include <map>
#include <mutex>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

#include "mcp_log.h"
#include "shared/http_common.h"

namespace Mcp {

namespace {

constexpr size_t BASE64_GROUP_SIZE = 3;
constexpr uint32_t BASE64_MASK = 63;
constexpr int BASE64_SHIFT_18 = 18;
constexpr int BASE64_SHIFT_16 = 16;
constexpr int BASE64_SHIFT_12 = 12;
constexpr int BASE64_SHIFT_8 = 8;
constexpr int BASE64_SHIFT_6 = 6;
constexpr int HEX_SHIFT = 4;
constexpr uint32_t HEX_MASK = 0xF;
constexpr size_t PKCE_VERIFIER_BYTES = 32;
constexpr long HTTP_SUCCESS_MIN = 200;
constexpr long HTTP_SUCCESS_MAX = 300;
constexpr long HTTP_NOT_FOUND = 404;

std::string Base64UrlEncode(const std::vector<unsigned char>& data)
{
    static constexpr char kAlphabet[] =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    std::string out;
    size_t i = 0;
    while (i + BASE64_GROUP_SIZE <= data.size()) {
        const uint32_t v = (static_cast<uint32_t>(data[i]) << BASE64_SHIFT_16) |
            (static_cast<uint32_t>(data[i + 1]) << BASE64_SHIFT_8) | data[i + 2];
        out.push_back(kAlphabet[(v >> BASE64_SHIFT_18) & BASE64_MASK]);
        out.push_back(kAlphabet[(v >> BASE64_SHIFT_12) & BASE64_MASK]);
        out.push_back(kAlphabet[(v >> BASE64_SHIFT_6) & BASE64_MASK]);
        out.push_back(kAlphabet[v & BASE64_MASK]);
        i += BASE64_GROUP_SIZE;
    }
    if (i < data.size()) {
        uint32_t v = static_cast<uint32_t>(data[i]) << BASE64_SHIFT_16;
        if (i + 1 < data.size()) {
            v |= static_cast<uint32_t>(data[i + 1]) << BASE64_SHIFT_8;
        }
        out.push_back(kAlphabet[(v >> BASE64_SHIFT_18) & BASE64_MASK]);
        out.push_back(kAlphabet[(v >> BASE64_SHIFT_12) & BASE64_MASK]);
        if (i + 1 < data.size()) {
            out.push_back(kAlphabet[(v >> BASE64_SHIFT_6) & BASE64_MASK]);
        }
    }
    return out;
}

std::string Base64Encode(const std::string& data)
{
    static constexpr char kAlphabet[] =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string out;
    size_t i = 0;
    while (i + BASE64_GROUP_SIZE <= data.size()) {
        const uint32_t v =
            (static_cast<uint32_t>(static_cast<unsigned char>(data[i])) << BASE64_SHIFT_16) |
            (static_cast<uint32_t>(static_cast<unsigned char>(data[i + 1])) << BASE64_SHIFT_8) |
            static_cast<unsigned char>(data[i + 2]);
        out.push_back(kAlphabet[(v >> BASE64_SHIFT_18) & BASE64_MASK]);
        out.push_back(kAlphabet[(v >> BASE64_SHIFT_12) & BASE64_MASK]);
        out.push_back(kAlphabet[(v >> BASE64_SHIFT_6) & BASE64_MASK]);
        out.push_back(kAlphabet[v & BASE64_MASK]);
        i += BASE64_GROUP_SIZE;
    }
    if (i < data.size()) {
        uint32_t v = static_cast<uint32_t>(static_cast<unsigned char>(data[i])) << BASE64_SHIFT_16;
        if (i + 1 < data.size()) {
            v |= static_cast<uint32_t>(static_cast<unsigned char>(data[i + 1])) << BASE64_SHIFT_8;
        }
        out.push_back(kAlphabet[(v >> BASE64_SHIFT_18) & BASE64_MASK]);
        out.push_back(kAlphabet[(v >> BASE64_SHIFT_12) & BASE64_MASK]);
        if (i + 1 < data.size()) {
            out.push_back(kAlphabet[(v >> BASE64_SHIFT_6) & BASE64_MASK]);
            out.push_back('=');
        } else {
            out.push_back('=');
            out.push_back('=');
        }
    }
    return out;
}

std::string UrlEncode(const std::string& value)
{
    static constexpr char kHex[] = "0123456789ABCDEF";
    std::string out;
    for (const unsigned char ch : value) {
        if (std::isalnum(ch) || ch == '-' || ch == '_' || ch == '.' || ch == '~') {
            out.push_back(static_cast<char>(ch));
        } else {
            out.push_back('%');
            out.push_back(kHex[(ch >> HEX_SHIFT) & HEX_MASK]);
            out.push_back(kHex[ch & HEX_MASK]);
        }
    }
    return out;
}

std::string GenerateCodeVerifier()
{
    unsigned char randomBytes[PKCE_VERIFIER_BYTES];
    if (RAND_bytes(randomBytes, sizeof(randomBytes)) != 1) {
        throw std::runtime_error("failed to generate PKCE verifier");
    }
    return Base64UrlEncode(
        std::vector<unsigned char>(randomBytes, randomBytes + sizeof(randomBytes)));
}

std::string PkceChallenge(const std::string& verifier)
{
    unsigned char digest[SHA256_DIGEST_LENGTH];
    SHA256(static_cast<const unsigned char*>(static_cast<const void*>(verifier.data())),
        verifier.size(), digest);
    return Base64UrlEncode(std::vector<unsigned char>(digest, digest + SHA256_DIGEST_LENGTH));
}

bool IsLoopbackHost(const std::string& url)
{
    const size_t scheme = url.find("://");
    if (scheme == std::string::npos) {
        return false;
    }
    std::string rest = url.substr(scheme + 3);
    const size_t slash = rest.find('/');
    if (slash != std::string::npos) {
        rest = rest.substr(0, slash);
    }
    const size_t colon = rest.rfind(':');
    if (colon != std::string::npos && rest.find(':') == colon) {
        rest = rest.substr(0, colon);
    }
    std::transform(rest.begin(), rest.end(), rest.begin(),
        [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    return rest == "localhost" || rest == "127.0.0.1" || rest == "::1" || rest == "[::1]";
}

void ValidateEndpointUrl(const std::string& url, bool allowInsecureHttp, const char* kind)
{
    const size_t scheme = url.find("://");
    if (scheme == std::string::npos) {
        throw std::runtime_error(std::string(kind) + " URL is invalid");
    }
    std::string proto = url.substr(0, scheme);
    std::transform(proto.begin(), proto.end(), proto.begin(),
        [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    if (proto == "https") {
        return;
    }
    if (proto == "http" && allowInsecureHttp && IsLoopbackHost(url)) {
        return;
    }
    throw std::runtime_error(std::string(kind) + " URL must use https" +
        (allowInsecureHttp ? " (http allowed only for loopback with allowInsecureHttp)" : ""));
}

struct HttpResult {
    long status = 0;
    std::string body;
};

curl_write_callback MakeWriteFunction()
{
    return [](auto* data, auto size, auto nmemb, auto userData) -> size_t {
        const size_t total = size * nmemb;
        static_cast<std::string*>(userData)->append(data, total);
        return total;
    };
}

HttpResult HttpGet(const std::string& url, long timeoutMs, bool allowInsecureHttp)
{
    ValidateEndpointUrl(url, allowInsecureHttp, "discovery");
    CURL* curl = curl_easy_init();
    if (curl == nullptr) {
        throw std::runtime_error("failed to initialize OAuth HTTP client");
    }
    HttpResult result;
    curl_slist* headers = nullptr;
    headers = curl_slist_append(headers, "Accept: application/json");
    curl_easy_setopt(curl, CURLOPT_URL, url.c_str());
    curl_easy_setopt(curl, CURLOPT_HTTPHEADER, headers);
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, MakeWriteFunction());
    curl_easy_setopt(curl, CURLOPT_WRITEDATA, &result.body);
    curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, timeoutMs);
    curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L);
    curl_easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 0L);
    curl_easy_setopt(curl, CURLOPT_PROTOCOLS_STR, "http,https");
    const CURLcode rc = curl_easy_perform(curl);
    curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &result.status);
    curl_slist_free_all(headers);
    curl_easy_cleanup(curl);
    if (rc != CURLE_OK) {
        throw std::runtime_error(std::string("OAuth discovery request failed: ") + curl_easy_strerror(rc));
    }
    return result;
}

HttpResult HttpPostForm(const std::string& url, const std::string& form,
    const std::map<std::string, std::string>& extraHeaders, long timeoutMs, bool allowInsecureHttp)
{
    ValidateEndpointUrl(url, allowInsecureHttp, "token endpoint");
    CURL* curl = curl_easy_init();
    if (curl == nullptr) {
        throw std::runtime_error("failed to initialize OAuth HTTP client");
    }
    HttpResult result;
    curl_slist* headers = nullptr;
    headers = curl_slist_append(headers, "Content-Type: application/x-www-form-urlencoded");
    headers = curl_slist_append(headers, "Accept: application/json");
    for (const auto& [name, value] : extraHeaders) {
        headers = curl_slist_append(headers, (name + ": " + value).c_str());
    }
    curl_easy_setopt(curl, CURLOPT_URL, url.c_str());
    curl_easy_setopt(curl, CURLOPT_POST, 1L);
    curl_easy_setopt(curl, CURLOPT_POSTFIELDS, form.data());
    curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE, static_cast<long>(form.size()));
    curl_easy_setopt(curl, CURLOPT_HTTPHEADER, headers);
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, MakeWriteFunction());
    curl_easy_setopt(curl, CURLOPT_WRITEDATA, &result.body);
    curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, timeoutMs);
    curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L);
    curl_easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 0L);
    curl_easy_setopt(curl, CURLOPT_PROTOCOLS_STR, "http,https");
    const CURLcode rc = curl_easy_perform(curl);
    curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &result.status);
    curl_slist_free_all(headers);
    curl_easy_cleanup(curl);
    if (rc != CURLE_OK) {
        throw std::runtime_error(std::string("OAuth token request failed: ") + curl_easy_strerror(rc));
    }
    return result;
}

std::string StripTrailingSlash(std::string value)
{
    while (!value.empty() && value.back() == '/') {
        value.pop_back();
    }
    return value;
}

std::string OriginOf(const std::string& url)
{
    const size_t scheme = url.find("://");
    if (scheme == std::string::npos) {
        throw std::runtime_error("invalid URL");
    }
    const size_t pathStart = url.find('/', scheme + 3);
    return pathStart == std::string::npos ? url : url.substr(0, pathStart);
}

std::string PathOf(const std::string& url)
{
    const size_t scheme = url.find("://");
    if (scheme == std::string::npos) {
        return "";
    }
    const size_t pathStart = url.find('/', scheme + 3);
    if (pathStart == std::string::npos) {
        return "";
    }
    std::string path = url.substr(pathStart);
    const size_t query = path.find_first_of("?#");
    if (query != std::string::npos) {
        path = path.substr(0, query);
    }
    return StripTrailingSlash(path);
}

} // namespace

struct OAuth2AuthProvider::Impl {
    explicit Impl(OAuth2Config cfg) : config(std::move(cfg))
    {
        if (!config.accessToken.empty()) {
            accessToken = config.accessToken;
            expiresAt = config.expiresAtEpochSeconds;
        }
    }

    OAuth2Config config;
    std::mutex mutex;
    std::string accessToken;
    long expiresAt = 0;
    std::string refreshToken;
    std::string authorizationEndpoint;
    std::string tokenEndpoint;
    std::string codeVerifier;
    std::string lastError;

    void DiscoverLocked()
    {
        if (tokenEndpoint.empty() && !config.tokenEndpoint.empty()) {
            tokenEndpoint = config.tokenEndpoint;
        }
        if (authorizationEndpoint.empty() && !config.authorizationEndpoint.empty()) {
            authorizationEndpoint = config.authorizationEndpoint;
        }
        if (tokenEndpoint.empty() && !config.resourceUrl.empty()) {
            const std::string prmUrl = OriginOf(config.resourceUrl) +
                "/.well-known/oauth-protected-resource" + PathOf(config.resourceUrl);
            const HttpResult prm = HttpGet(prmUrl, config.httpTimeoutMs, config.allowInsecureHttp);
            if (prm.status < HTTP_SUCCESS_MIN || prm.status >= HTTP_SUCCESS_MAX) {
                throw std::runtime_error("protected resource metadata request failed with HTTP " +
                    std::to_string(prm.status));
            }
            nlohmann::json metadata;
            try {
                metadata = nlohmann::json::parse(prm.body);
            } catch (const std::exception&) {
                throw std::runtime_error("protected resource metadata is not valid JSON");
            }
            if (metadata.contains("resource") && metadata["resource"].is_string() &&
                metadata["resource"].get<std::string>() != config.resourceUrl) {
                throw std::runtime_error("protected resource metadata resource mismatch");
            }
            std::string issuer;
            if (metadata.contains("authorization_servers") && metadata["authorization_servers"].is_array() &&
                !metadata["authorization_servers"].empty() &&
                metadata["authorization_servers"][0].is_string()) {
                issuer = metadata["authorization_servers"][0].get<std::string>();
            } else if (!config.authorizationServer.empty()) {
                issuer = config.authorizationServer;
            } else {
                throw std::runtime_error("protected resource metadata missing authorization_servers");
            }
            FetchAuthorizationServerMetadataLocked(issuer);
        } else if (tokenEndpoint.empty() && !config.authorizationServer.empty()) {
            FetchAuthorizationServerMetadataLocked(config.authorizationServer);
        }
        if (tokenEndpoint.empty()) {
            throw std::runtime_error("OAuth token endpoint is not configured or discoverable");
        }
    }

    void FetchAuthorizationServerMetadataLocked(const std::string& issuer)
    {
        // RFC 8414 section 3 inserts the well-known suffix between authority and
        // issuer path: https://host/.well-known/oauth-authorization-server/path.
        const std::string issuerPath = PathOf(issuer);
        const std::string metadataUrl = OriginOf(issuer) +
            "/.well-known/oauth-authorization-server" + issuerPath;
        HttpResult res = HttpGet(metadataUrl, config.httpTimeoutMs, config.allowInsecureHttp);
        if (res.status == HTTP_NOT_FOUND && !issuerPath.empty()) {
            // Compatibility fallback for servers that append the suffix to the path.
            const std::string legacyUrl = StripTrailingSlash(issuer) +
                "/.well-known/oauth-authorization-server";
            res = HttpGet(legacyUrl, config.httpTimeoutMs, config.allowInsecureHttp);
        }
        if (res.status < HTTP_SUCCESS_MIN || res.status >= HTTP_SUCCESS_MAX) {
            throw std::runtime_error("authorization server metadata request failed with HTTP " +
                std::to_string(res.status));
        }
        nlohmann::json metadata;
        try {
            metadata = nlohmann::json::parse(res.body);
        } catch (const std::exception&) {
            throw std::runtime_error("authorization server metadata is not valid JSON");
        }
        if (!metadata.contains("issuer") || !metadata["issuer"].is_string() ||
            StripTrailingSlash(metadata["issuer"].get<std::string>()) != StripTrailingSlash(issuer)) {
            throw std::runtime_error("authorization server metadata issuer mismatch");
        }
        if (!metadata.contains("token_endpoint") || !metadata["token_endpoint"].is_string()) {
            throw std::runtime_error("authorization server metadata missing token_endpoint");
        }
        tokenEndpoint = metadata["token_endpoint"].get<std::string>();
        if (authorizationEndpoint.empty() && metadata.contains("authorization_endpoint") &&
            metadata["authorization_endpoint"].is_string()) {
            authorizationEndpoint = metadata["authorization_endpoint"].get<std::string>();
        }
    }

    bool CanRefreshLocked() const
    {
        return !refreshToken.empty() ||
            (!config.clientId.empty() && !config.clientSecret.empty()) ||
            (!config.authorizationCode.empty() && !config.clientId.empty());
    }

    void BuildTokenFormLocked(std::string& form, std::string& grantType)
    {
        if (!refreshToken.empty()) {
            grantType = "refresh_token";
            form = "grant_type=refresh_token&refresh_token=" + UrlEncode(refreshToken);
        } else if (!config.authorizationCode.empty() && !config.clientId.empty()) {
            grantType = "authorization_code";
            form = "grant_type=authorization_code&code=" + UrlEncode(config.authorizationCode);
            form += "&redirect_uri=" + UrlEncode(config.redirectUri);
            if (codeVerifier.empty()) {
                codeVerifier = config.codeVerifier;
            }
            if (!codeVerifier.empty()) {
                form += "&code_verifier=" + UrlEncode(codeVerifier);
            }
        } else if (!config.clientId.empty() && !config.clientSecret.empty()) {
            grantType = "client_credentials";
            form = "grant_type=client_credentials";
        } else {
            throw std::runtime_error("no OAuth grant credentials available");
        }
        if (!config.clientId.empty()) {
            form += "&client_id=" + UrlEncode(config.clientId);
        }
        if (!config.scope.empty()) {
            form += "&scope=" + UrlEncode(config.scope);
        }
    }

    void ValidateBearerTypeLocked(const nlohmann::json& payload)
    {
        if (!payload.contains("token_type") || !payload["token_type"].is_string()) {
            return;
        }
        std::string type = payload["token_type"].get<std::string>();
        std::transform(type.begin(), type.end(), type.begin(),
            [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
        if (type != "bearer") {
            throw std::runtime_error("OAuth token_type is not Bearer");
        }
    }

    void UpdateExpiryLocked(const nlohmann::json& payload)
    {
        if (payload.contains("expires_in") && payload["expires_in"].is_number_integer()) {
            const long long seconds = payload["expires_in"].get<long long>();
            expiresAt = seconds > 0 ? static_cast<long>(std::time(nullptr) + seconds) : 0;
        } else {
            expiresAt = 0;
        }
    }

    void ApplyTokenResponseLocked(const HttpResult& res, const std::string& grantType)
    {
        nlohmann::json payload;
        try {
            payload = nlohmann::json::parse(res.body);
        } catch (const std::exception&) {
            throw std::runtime_error("OAuth token endpoint returned invalid JSON");
        }
        if (res.status < HTTP_SUCCESS_MIN || res.status >= HTTP_SUCCESS_MAX) {
            std::string detail = "OAuth token endpoint returned HTTP " + std::to_string(res.status);
            if (payload.is_object() && payload.contains("error") && payload["error"].is_string()) {
                detail += " (" + payload["error"].get<std::string>() + ")";
            }
            throw std::runtime_error(detail);
        }
        if (!payload.is_object() || !payload.contains("access_token") ||
            !payload["access_token"].is_string() || payload["access_token"].get<std::string>().empty()) {
            throw std::runtime_error("OAuth token response missing access_token");
        }
        ValidateBearerTypeLocked(payload);
        accessToken = payload["access_token"].get<std::string>();
        if (payload.contains("refresh_token") && payload["refresh_token"].is_string()) {
            refreshToken = payload["refresh_token"].get<std::string>();
        }
        UpdateExpiryLocked(payload);
        if (grantType == "authorization_code") {
            config.authorizationCode.clear();
        }
    }

    void RefreshLocked()
    {
        try {
            DiscoverLocked();
            std::string form;
            std::string grantType;
            BuildTokenFormLocked(form, grantType);
            std::map<std::string, std::string> headers;
            if (!config.clientSecret.empty()) {
                headers["Authorization"] = "Basic " + Base64Encode(config.clientId + ":" + config.clientSecret);
            }
            const HttpResult res = HttpPostForm(tokenEndpoint, form, headers,
                config.httpTimeoutMs, config.allowInsecureHttp);
            ApplyTokenResponseLocked(res, grantType);
            lastError.clear();
        } catch (const std::exception& e) {
            lastError = e.what();
            throw;
        }
    }

    void EnsureTokenLocked()
    {
        const auto now = std::time(nullptr);
        const bool expiring = expiresAt > 0 && now >= expiresAt - config.refreshSkewSeconds;
        if (accessToken.empty() || expiring) {
            if (CanRefreshLocked()) {
                RefreshLocked();
            } else if (accessToken.empty()) {
                throw std::runtime_error(lastError.empty()
                    ? "OAuth access token unavailable and no refresh grant configured"
                    : lastError);
            }
        }
    }
};

OAuth2AuthProvider::~OAuth2AuthProvider() = default;

OAuth2AuthProvider::OAuth2AuthProvider(OAuth2Config config)
    : impl_(std::make_unique<Impl>(std::move(config)))
{
    if (!impl_->config.refreshToken.empty()) {
        impl_->refreshToken = impl_->config.refreshToken;
    }
    if (!impl_->config.codeVerifier.empty()) {
        impl_->codeVerifier = impl_->config.codeVerifier;
    }
}

void OAuth2AuthProvider::Apply(std::unordered_map<std::string, std::string>& headers)
{
    std::lock_guard<std::mutex> lock(impl_->mutex);
    impl_->EnsureTokenLocked();
    if (impl_->accessToken.empty() || impl_->accessToken.find_first_of("\r\n") != std::string::npos) {
        throw std::runtime_error("OAuth access token is empty or invalid");
    }
    headers[Http::AUTHORIZATION_HEADER] = "Bearer " + impl_->accessToken;
}

bool OAuth2AuthProvider::HandleUnauthorized()
{
    std::lock_guard<std::mutex> lock(impl_->mutex);
    if (!impl_->CanRefreshLocked()) {
        impl_->lastError = "OAuth token refresh is not configured";
        return false;
    }
    try {
        impl_->RefreshLocked();
        return !impl_->accessToken.empty();
    } catch (const std::exception& e) {
        impl_->lastError = e.what();
        return false;
    }
}

bool OAuth2AuthProvider::Refresh()
{
    std::lock_guard<std::mutex> lock(impl_->mutex);
    impl_->RefreshLocked();
    return !impl_->accessToken.empty();
}

std::string OAuth2AuthProvider::BuildAuthorizationUrl(const std::string& state)
{
    std::lock_guard<std::mutex> lock(impl_->mutex);
    impl_->DiscoverLocked();
    if (impl_->authorizationEndpoint.empty()) {
        throw std::runtime_error("OAuth authorization endpoint is not configured or discoverable");
    }
    ValidateEndpointUrl(impl_->authorizationEndpoint, impl_->config.allowInsecureHttp,
        "authorization endpoint");
    if (impl_->config.clientId.empty()) {
        throw std::runtime_error("OAuth client_id is required for authorization code flow");
    }
    if (impl_->codeVerifier.empty()) {
        impl_->codeVerifier = impl_->config.codeVerifier.empty()
            ? GenerateCodeVerifier() : impl_->config.codeVerifier;
    }
    const std::string challenge = PkceChallenge(impl_->codeVerifier);
    std::string url = impl_->authorizationEndpoint;
    url += (url.find('?') == std::string::npos) ? "?" : "&";
    url += "response_type=code&client_id=" + UrlEncode(impl_->config.clientId);
    url += "&redirect_uri=" + UrlEncode(impl_->config.redirectUri);
    url += "&code_challenge=" + UrlEncode(challenge);
    url += "&code_challenge_method=S256";
    if (!impl_->config.scope.empty()) {
        url += "&scope=" + UrlEncode(impl_->config.scope);
    }
    if (!state.empty()) {
        url += "&state=" + UrlEncode(state);
    }
    return url;
}

void OAuth2AuthProvider::SetAuthorizationCode(const std::string& authorizationCode)
{
    std::lock_guard<std::mutex> lock(impl_->mutex);
    impl_->config.authorizationCode = authorizationCode;
}

const std::string& OAuth2AuthProvider::GetAccessToken() const
{
    return impl_->accessToken;
}

std::string OAuth2AuthProvider::GetLastError() const
{
    std::lock_guard<std::mutex> lock(impl_->mutex);
    return impl_->lastError;
}

} // namespace Mcp
