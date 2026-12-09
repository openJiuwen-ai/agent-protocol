# A2A C++ SDK Quick Start

> Goal: build the A2A C++ SDK with examples, run the Hello World server and client for one message round trip, then try the streaming example.
>
> 中文: [quick-start_zh.md](quick-start_zh.md)

## 1. Prerequisites

| Dependency | Requirement |
| --- | --- |
| OS | Linux (glibc or musl, primary validation platform) / macOS |
| Compiler | C++17 or later (GCC ≥ 9 / Clang ≥ 10) |
| CMake | ≥ 3.15 |
| System libraries | OpenSSL ≥ 1.1.1, libcurl, libevent ≥ 2.1.12, nlohmann_json ≥ 3.11.2 |
| Script environment | All `scripts/*.sh` must run under **bash** (`sh` / dash fails on `set -o pipefail`); macOS additionally needs GNU coreutils (`gtimeout`) |

Install system dependencies:

```bash
# Ubuntu / Debian
sudo apt install build-essential cmake libssl-dev libcurl4-openssl-dev libevent-dev nlohmann-json3-dev
# RHEL / CentOS / Fedora
sudo yum install gcc-c++ cmake openssl-devel libcurl-devel libevent-devel
# macOS
brew install cmake pkgconf openssl@3 curl libevent nlohmann-json coreutils
```

## 2. Build the SDK and examples

```bash
cd A2A/cpp-sdk
bash scripts/install_deps.sh   # install system dependencies (optional; elevation only for package installs)
bash scripts/build.sh -e           # -e also builds examples -> output/lib/liba2a.so, output/bin/*
```

Common variants:

```bash
bash scripts/build.sh              # core library only
bash scripts/build.sh -u -t Debug  # with unit tests
```

## 3. Run the Hello World example

One-shot smoke run (recommended for first validation): the script starts the server in the background, runs the helloworld / streaming clients in turn to check them, then stops the server:

```bash
bash scripts/run_example.sh
```

The default example port is `8888`, and the JSON-RPC endpoint is `http://127.0.0.1:8888/jsonrpc`; override the port with an environment variable:

```bash
A2A_EXAMPLE_PORT=9000 bash scripts/run_example.sh
```

Two-terminal mode (server stays up, convenient while iterating on the client):

```bash
export LD_LIBRARY_PATH="$(pwd)/output/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

# Terminal A: run the server in the foreground (stop with Ctrl+C)
./output/bin/helloworld_server -i 127.0.0.1 -p 8888

# Terminal B: once the server is listening, run the client (discovers the Agent Card, then sends a message)
./output/bin/helloworld_client -i 127.0.0.1 -p 8888
```

The server must be running before the client starts, with matching `-i` / `-p` on both ends.

## 4. Streaming and timeout-semantics examples

```bash
export LD_LIBRARY_PATH="$(pwd)/output/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

# Streaming: task status and artifact updates (client uses message/stream); server first, then client
./output/bin/streaming_server -i 127.0.0.1 -p 8888
./output/bin/streaming_client -i 127.0.0.1 -p 8888

# Timeout-semantics verification: built-in TCP stub (accepts but never replies); no real server needed
./output/bin/timeout_client    # exit code = number of failed scenarios, expected 0
```

## 5. Run the tests

```bash
bash scripts/run_ut.sh                    # includes coverage and ASAN by default
bash scripts/run_ut.sh --no-coverage --no-asan   # faster; the PR gate uses --no-coverage
```

Manually: `bash scripts/build.sh -u -t Debug && cd build && ctest --output-on-failure -V` (with `LD_LIBRARY_PATH` pointing at `output/lib`).

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| Script fails with a `Syntax error` | It was run with `sh`; always use `bash scripts/...` |
| Example cannot find `liba2a.so` | `LD_LIBRARY_PATH=$(pwd)/output/lib` not set |
| Client cannot connect / wrong port | The examples do not listen on a fixed port by default — pass `-i` / `-p` explicitly and keep them identical on both ends |
| `run_example.sh` timeout control broken on macOS | Install GNU coreutils (`gtimeout`) |
| conda environment interferes with system libraries | conda's `libcurl` / `openssl` conflict with system versions; deactivate conda while building |

## Next steps

- API documentation index: [docs/api/README.md](api/README.md) (Agent Card discovery / client / server / protocol mapping)
- Error handling and exception hierarchy: [docs/errors.md](errors.md)
- Dependencies: [docs/dependencies.md](dependencies.md)
- Component selection: [Choose a component](../../../docs/en/how-to/choose-a-component.md)

---

## Navigation

- [Documentation home](../../../docs/README_EN.md)
- [Build and test](../../../docs/en/how-to/build-and-test.md)
- [Architecture](../../../docs/en/explanation/architecture.md)
