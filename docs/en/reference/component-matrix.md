# Component Matrix

This page summarizes the agent-protocol components as a matrix: directory, language and delivery form, supported platforms, key prerequisites, and primary entry points. See the end of this page for each component's full documentation.

## 1. Component matrix

| Component | Directory | Language / form | Platform | Key prerequisites | Primary entry points |
| --- | --- | --- | --- | --- | --- |
| MCP C++ SDK | `MCP/cpp-sdk` | C++17, shared library (`libmcp.so`) | Linux (primary), macOS | CMake ≥ 3.15, OpenSSL, libcurl, libevent, nlohmann_json | `McpClientFactory` / `McpServerFactory`; Streamable HTTP and stdio transports |
| A2A C++ SDK | `A2A/cpp-sdk` | C++17, shared library (`liba2a.so`) | Linux (glibc / musl, primary), macOS | CMake ≥ 3.15, OpenSSL, libcurl, libevent, nlohmann_json | `ClientFactory::Create` / `HttpServerBuilder` + `AgentExecutor`; HTTP + JSON-RPC |
| A2X Registry | `AgentRegistry` | Python ≥ 3.10, FastAPI service + Python client + web UI | Cross-platform | LLM config only for search; `[vector]` extras for vector search | `a2x-registry` command / `A2XRegistryClient` |
| OPA | `OPA` | Rust service and Nginx site | Linux x86_64 | Rust ≥ 1.91, musl, Nginx, and Nchan | `OPA-center/` and `OPA-relay/` |
| OPA Client | `OPA/OPA-client` | Python ≥ 3.11, Worker and Gateway plugins | Host platforms | JiuwenSwarm, Gateway, OPA Service and the communication package | `common/`, `worker/`, `gateway/` |
| A4P Python SDK | `A4P-python-sdk` | Python ≥ 3.10, library (`a4p`) | Cross-platform | `cryptography`, `webauthn` (installed by `uv sync`) | `A4PServer` / `A4PClient` / `A4PHTTPServer` |
| A4P Java SDK | `A4P-java-sdk` | Java 17, Maven artifact (`io.openjiuwen:a4p-java-sdk`) | JVM | JDK ≥ 17, Maven ≥ 3.9 | `A4p` static facade; `Signer` / `SignatureVerifier` injection |
| A4P ArkTS SDK | `A4P-arkts-sdk` | ArkTS, HAR library (module `a4p`) | HarmonyOS (API 12) | DevEco Studio 5.0+, ohpm, hvigorw, Bash | `A4p` / `A4pCodec` namespaces; `Index.ets` as the single export entry |
| IntelliRouter | `intelli_router` | Python ≥ 3.9, library (`intelli-router`, only depends on httpx) | Cross-platform | none | `ReliableRouter` / `Deployment`; optional Prometheus and Bedrock extras |
| openjiuwen-e2a | `openjiuwen-e2a` | Python ≥ 3.11, pure data-structure package (`e2a`, zero dependencies) | Cross-platform | none | `E2AEnvelope` / `E2AResponse` and the ACP / A2A adapters |

> `openjiuwen-e2a` is the shared data-structure package of the E2A protocol, consumed by the jiuwenswarm and agent-gateway repositories (pinned via git subdirectory + commit). It is not one of the eight public components listed in the root README; its behavioral contract lives in the agent-gateway repository's E2A protocol documentation.

## 2. Versions and protocol compatibility

| Component | SDK / artifact version | Protocol / wire version | Compatibility notes |
| --- | --- | --- | --- |
| A4P Java SDK | 0.3.0 | Payment-intent protocol 1.0 | Shares the error-code table and wire field names with the ArkTS SDK; error code `4003` is reserved for alignment (neither side returns it; per-period limits use `4004`) |
| A4P ArkTS SDK | HAR 1.0.0 | Payment-intent protocol 1.0 | Protocol compatibility is governed by the wire `version` field, not the HAR version; the Java SDK was ported from this SDK |
| A4P Python SDK | 0.2.0 | Operation / Intent Mandate | Each server instance fixes exactly one user signature method (`ed25519` or `webauthn`) |
| A2X Registry | 0.2.0 | — | Aligned with the agent-protocol release line (the earlier 0.3.x numbering predates the realignment) |
| OPA | Center 3.10.0 | Center API 3.10.0, Relay API 1.1.0 | Both modules use v1 API paths |
| IntelliRouter | 0.1.0 | OpenAI wire format as the internal standard | Other vendors' protocols are converted via provider adapters |
| openjiuwen-e2a | 0.3.0 | E2A `1.0` | Data structures only; behavior and interfaces are held and kept in sync by the consuming repositories |

