# Choosing a Component

This guide helps you choose among the agent-protocol components: locate the component by integration need, confirm the implementation by environment (language / platform / deployment), then see which components work well together.

> Every component can be used independently, without adopting the others; they are built and installed separately.

## 1. Locate by integration need

| Integration need | Component | Role in an application |
| --- | --- | --- |
| Access tools, resources, and prompts | MCP C++ SDK | Connect an agent to external capabilities through MCP clients and servers |
| Delegate work to another agent | A2A C++ SDK | Exchange messages, track tasks, and receive streaming results |
| Find an appropriate service or collaborator | A2X Registry | Register service metadata, discover capabilities, and coordinate availability |
| Contact an online agent in your organization | [OPA](../../../OPA/README.md) | Look up a profile and route in the directory, then send a message through the relay |
| Execute within user-approved boundaries | A4P Python SDK | Obtain verifiable authorization and validate its scope before a protected operation |
| Authorize and execute payments within an approved intent | A4P Java SDK | Verify the signature chain and enforce payment constraints throughout the execution lifecycle |
| Run the payment-intent lifecycle on HarmonyOS | A4P ArkTS SDK | Build the signed intent chain and enforce payment constraints inside a HarmonyOS application |
| Route requests across multiple LLM deployments | IntelliRouter | Pool model endpoints, pick the best deployment per request, and fail over automatically |

## 2. Pitfall: the two "A4P"s

The repository contains two different protocols that share the A4P name:

| | A4P Python SDK | A4P Java / ArkTS SDK |
| --- | --- | --- |
| Full name | Agentic Authentication, Authorization, and Audit Protocol | The A4P payment-intent protocol (Agent-to-Agent Payment) |
| Problem solved | Verifiable user authorization before sensitive operations | Issuance, authorization, and execution accounting of payment intents |
| Authorization objects | Operation Mandate (single operation) / Intent Mandate / Token (scope and count) | Signed payment intents (L1/L2/L3 chain + frozen authorization snapshot) |
| Signatures | Ed25519 (A4P Server); Ed25519 or WebAuthn/passkey (user) | `RSA3072`, injected via `Signer` / `SignatureVerifier`; none bundled |
| Fit | Guarding the invocation boundary of tool services (for example MCP tools) | Payment / transaction flows, spanning server and device (HarmonyOS) |

How to choose: to gate "an agent executing an operation" with user authorization → the Python SDK; to manage the lifecycle and quota of "payment intents" → the Java / ArkTS SDKs (Java for the server side, ArkTS for HarmonyOS devices; their wire formats interoperate).

## 3. Confirm by environment

| Environment | Recommendation |
| --- | --- |
| C++ stack, embedded / high-performance scenarios (Linux / macOS) | MCP C++ SDK, A2A C++ SDK |
| Python server side (≥ 3.10) | A2X Registry, A4P Python SDK |
| Linux x86_64 server, Rust ≥ 1.91, Nginx, and Nchan | OPA |
| Python ≥ 3.11 with JiuwenSwarm and Gateway plugins | [OPA Client](../../../OPA/OPA-client/README.md) |
| Python ≥ 3.9, LLM gateway / proxy scenarios | IntelliRouter |
| JVM server side (JDK ≥ 17, Maven ≥ 3.9) | A4P Java SDK |
| HarmonyOS applications (DevEco Studio 5.0+, API 12) | A4P ArkTS SDK |

## 4. Common component combinations

The components have no code-level coupling; the following combinations are actually supported or demonstrated in the repository:

| Combination | Shape |
| --- | --- |
| A2X + A2A | A2X registers A2A agents directly (by fetching the Agent Card via `agent_card_url` or an inline card); Agent Team scenario: reserve blank agents in A2X → the leader negotiates with teammates peer-to-peer over A2A (not through the registry) → members rewrite their cards with team roles, and return the blank slot on disband |
| A4P Python + MCP | Protecting an MCP tool server with A4P: `examples/note_mcp_a4p` shows a note-management MCP Server where only the high-risk tool `delete_note` requires an Operation Mandate or Intent Token |
| A4P Java + A4P ArkTS | Two sides of the same payment-intent protocol: shared canonical JSON rules, error-code table, and wire field names; the `RSA3072` suite interoperates across languages; the Java SDK was ported from the ArkTS SDK |
| agent-gateway + openjiuwen-e2a | agent-gateway (a separate repository) pins this repository's `openjiuwen-e2a` as a git subdirectory dependency, using it as the E2A unified envelope between its Gateway and AgentServer; E2A reserves the `a4p.authorization.*` / `a4p.config.*` bridge method namespace |

Note: A2X's own LLM calls (catalog construction and semantic navigation) use its built-in lightweight multi-provider client, independent of IntelliRouter.

## 5. Boundaries: when it is not this repository

- You need an **agent runtime / orchestration** (agent loop, tool sandbox, workspace) → jiuwenswarm and agent-gateway in the openJiuwen ecosystem, not this repository.
- You need **channel access** (IM, Web, TUI) → agent-gateway.
- The A4P Java / ArkTS SDKs do **not** integrate payment channels: the application performs the real payment; the SDK handles intents, the signature chain, and ledger constraints.

## Reference navigation

- Component × language × platform × dependency details: [Component matrix](../reference/component-matrix.md)
- Shortest first-run path per component: the quick start under each component's `docs/` (indexed on the documentation home page), e.g. [Quick Start: MCP C++ SDK](../../../MCP/cpp-sdk/docs/quick-start.md)
- Ecosystem-level component relationships: [Architecture](../explanation/architecture.md)

---

## Navigation

- [Documentation home](../../README_EN.md)
- [Quick Start: MCP C++ SDK](../../../MCP/cpp-sdk/docs/quick-start.md)
- [Architecture](../explanation/architecture.md)
