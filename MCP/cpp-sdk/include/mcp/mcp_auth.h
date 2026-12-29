/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
 */

#ifndef MCP_AUTH_INCLUDE_H_
#define MCP_AUTH_INCLUDE_H_

#include <memory>
#include <optional>
#include <string>
#include <unordered_map>
#include <unordered_set>

namespace Mcp {

// Interface for authentication providers that attach auth info into requests
class AuthProvider {
public:
    virtual ~AuthProvider() = default;

    // attach auth info into headers before sending request
    virtual void Apply(std::unordered_map<std::string, std::string>& headers) = 0;

    // Called by the HTTP transport after a 401 response. Implementations that
    // can refresh credentials return true after refreshing so the request can
    // be retried once; the default does nothing.
    virtual bool HandleUnauthorized() { return false; }
};

// A bearer token auth provider
class BearerTokenProvider : public AuthProvider {
public:
    explicit BearerTokenProvider(const std::string& token = "");
    ~BearerTokenProvider() override;

    void SetToken(const std::string& token);
    const std::string& GetToken() const;

    // attach bearer token into headers before sending request
    void Apply(std::unordered_map<std::string, std::string>& headers) override;

private:
    std::string token_; // bearer token string
};
// NOTE: BearerTokenProvider can be further extended to implement OAuth2 authorization flows.

/**
 * @brief Configuration for OAuth 2.1 client authentication.
 *
 * The provider can discover the protected-resource metadata (RFC 9728) and
 * authorization-server metadata from resourceUrl/authorizationServer, or use an
 * explicit tokenEndpoint. Supported grants: refresh_token, client_credentials,
 * and authorization_code with PKCE (S256). Tokens are cached and refreshed
 * before expiry; a 401 response triggers a forced refresh + single retry by the
 * HTTP transport.
 */
struct OAuth2Config {
    std::string resourceUrl;             // Protected resource URL (for PRM discovery)
    std::string authorizationServer;     // Optional explicit issuer base URL
    std::string tokenEndpoint;           // Optional explicit token endpoint override
    std::string authorizationEndpoint;   // Optional explicit authorization endpoint override
    std::string clientId;
    std::string clientSecret;
    std::string refreshToken;
    std::string authorizationCode;
    std::string codeVerifier;            // Optional pre-generated PKCE verifier
    std::string redirectUri;
    std::string scope;
    std::string accessToken;             // Optional initial access token
    long expiresAtEpochSeconds = 0;      // Expiry for initial accessToken (0 = unknown)
    long refreshSkewSeconds = 30;        // Refresh before expiry by this margin
    long httpTimeoutMs = 10000;
    bool allowInsecureHttp = false;      // Allow http URLs (loopback/dev only)
};

/**
 * @brief OAuth 2.1 client auth provider implementing PKCE/refresh/discovery.
 */
class OAuth2AuthProvider : public AuthProvider {
public:
    explicit OAuth2AuthProvider(OAuth2Config config);
    ~OAuth2AuthProvider() override;

    void Apply(std::unordered_map<std::string, std::string>& headers) override;
    bool HandleUnauthorized() override;

    // Force-refresh the access token using the configured grant. Throws on failure.
    bool Refresh();

    // Build an authorization URL (with PKCE code_challenge and state) for the
    // authorization_code grant. The generated code_verifier is retained and used
    // when the authorization code is later supplied via SetAuthorizationCode().
    std::string BuildAuthorizationUrl(const std::string& state = "");

    // Supply the authorization code returned to redirectUri after the user
    // completes authorization. The retained PKCE code_verifier is sent when the
    // code is exchanged on the next Apply()/Refresh().
    void SetAuthorizationCode(const std::string& authorizationCode);

    const std::string& GetAccessToken() const;
    std::string GetLastError() const;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

// ------------- Authentication ---------------

// Authentication context after successful authentication, for later use in server/tool-level authorization
struct AuthContext {
    std::optional<std::string> clientId; // client identifier
    std::optional<std::string> scopes; // authorization scopes (space-separated)
};

// Result of an authentication attempt
struct AuthenticationResult {
    bool authenticated{false};
    std::optional<AuthContext> context; // present if authenticated is true
    std::optional<std::string> errorDescription; // present if authenticated is false
};

// Interface for token verification. This may be implemented by introspection, self-contained JWT, etc.
class TokenVerifier {
public:
    virtual ~TokenVerifier() = default;
    virtual AuthenticationResult VerifyToken(const std::string& token) const = 0;
};

// Interface for authenticators
class Authenticator {
public:
    virtual ~Authenticator() = default;
    virtual AuthenticationResult Authenticate(const std::unordered_map<std::string, std::string>& headers) const = 0;
};

// An authenticator that always succeeds
class NoAuthAuthenticator : public Authenticator {
public:
    AuthenticationResult Authenticate(const std::unordered_map<std::string, std::string>& headers) const override;
};

// A bearer token authenticator that uses a token verifier to validate tokens
class BearerTokenAuthenticator : public Authenticator {
public:
    explicit BearerTokenAuthenticator(std::shared_ptr<TokenVerifier> verifier);
    AuthenticationResult Authenticate(const std::unordered_map<std::string, std::string>& headers) const override;

private:
    std::shared_ptr<TokenVerifier> verifier_; // pointer to token verifier used for validating bearer tokens
};

// -------------- Authorization ----------------
// Interface for authorizers
class Authorizer {
public:
    virtual ~Authorizer() = default;
    virtual bool Authorize(const AuthenticationResult& authResult) const = 0;
};

// A scope-based authorizer
class ScopeBasedAuthorizer : public Authorizer {
public:
    /**
     * @brief Construct a scope-based authorizer.
     *
     * @param requiredScopes Space-separated list of required scopes.
     *
     * @throw std::invalid_argument If @p requiredScopes is empty or contains only whitespace.
     */
    explicit ScopeBasedAuthorizer(const std::string& requiredScopes);

    /**
     * @brief Update required scopes.
     *
     * @param scopes Space-separated list of required scopes.
     *
     * @throw std::invalid_argument If @p scopes is empty or contains only whitespace.
     */
    void SetRequiredScopes(const std::string& scopes);

    /**
     * @brief Get the currently required authorization scopes.
     *
     * @return A space-separated string of required scopes.
     */
    std::string GetRequiredScopes() const;

    /**
     * @brief Check whether the authentication result contains all required scopes.
     *
     * @param authResult The authentication result to check.
     * @return Returns true if the authentication result contains all required scopes, otherwise false.
     */
    bool Authorize(const AuthenticationResult& authResult) const override;

private:
    std::unordered_set<std::string> requiredScopes_; // set of required scopes, space-separated
};

} // namespace Mcp

#endif // MCP_AUTH_INCLUDE_H_
