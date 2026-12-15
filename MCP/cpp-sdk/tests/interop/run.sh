#!/usr/bin/env bash
set -eu
sdk=$PWD/MCP/cpp-sdk
root=$PWD
work=$(mktemp -d)
cd "$work"
cp "$sdk/tests/interop/matrix.py" .
g++ -std=gnu++17 -I"$sdk/include/mcp" "$sdk/tests/interop/peer.cpp" -L"$sdk/output/lib" -lmcp -Wl,-rpath,"$sdk/output/lib" -o peer
failed=0
for mode in env modern; do
    python=$root/$mode/bin/python
    for transport in http stdio; do
        for side in cpp python; do
            client=(./peer "$mode" "$transport" "$python")
            server=("$python" matrix.py serve http)
            if [[ $side == python ]]; then
                client=("$python" matrix.py client "$transport")
                server=(./peer serve http)
            fi
            log=$mode-$transport-$side
            : >calls
            if [[ $transport == http ]]; then
                "${server[@]}" >"$log.server" 2>&1 &
                pid=$!
                for attempt in {1..100}; do
                    if (echo > /dev/tcp/127.0.0.1/18764) 2>/dev/null; then
                        break
                    fi
                    sleep 0.1
                done
            fi
            status=0
            timeout 18 "${client[@]}" >"$log.client" 2>&1 || status=$?
            if [[ $transport == http ]]; then
                kill "$pid" 2>/dev/null || true
                wait "$pid" || true
            fi
            echo "$log status=$status calls=$(wc -l <calls)"
            if [[ $status != 0 || $(wc -l <calls) != 1 ]]; then
                failed=1
                tail -4 "$log.client"
            fi
        done
    done
done
exit "$failed"
