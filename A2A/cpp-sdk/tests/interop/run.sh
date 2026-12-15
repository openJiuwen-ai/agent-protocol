#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
sdk=$(realpath ../..)
bin=$(mktemp -d)
trap 'rm -f "$bin/client" "$bin/server"; rmdir "$bin"' EXIT
for target in client server; do
    g++ -std=c++17 -fsanitize=address -I "$sdk/include" "$target.cpp" \
        -L "$sdk/output/lib" -Wl,-rpath,"$sdk/output/lib" -la2a -o "$bin/$target"
done

run_pair() (
    echo "$1 -> $2"
    case "$2" in
        cpp) "$bin/server" & ;;
        python) python server.py & ;;
        node) node server.mjs & ;;
    esac
    pid=$!
    trap 'kill "$pid" 2>/dev/null || true; wait "$pid" || true' EXIT
    for attempt in {1..100}; do
        kill -0 "$pid"
        if curl -fs http://127.0.0.1:18765/.well-known/agent-card.json >/dev/null; then
            break
        fi
        sleep 0.1
    done
    case "$1" in
        cpp) timeout 25 "$bin/client" ;;
        python) timeout 25 python client.py ;;
        node) timeout 25 node client.mjs ;;
    esac
)
run_pair cpp cpp
run_pair python cpp
run_pair node cpp
run_pair cpp python
run_pair cpp node
