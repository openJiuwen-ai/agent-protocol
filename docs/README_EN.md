# Agent Protocol Documentation

This documentation covers getting started, task guides, reference material, and design explanations for the Agent Protocol components. Chinese is the authoritative source; the English structure mirrors it.

Each component's quick start and full documentation live inside its component directory (see [Component matrix](en/reference/component-matrix.md) section 4); this directory provides cross-component selection guidance, build/test entry points, and ecosystem-level explanations.

## Coverage

- **Tutorial**: step-by-step first runs, one per component; located under each component's `docs/` directory (indexed below).
- **How-to**: task-oriented guides for cross-component work, such as choosing a component or building and testing.
- **Reference**: lookup material — the component matrix, language/platform requirements, and documentation entry points.
- **Explanation**: the repository's role, component relationships, and key design decisions.

## Tutorial

| Document | Description |
| --- | --- |
| [MCP C++ SDK quick start](../MCP/cpp-sdk/docs/quick-start.md) | Build the MCP C++ SDK, run the server and tool client examples, and complete one `CallTool` round trip |
| [A2A C++ SDK quick start](../A2A/cpp-sdk/docs/quick-start.md) | Build the A2A C++ SDK and run the Hello World, streaming, and persistence examples |
| [A2X Registry quick start](../AgentRegistry/docs/quick-start.md) | Start the A2X Registry, complete a "register → query → deregister" loop, and enable semantic search |
| [OPA messaging](../OPA/OPA-relay/client/README.md) | Check delivery between two terminals, then verify agent binding with a test account |
| [A4P Python SDK quick start](../A4P-python-sdk/docs/quick-start.md) | Run the complete non-interactive Ed25519 authorization flow of the A4P Python SDK |
| [A4P Java SDK quick start](../A4P-java-sdk/docs/quick-start.md) | Build and test the A4P Java SDK and run `PaymentExample` through the full payment-intent lifecycle |
| [A4P ArkTS SDK quick start](../A4P-arkts-sdk/docs/quick-start.md) | Build the `a4p` HAR library and on-device test HAP, and learn the device test path |
| [IntelliRouter quick start](../intelli_router/docs/quick-start.md) | Install IntelliRouter, make one intelligent-routing call, and try the strategy demo |

## How-to

| Document | Description |
| --- | --- |
| [choose-a-component](en/how-to/choose-a-component.md) | Choose a component by integration need and environment; the two "A4P"s and common combinations |
| [build-and-test](en/how-to/build-and-test.md) | Repository-level CI entry points and per-component build / test command quick reference |

## Reference

| Document | Description |
| --- | --- |
| [component-matrix](en/reference/component-matrix.md) | Component × language × platform × dependency matrix, versions and protocol compatibility, per-component documentation entry points |

## Explanation

| Document | Description |
| --- | --- |
| [architecture](en/explanation/architecture.md) | The repository's role, component relationships, key design decisions, and non-goals |

## Component documentation

Each component's full documentation (API, protocol, deployment details) lives inside its component directory; the main entry points:

| Component | Key documentation |
| --- | --- |
| MCP C++ SDK | [README](../MCP/cpp-sdk/README.md) · [API index](../MCP/cpp-sdk/docs/api/README.md) · [Dependencies](../MCP/cpp-sdk/docs/dependencies.md) |
| A2A C++ SDK | [README](../A2A/cpp-sdk/README.md) · [API index](../A2A/cpp-sdk/docs/api/README.md) · [Dependencies](../A2A/cpp-sdk/docs/dependencies.md) |
| A2X Registry | [README](../AgentRegistry/README.md) · [Backend API](../AgentRegistry/docs/backend_api.md) · [Environment variables](../AgentRegistry/docs/environment.md) · [Python client](../AgentRegistry/client/README.md) |
| OPA | [README](../OPA/README.md) · [Collaboration client](../OPA/OPA-client/README.md) · [Workspace examples](../OPA/examples/README.md) · [Directory design](../OPA/OPA-center/docs/README.md) · [Relay design](../OPA/OPA-relay/docs/README.md) |
| A4P Python SDK | [README](../A4P-python-sdk/README.md) · [Protocol](../A4P-python-sdk/A4P_PROTOCOL.md) · [SDK design](../A4P-python-sdk/A4P_SDK_DESIGN.md) |
| A4P Java SDK | [README](../A4P-java-sdk/README.md) · [API reference](../A4P-java-sdk/docs/API.md) · [Canonical JSON and signature rules](../A4P-java-sdk/docs/serialization_and_signature_rules.md) |
| A4P ArkTS SDK | [README](../A4P-arkts-sdk/README.md) |
| IntelliRouter | [README](../intelli_router/README.md) · [API reference](../intelli_router/API.md) |
| openjiuwen-e2a | [README](../e2a-python-sdk/README.md) |

The full inventory (per-module design docs, testing notes, and deployment guides) is in [Component matrix](en/reference/component-matrix.md) section 4.

## Chinese documentation

- [中文文档](README.md)
- [快速开始：MCP C++ SDK](../MCP/cpp-sdk/docs/quick-start_zh.md)
- [快速开始：A2A C++ SDK](../A2A/cpp-sdk/docs/quick-start_zh.md)
- [快速开始：A2X Registry](../AgentRegistry/docs/quick-start_zh.md)
- [快速开始：A4P Python SDK](../A4P-python-sdk/docs/quick-start_zh.md)
- [快速开始：A4P Java SDK](../A4P-java-sdk/docs/quick-start_zh.md)
- [快速开始：A4P ArkTS SDK](../A4P-arkts-sdk/docs/quick-start_zh.md)
- [快速开始：IntelliRouter](../intelli_router/docs/quick-start_zh.md)
- [如何选择组件](zh/how-to/choose-a-component.md)
- [构建与测试指南](zh/how-to/build-and-test.md)
- [组件清单参考](zh/reference/component-matrix.md)
- [生态架构说明](zh/explanation/architecture.md)

## Other resources

- Runnable examples: each component's `example(s)/` directory (see each component's quick start)
- Open-source notice: [Third_Party_Open_Source_Software_Notice.txt](../Third_Party_Open_Source_Software_Notice.txt)
- Security policy: [SECURITY.md](../SECURITY.md)

## Navigation

- [Project home](../README.md)
- [中文文档](README.md)
