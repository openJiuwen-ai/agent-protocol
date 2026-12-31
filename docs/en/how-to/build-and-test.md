# Build and Test Guide

This guide collects the build and test entry points for every agent-protocol component: the repository root provides unified CI entry scripts, and each component directory provides its own build / test scripts and commands.

## 1. Repository-level CI entry points (recommended)

Run from the repository root:

```bash
bash scripts/build-sdk.sh <project> [project options...]
```

| Project | Notes |
| --- | --- |
| `A4P-java-sdk` | Delegates to `A4P-java-sdk/scripts/build.sh build` (pass the subcommand as `bash scripts/build-sdk.sh A4P-java-sdk build`) |
| `A4P-arkts-sdk` | Delegates to its `scripts/build.sh`; ArkTS builds need the SDK sources and toolchain supplied separately |
| `MCP/cpp-sdk` | Delegates to its `scripts/build.sh` |
| `A2A/cpp-sdk` | Delegates to its `scripts/build.sh` |
| `intelli_router` | Delegates to its `scripts/build.sh` (builds a wheel) |

```bash
bash scripts/run-ut.sh <project>
```

Currently supports `A4P-java-sdk` (`scripts/ut.sh`, SDK + example tests + JaCoCo) and `MCP/cpp-sdk` (`scripts/run_ut.sh`).

Both entry points log to `scripts/build.log` / `scripts/ut.log` at the repository root.

## 2. Per-component build and test commands

### MCP C++ SDK (`MCP/cpp-sdk`, Linux / macOS required)

```bash
bash scripts/install_deps.sh            # optional: installs OpenSSL / libcurl dev packages
bash scripts/build.sh                   # Release -> output/lib/libmcp.so
bash scripts/build.sh -t Debug --with-tests
cd build && ctest --output-on-failure    # integration tests use fixed ports; ctest -j1 if needed
bash scripts/run_ut.sh                   # coverage + HTML report (test_output/)
sh scripts/run_example.sh               # build and run all examples
```

### A2A C++ SDK (`A2A/cpp-sdk`, Linux / macOS required)

```bash
bash scripts/install_deps.sh   # optional: install system dependencies; elevation only for package installs (review the script first)
bash scripts/build.sh -e                 # core library + examples -> output/lib/ and output/bin/
bash scripts/run_ut.sh --no-coverage     # the PR gate command (coverage and ASAN by default)
bash scripts/run_example.sh              # smoke: starts the server in the background, then the clients
```

Note: all scripts must run under **bash** (`sh` / dash fails); before running examples `export LD_LIBRARY_PATH="$(pwd)/output/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"` (the `${VAR:+…}` form avoids a trailing empty element when the variable is unset — the dynamic linker treats an empty element as the current directory).

### A2X Registry (`AgentRegistry`, Python ≥ 3.10)

```bash
pip install -e '.[full]'   # or lite mode: pip install -e .
a2x-registry               # start (default 127.0.0.1:8000)

# Tests
pip install -e '.[dev]'
python -m pytest
```

### OPA (`OPA`)

From `OPA/`, check the contracts and examples offline using Python 3.11+ with PyYAML, `jsonschema>=4.18`, and rfc3339-validator.

```bash
python -B -X utf8 OPA-center/docs/check_contracts.py
python -B OPA-relay/tests/test_contracts.py
python -m pytest -q OPA-client/worker/tests/test_skill_sources.py OPA-client/tests/test_dependencies.py
```

Run the [directory build and Rust tests](../../../OPA/OPA-center/deploy/README.md) only on the server. Deploy the [message relay](../../../OPA/OPA-relay/README.md) separately using Nginx and Nchan.

The last command checks client Skills and package boundaries with pytest. See [client regression tests](../../../OPA/OPA-client/README.md#依赖与回归测试) for the host and service dependencies of the full suite.

### A4P Python SDK (`A4P-python-sdk`, Python ≥ 3.10 + uv)

```bash
uv sync
uv run python -m pytest -q
```

Coverage: `uv run --with pytest-cov python -m pytest --cov=a4p --cov-branch -q`.

### A4P Java SDK (`A4P-java-sdk`, JDK ≥ 17, Maven ≥ 3.9)

```bash
mvn test && mvn package           # native Maven
bash scripts/build.sh ut          # SDK + example tests, reports under outputs/
```

A Docker build environment (based on the official Maven image) is also provided: `docker build -t a4p-java-build:17 A4P-java-sdk/docker`.

### A4P ArkTS SDK (`A4P-arkts-sdk`, DevEco Studio 5.0+ / API 12)

```bash
bash scripts/build.sh [--ohpm <path>] [--hvigorw <path>]
# Artifacts: a4p/build/default/outputs/default/a4p.har
#            a4p/build/default/outputs/ohosTest/a4p-ohosTest-unsigned.hap
```

The on-device hypium suites (300+ cases) run in DevEco Studio against `a4p/src/ohosTest`; the CLI artifact is an unsigned HAP, so sign it before installing on a device or emulator (e.g. via DevEco Studio automatic signing).

### IntelliRouter (`intelli_router`, Python ≥ 3.9)

```bash
pip install -e ".[test]"
python3 -m pytest tests/ -v
bash scripts/build.sh    # build a wheel (uv build, falls back to python -m build)
```

### openjiuwen-e2a (`openjiuwen-e2a`, Python ≥ 3.11)

```bash
uv sync --group dev
uv run python -m pytest -q
```

## 3. Notes

- **Platform differences**: Linux is the primary validation platform for both C++ SDKs, macOS second; ArkTS builds need the HarmonyOS toolchain — see `A4P-arkts-sdk/docker/` for the Docker alternative.
- **Script interpreters**: `A2A/cpp-sdk` scripts are sensitive to `set -o pipefail` and must run under bash; MCP's `run_example.sh` is POSIX sh.
- **Fixed ports**: MCP integration tests use fixed ports such as 8001 and conflict when parallelized — run them serially as documented.
- **Build isolation**: components build and install independently with no cross-dependencies; cross-repository dependencies (for example agent-gateway consuming `openjiuwen-e2a`) are pinned via git subdirectory + commit.

---

## Navigation

- [Documentation home](../../README_EN.md)
- [Component matrix](../reference/component-matrix.md)
- [Quick Start: MCP C++ SDK](../../../MCP/cpp-sdk/docs/quick-start.md) (per-component quick starts live in each component's docs/ — see the documentation index)
