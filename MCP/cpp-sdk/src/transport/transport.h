/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
 */

#ifndef MCP_TRANSPORT_INCLUDE_H_
#define MCP_TRANSPORT_INCLUDE_H_

#include <chrono>
#include <cstdint>
#include <functional>
#include <memory>
#include <string>

#include "mcp_type.h"
#include "shared/common_type.h"
#include "shared/http_common.h"
#include "shared/jsonrpc.h"

namespace Mcp {

using HttpRequest = Http::HttpRequest;

/**
 * @brief Base callback interface for MCP transports.
 */
class TransportCallback {
public:
    virtual ~TransportCallback() = default;

    /**
     * @brief Invoked when a JSON-RPC message is received.
     */
    virtual void OnMessageReceived(const JSONRPCMessage& message, RequestContext& ctx) = 0;

    /**
     * @brief Invoked when the transport is disconnected.
     */
    virtual void OnDisconnected(const std::string& reason) = 0;
};

/**
 * @brief Common base class for MCP transports.
 */
class ClientTransport {
public:
    virtual ~ClientTransport() = default;

    /**
     * @brief Establish resources or connections required for communication.
     */
    virtual void Connect() = 0;

    /**
     * @brief Terminate the transport and release resources.
     */
    virtual void Terminate() = 0;

    /**
     * @brief Terminate the session gracefully.
     * Default implementation does nothing for transports that don't support sessions.
     * @param timeout Maximum time to wait for session termination (default 1s).
     */
    virtual void TerminateSession(std::chrono::milliseconds timeout = std::chrono::milliseconds{1000}) {}

    /**
     * @brief Send a JSON-RPC message through the transport.
     * @param message JSON-RPC message to send.
        * @param method Optional method name used when serializing JSON-RPC responses.
        *               Responses in this SDK require the original request method name
        *               to serialize/deserialize typed results.
     */
        virtual void SendMessage(const JSONRPCMessage& message, std::optional<std::string> method = std::nullopt) = 0;

    /**
     * @brief Set callback interface for handling transport events.
     */
    virtual void SetCallback(std::shared_ptr<TransportCallback> callback) = 0;

    /**
     * @brief Session identifier issued by the server, if the transport carries one.
     *
     * Mcp-Session-Id for Streamable HTTP; empty for transports without a session identifier.
     */
    virtual std::string GetSessionId() const
    {
        return "";
    }

    /**
     * @brief Use @p sessionId and @p protocolVersion on subsequent requests, so that a
     *        stored session can be resumed without a new initialize handshake.
     *        An empty @p sessionId drops the current one before a fresh handshake.
     *        This does not open the channel for server-initiated messages.
     * @return false when the transport cannot carry a session identifier.
     */
    virtual bool SetSessionId(const std::string& sessionId, const std::string& protocolVersion)
    {
        (void)sessionId;
        (void)protocolVersion;
        return false;
    }

    /**
     * @brief Open the channel that carries server-initiated messages.
     *
     * Streamable HTTP starts the standalone SSE GET stream. Call it only after the
     * server has accepted the session. A stream that is already open is replaced,
     * so two streams are never active together. Other transports do nothing.
     */
    virtual void OpenServerMessageStream()
    {
    }

    /**
     * @brief Treat requests sent until EndSessionProbe as a stored-session probe.
     *
     * A probe the server rejects must not be reported as a transport disconnect.
     * The request is marked when it is sent, so a response that arrives after
     * EndSessionProbe is still recognized. Transports without sessions do nothing.
     */
    virtual void BeginSessionProbe()
    {
    }

    /**
     * @brief Stop marking newly sent requests as a stored-session probe.
     *
     * Requests already sent stay marked until their response is handled.
     */
    virtual void EndSessionProbe()
    {
    }
};

/**
 * @brief Common base class for MCP server transports.
 */
class ServerTransport {
public:
    virtual ~ServerTransport() = default;

    /**
     * @brief Establish resources or connections required for communication.
     */
    virtual void Listen() = 0;

    /**
     * @brief Terminate the transport and release resources.
     */
    virtual void Terminate() = 0;

    /**
     * @brief Send a JSON-RPC message through the transport.
     * @param message JSON-RPC message to send.
     */
    virtual void SendMessage(const JSONRPCMessage& message, RequestContext& ctx) = 0;

    /**
     * @brief Set callback interface for handling transport events.
     */
    virtual void SetCallback(std::shared_ptr<TransportCallback> callback) = 0;

    /**
     * @brief Handle an HTTP request from the server.
     * @param request The HTTP request.
     * @param ctx Request context.
     */
    virtual void HandleRequest(const Http::HttpRequest& request, RequestContext& ctx) = 0;
};

} // namespace Mcp

#endif // MCP_TRANSPORT_INCLUDE_H_
