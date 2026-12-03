# A4P Python SDK Quick Start

> Goal: run the complete non-interactive Ed25519 authorization flow locally — start a temporary A4P Server, register a user credential, prepare one Operation Mandate, and complete its verification. No browser, desktop environment, or hardware authenticator is needed.
>
> 中文: [quick-start_zh.md](quick-start_zh.md)

## 1. Prerequisites

| Dependency | Requirement |
| --- | --- |
| OS | Linux / macOS / Windows |
| Python | ≥ 3.10 |
| uv | installed (the example commands in this repo all run via `uv run`) |

Note: this tutorial uses the SDK's built-in Ed25519 signature method. For the WebAuthn/passkey demo, see the MCP integration example in section 6.

## 2. Install

```bash
cd A4P-python-sdk
uv sync
```

Runtime dependencies (`cryptography`, `tzdata`, `webauthn`) are declared in `pyproject.toml`; `uv sync` installs them all.

## 3. Run the Ed25519 authorization example

```bash
uv run python examples/ed25519_authorization.py
```

The script completes the full loop in one process:

1. Starts a temporary A4P HTTP Server on a random port of `127.0.0.1`;
2. Generates a temporary Ed25519 key and registers a credential for user `user-1`;
3. Prepares an Operation Mandate for the `delete_note` action (parameter `note_id=note-1`);
4. Signs the mandate with the user's private key, simulating user confirmation;
5. Submits the completion, which verifies the signature and operation consistency.

## 4. Expected result

On success the script prints a JSON result shaped like this (IDs differ per run):

```json
{
  "credentialId": "…",
  "approved": true,
  "operationId": "op_…"
}
```

On failure it prints `Ed25519 authorization example failed: …` to stderr and exits with a non-zero code.

## 5. Run the tests

```bash
uv run python -m pytest -q
```

This covers the unit, integration, and example layers (`tests/unit`, `tests/integration`, `tests/examples`).

## 6. Next: the MCP integration example (WebAuthn/passkey)

`examples/note_mcp_a4p/` demonstrates protecting a note-management MCP Server with A4P: only the high-risk tool `delete_note` requires an Operation Mandate or Intent Token. It needs a browser (on Windows, a configured Windows Hello sign-in method) and runs in three terminals:

```bash
uv sync --locked --extra demo

# Terminal 1: the A4P authorization server (default http://127.0.0.1:8961)
uv run python examples/note_mcp_a4p/run_authorization_server.py

# Terminal 2: the local user authorizer (default http://localhost:8970)
uv run python examples/note_mcp_a4p/run_user_authorizer.py

# Terminal 3: the simulated agent (run register_browser_key.py once first to enroll a passkey)
uv run python examples/note_mcp_a4p/agent_simulator.py --mode intent
```

For full steps and troubleshooting see [examples/note_mcp_a4p/README.md](../examples/note_mcp_a4p/README.md); for a UI-free end-to-end smoke test run `uv run python examples/note_mcp_a4p/smoke_test.py`.

## Further reading

- Protocol specification (roles, flows, signing and verification rules): [A4P_PROTOCOL.md](../A4P_PROTOCOL.md)
- SDK architecture and interface design: [A4P_SDK_DESIGN.md](../A4P_SDK_DESIGN.md)
- The payment-intent protocol (Java / ArkTS SDKs): [A4P Java Quick Start](../../A4P-java-sdk/docs/quick-start.md)

---

## Navigation

- [Documentation home](../../docs/README_EN.md)
- [Component matrix](../../docs/en/reference/component-matrix.md)
- [Architecture](../../docs/en/explanation/architecture.md)
