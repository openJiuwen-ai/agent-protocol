# Architecture

This page explains the role of the agent-protocol repository, its component breakdown, the relationships between components, and the key design decisions.

## Role

agent-protocol is a monorepo of protocol SDKs and a service registry for **agent interoperability** in the [openJiuwen](https://github.com/openJiuwen-ai) ecosystem.

Beyond a model and task logic, an agent application needs: access to external capabilities, a way to find collaborators, message and task-result exchange, permission boundaries for "acting on the user's behalf", and routing across model deployments. This repository covers those cross-cutting concerns with a set of complementary components. **Each component can be used independently, is built and installed separately, and has no code-level dependency on the others.**

```text
agent-protocol/
├── Protocol SDKs ─────────────────────────────────────────────
│   MCP/cpp-sdk         agent ⇄ tools / resources / prompts (MCP)
│   A2A/cpp-sdk         agent ⇄ agent (A2A, HTTP + JSON-RPC)
│   A4P-python-sdk      verifiable user authorization (Operation / Intent Mandates)
│   A4P-java-sdk        payment-intent protocol (server side, JVM)
│   A4P-arkts-sdk       payment-intent protocol (device side, HarmonyOS)
│   e2a-python-sdk      the E2A unified envelope (internal shared package)
├── Service facilities ────────────────────────────────────────
│   AgentRegistry/      A2X Registry: service registration, discovery, coordination
│   OPA/                collaboration client, directory, and message relay for an organization
│   intelli_router/     IntelliRouter: LLM deployment pooling and intelligent routing
└── scripts/            repository-level CI build entry points (build-sdk.sh / run-ut.sh)
```

## What each component solves

| Component | Problem | Core abstractions |
| --- | --- | --- |
| MCP C++ SDK | How does an agent use external tools / resources / prompts? | `McpClient` / `McpServer` + Streamable HTTP / stdio transports |
| A2A C++ SDK | How do agents delegate tasks and track progress? | Agent Card discovery + `Task` / `Message` + streaming events |
| A2X Registry | How do you find a suitable service or collaborator and coordinate availability? | Service cards + state machine (online / busy / offline) + reservation leases + capability catalog |
| [OPA](../../../OPA/README.md) | How does a gateway find and contact an online agent in its organization? | OPA Client sends tasks to OPA Service through host plugins. OPA-center manages profiles, public keys, and active bindings. OPA-relay forwards messages by route. |
| A4P Python SDK | How do you enforce verifiable user authorization before sensitive operations? | Four separated roles + Ed25519 / WebAuthn-signed Mandates / Tokens |
| A4P Java / ArkTS SDKs | How are payment intents issued, authorized, and accounted across parties? | L1/L2/L3 signature chain + frozen authorization snapshot + append-only ledger |
| IntelliRouter | How do you pool, select, and fail over across LLM deployment endpoints? | `Deployment` pool + 8 pluggable routing strategies + health state machine |
| openjiuwen-e2a | What unified payload connects the gateway and the AgentServer? | `E2AEnvelope` / `E2AResponse` + ACP / A2A adapters |

## Component relationships

The components have no call dependencies, but they cooperate at the protocol level:

```text
   A2X Registry ── register / discover (Agent Card) ──▶ A2A agents ──A2A──▶ peer agents
        │ reserve blank slots (Agent Team)                    │
        └────────────────────────────────────── P2P negotiation (not via the registry)

   A4P Python SDK ──authorization gate──▶ MCP tool server
   (note_mcp_a4p example: only high-risk tools require a Mandate / Token)

   A4P Java SDK ⇄ A4P ArkTS SDK
   (the same payment-intent protocol: shared canonical JSON rules / error codes /
    field names, RSA3072 interop)

   agent-gateway (another repo) ──git subdirectory pin──▶ openjiuwen-e2a
   (E2A is the unified envelope between Gateway ⇄ AgentServer;
    it reserves the a4p.authorization.* bridge namespace)
```

- **A2X + A2A**: A2X's registered subjects are themselves A2A agents (fetched by `agent_card_url` or inlined cards); in Agent Team mode, the leader reserves blank agents in A2X while members negotiate directly over A2A — the registry only handles visibility and exclusive coordination.
- **A4P + MCP**: the protected party of A4P (the Tool Server) is typically an MCP tool service; the in-repo `note_mcp_a4p` example demonstrates "low-risk tools pass through, high-risk tools execute only with a mandate".
- **A4P Java + ArkTS**: two implementations of one protocol. The Java SDK was ported from the ArkTS SDK; both must produce byte-identical signed bytes, so the canonical JSON rules keep a single source of truth (`A4P-java-sdk/docs/serialization_and_signature_rules.md`).
- **agent-gateway + openjiuwen-e2a**: the E2A package contains only pure data structures (dataclasses / enums / constants, zero runtime dependencies); behavior and interfaces are held as synced copies by the consuming repositories, and reverse imports are forbidden; consumers pin it via git subdirectory + commit.
- **IntelliRouter**: used standalone. A2X's own LLM calls (catalog construction and semantic navigation) use its built-in lightweight multi-provider client, not IntelliRouter.

## Key design decisions

- **Independent components**: any component can be adopted alone without the others; the repository-level CI entry (`scripts/build-sdk.sh`) also dispatches per project with no coupling.
- **Layered naming**: the repository contains two "A4P"s — the authorization protocol (Python) and the payment-intent protocol (Java / ArkTS). They are different protocols; choose by need (see [Choosing a component](../how-to/choose-a-component.md)).
- **Cross-language signature consistency**: the payment-intent protocol signs the JCS (RFC 8785) canonical JSON, UTF-8 encoded, with unpadded Base64URL output; verifiers resolve keys solely by `keyIdentifier` from a trusted registry and reject any `alg` incompatible with the resolved key, never trusting the incoming `alg` (algorithm / key-confusion mitigation).
- **No bundled signature implementation**: the A4P Java / ArkTS SDKs ship none; it is injected via `Signer` / `SignatureVerifier`. The signers in the test fixtures are deterministic test doubles, explicitly marked as unfit for real authorization.
- **In-memory ledger, application-owned persistence**: the A4P Java / ArkTS execution contexts and ledgers are not persisted; durability, database locking, replay prevention, and key-to-identity binding are the integrator's responsibility. Context JSON is for local persistence only, never a network message.
- **Layered LLM dependency in A2X**: basic operations such as register / query / deregister need no model configuration; only A2X semantic search, Traditional search, and capability-catalog construction need `llm_apikey.json` (any OpenAI-compatible API, multi-provider round-robin).
- **Protocol version decoupled from SDK version**: payment-intent compatibility is governed by the wire `version` field (currently `1.0`), independent of the HAR / Maven artifact versions; E2A likewise carries `protocol_version` independently of the package version.
- **System-first dependencies in C++**: both C++ SDKs resolve third-party libraries "system package first, FetchContent fallback", which suits distribution packaging and offline trimming.
- **Pure data-structure package**: openjiuwen-e2a holds only data structures and constants — no behavioral interfaces — preventing reverse dependencies on the consuming repositories; its test suite includes a guard case asserting that no jiuwenswarm / gateway module gets imported.

## Non-goals

- No agent runtime or orchestration (the agent loop, tool sandbox, and workspace management belong to jiuwenswarm / agent-gateway).
- No channel access (IM, Web, TUI are handled by agent-gateway).
- The A4P Java / ArkTS SDKs do not integrate payment channels: the application performs the real payment; the SDK handles intents, the signature chain, and ledger constraints.
- No key management: key generation, custody, and rotation are entirely the integrator's responsibility.

---

## Navigation

- [Documentation home](../../README_EN.md)
- [Choosing a component](../how-to/choose-a-component.md)
- [Component matrix](../reference/component-matrix.md)