## 3. Transports and interfaces

| Component | External interface |
| --- | --- |
| MCP C++ SDK | Streamable HTTP (default endpoint `http://127.0.0.1:8000/mcp`), stdio; tools / resources / prompts / sampling / roots / progress notifications |
| A2A C++ SDK | HTTP + JSON-RPC (example default endpoint `http://127.0.0.1:8888/jsonrpc`), Agent Card (`/.well-known/agent-card.json`), SSE streaming, opt-in task listing, push-notification config, custom `TaskStore` extension |
| A2X Registry | REST API (`/api/...`, Swagger at `/docs`), WebSocket streaming search, SSE build logs, Python client, web UI |
| OPA | JSON-RPC over HTTPS for the directory, WSS subscriptions and HTTPS POST delivery for the relay |
| A4P Python SDK | 8 POST endpoints (`/a4p/v1/...`) plus an in-process facade (`A4PServer`) |
| A4P Java / ArkTS SDKs | In-process static APIs (`A4p.*`); context JSON is for local persistence only, never a network message |
| IntelliRouter | Async `completion` / `stream_completion` / `invoke` / `stream`; event bus, Prometheus, web dashboard |
| openjiuwen-e2a | Python imports (`from e2a import ...`); ACP / A2A ⇄ E2A conversion functions |

## 4. Component documentation

Each component's full documentation (API, protocol, deployment details) lives inside the component directory; the list below is the verified inventory. Note: the MCP, A2A, A2X, OPA, and IntelliRouter docs are written in Chinese; the A4P Java / ArkTS SDKs provide both English and Chinese versions.

### MCP C++ SDK (`MCP/cpp-sdk`, docs in Chinese)

[README](../../../MCP/cpp-sdk/README.md) (overview, requirements, quick start) · [API index](../../../MCP/cpp-sdk/docs/api/README.md) · [Client API](../../../MCP/cpp-sdk/docs/api/client.md) · [Server API](../../../MCP/cpp-sdk/docs/api/server.md) · [Protocol mapping](../../../MCP/cpp-sdk/docs/api/protocol-mapping.md) · [Dependencies](../../../MCP/cpp-sdk/docs/dependencies.md) · [Testing](../../../MCP/cpp-sdk/docs/testing.md) · [Logging](../../../MCP/cpp-sdk/docs/logging.md) · [Errors](../../../MCP/cpp-sdk/docs/errors.md) · [server_example](../../../MCP/cpp-sdk/example/server_example/README.md) · [client_example](../../../MCP/cpp-sdk/example/client_example/README.md)

### A2A C++ SDK (`A2A/cpp-sdk`, docs in Chinese)

[README](../../../A2A/cpp-sdk/README.md) (overview, quick start, build and examples) · [API index](../../../A2A/cpp-sdk/docs/api/README.md) · [Client API](../../../A2A/cpp-sdk/docs/api/client.md) · [Server API](../../../A2A/cpp-sdk/docs/api/server.md) · [Protocol mapping](../../../A2A/cpp-sdk/docs/api/protocol-mapping.md) · [Dependencies](../../../A2A/cpp-sdk/docs/dependencies.md) · [Testing](../../../A2A/cpp-sdk/docs/testing.md) · [Logging](../../../A2A/cpp-sdk/docs/logging.md) · [Errors](../../../A2A/cpp-sdk/docs/errors.md)

### A2X Registry (`AgentRegistry`, docs in Chinese)

