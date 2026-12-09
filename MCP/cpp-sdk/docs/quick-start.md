# MCP C++ SDK Quick Start

> Goal: build the MCP C++ SDK, run the server example and the tool client example, and complete one `ListTools` → `CallTool` round trip.
>
> 中文: [quick-start_zh.md](quick-start_zh.md)

## 1. Prerequisites

| Dependency | Requirement |
| --- | --- |
| OS | Linux (primary validation platform) / macOS |
| Compiler | C++17 or later |
| CMake | ≥ 3.15 |
| System libraries | OpenSSL ≥ 1.1.1, libcurl, libevent ≥ 2.1.12, nlohmann_json ≥ 3.11.2 (missing third-party libraries are fetched automatically by CMake) |

Install system dependencies (pick one per distribution):

```bash
# Ubuntu / Debian
sudo apt install build-essential cmake libssl-dev libcurl4-openssl-dev libevent-dev nlohmann-json3-dev
# RHEL / CentOS / Fedora / EulerOS
sudo yum install gcc-c++ cmake openssl-devel libcurl-devel libevent-devel
# macOS
brew install cmake openssl curl libevent nlohmann-json
```

The repo also provides a one-shot script, `bash scripts/install_deps.sh` (installs only the OpenSSL and libcurl development packages, not the compiler or CMake).

## 2. Build the SDK

```bash
cd MCP/cpp-sdk
bash scripts/build.sh
```

This is a Release build producing `output/lib/libmcp.so`. Common variants:

```bash
bash scripts/build.sh -t Debug --with-tests   # with unit tests (MCP_ENABLE_TESTS=ON)
bash scripts/build.sh --coverage               # coverage build (implies --with-tests)
bash scripts/build.sh -i                       # install (requires sudo)
```

Trim switches: `--no-client` / `--no-server` / `--no-http` / `--asan` / `-s` (stdio unit tests).

## 3. Run the examples

`scripts/run_example.sh` builds and runs all examples in turn (the server is started automatically):

```bash
bash scripts/run_example.sh          # default server endpoint http://127.0.0.1:8000/mcp
bash scripts/run_example.sh -p 9000  # custom port
```

| Example | Demonstrates |
| --- | --- |
| `example/server_example` | Streamable HTTP server: echo / async_echo / progress tools, Prompt, Resource, Resource Template, Completion; optional `--auth` Bearer auth, `--stateless`, `--isJsonResponseDisable` |
| `example/client_example/tool_example` | Initialize, SendPing, ListTools (pagination), CallTool, Complete, Progress |
| `example/client_example/prompt_example` | ListPrompts, GetPrompt |
| `example/client_example/resource_example` | ListResources, ReadResource, SubscribeResource |
| `example/client_example/sampling_example` | Server-initiated sampling (`SetSamplingCreateMessageCallback`) |
| `example/python_mcp_client.py` / `python_mcp_server.py` | Cross-language interop with the official Python MCP SDK |

The tool client prints the tools registered by the server and calls the echo tool — completing the "client → server → tool execution → response" loop.

## 4. Run the tests

```bash
bash scripts/build.sh -t Debug --with-tests
cd build && ctest --output-on-failure
```

Note: integration tests use fixed ports (for example 8001) and must run serially (`ctest -j1`, or `ctest -R mcp_client_tests --output-on-failure -j1`). For the coverage report use `bash scripts/run_ut.sh` (gcovr; HTML output under `test_output/`).

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| Third-party libraries such as `nlohmann_json` missing | Fetched at build time via `third_party/third_party.cmake` FetchContent (needs network), or install the system package first |
| Logs polluting the protocol channel in stdio mode | With stdio transport you must redirect logs to a file via `SetLogCallback`; never write to stdout |
| Occasional port conflicts in integration tests | Caused by fixed ports; run serially as described above |

## Next steps

- API documentation index: [docs/api/README.md](api/README.md) (client / server / protocol mapping)
- Dependencies and versions: [docs/dependencies.md](dependencies.md)
- Logging / error handling: [docs/logging.md](logging.md), [docs/errors.md](errors.md)
- Component selection: [Choose a component](../../../docs/en/how-to/choose-a-component.md)

---

## Navigation

- [Documentation home](../../../docs/README_EN.md)
- [Build and test](../../../docs/en/how-to/build-and-test.md)
- [Architecture](../../../docs/en/explanation/architecture.md)