[README](../../../AgentRegistry/README.md) (feature overview and quick start) · [Agent Team deployment](../../../AgentRegistry/README_forAgentTeam.md) · [Distributed deployment](../../../AgentRegistry/README_forDistributed.md) · [Python client](../../../AgentRegistry/client/README.md) · [Agent Team client](../../../AgentRegistry/client/README_agentteam.md) · [Web UI](../../../AgentRegistry/ui/README.md) · [Architecture overview](../../../AgentRegistry/docs/architecture_overview.md) · [Backend API](../../../AgentRegistry/docs/backend_api.md) · [Environment variables](../../../AgentRegistry/docs/environment.md) · [A2X search design](../../../AgentRegistry/docs/a2x_design.md) · [Catalog build design](../../../AgentRegistry/docs/build_design.md) · [Registration design](../../../AgentRegistry/docs/register_design.md) · [Search flow design](../../../AgentRegistry/docs/search_design.md) · [Frontend design](../../../AgentRegistry/docs/frontend_design.md) · [Auth design](../../../AgentRegistry/docs/auth_design.md) · [Heartbeat design](../../../AgentRegistry/docs/heartbeat_design.md) · [Cluster design](../../../AgentRegistry/docs/cluster_design.md) · [curl test cases](../../../AgentRegistry/docs/testing/curl_test_cases.md) · [etcd smoke test](../../../AgentRegistry/docs/testing/etcd_backend_smoke_test.md) · [A2X version history](../../../AgentRegistry/a2x_registry/a2x/VERSION.md)

### [OPA](../../../OPA/README.md) (`OPA`, docs in Chinese)

- **OPA-center** · [User guide](../../../OPA/OPA-center/README.md) · [API design and examples](../../../OPA/OPA-center/docs/README.md) · [Deployment and upgrades](../../../OPA/OPA-center/deploy/README.md)
- **OPA-relay** · [Deployment and testing](../../../OPA/OPA-relay/README.md) · [API design and examples](../../../OPA/OPA-relay/docs/README.md) · [Test client](../../../OPA/OPA-relay/client/README.md)
- **OPA-client** · [Collaboration client](../../../OPA/OPA-client/README.md) · [Gateway integration](../../../OPA/OPA-client/gateway/GATEWAY_INTEGRATION.md) · [Worker plugin](../../../OPA/OPA-client/worker/README.md) · [Workspace examples](../../../OPA/examples/README.md)

### A4P Python SDK (`A4P-python-sdk`, docs in Chinese)

[README](../../../A4P-python-sdk/README.md) · [Protocol spec A4P_PROTOCOL](../../../A4P-python-sdk/A4P_PROTOCOL.md) · [SDK design A4P_SDK_DESIGN](../../../A4P-python-sdk/A4P_SDK_DESIGN.md) · [MCP integration example](../../../A4P-python-sdk/examples/note_mcp_a4p/README.md) · [Testing notes](../../../A4P-python-sdk/tests/README.md)

### A4P Java SDK (`A4P-java-sdk`, bilingual)

[README (EN)](../../../A4P-java-sdk/README.md) · [README (中文)](../../../A4P-java-sdk/README_zh.md) · [API reference (EN)](../../../A4P-java-sdk/docs/API.md) · [API 参考（中文）](../../../A4P-java-sdk/docs/API_zh.md) · [Canonical JSON and signature rules (EN)](../../../A4P-java-sdk/docs/serialization_and_signature_rules.md) · [规范化 JSON 与签名规则（中文）](../../../A4P-java-sdk/docs/serialization_and_signature_rules_zh.md) · [Version history](../../../A4P-java-sdk/VERSION.md) · [Examples](../../../A4P-java-sdk/examples/README.md) · [Docker build env (EN)](../../../A4P-java-sdk/docker/README.md) · [Docker（中文）](../../../A4P-java-sdk/docker/README_zh.md)

### A4P ArkTS SDK (`A4P-arkts-sdk`, bilingual)

[README (EN)](../../../A4P-arkts-sdk/README.md) · [README（中文）](../../../A4P-arkts-sdk/README_zh.md) · [Docker toolchain (EN)](../../../A4P-arkts-sdk/docker/README.md) · [Docker（中文）](../../../A4P-arkts-sdk/docker/README_zh.md)

### IntelliRouter (`intelli_router`, docs in Chinese)

[README](../../../intelli_router/README.md) (features, strategy overview, examples and quick start) · [API reference](../../../intelli_router/API.md) (strategy contracts, streaming semantics, error classification)

### openjiuwen-e2a (`openjiuwen-e2a`)

[README](../../../e2a-python-sdk/README.md) (package role, layout, consumption; the full E2A protocol spec lives in the agent-gateway repository at `docs/zh|en/reference/e2a-protocol.md`)

---

## Navigation

- [Documentation home](../../README_EN.md)
- [Choosing a component](../how-to/choose-a-component.md)
- [Build and test](../how-to/build-and-test.md)
