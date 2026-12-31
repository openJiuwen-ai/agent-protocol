"""One cold, bounded JS context per request. Never load a workspace Python module."""
import json
import os
from pathlib import Path
import subprocess
import sys


def run(source, payload):
    import quickjs
    # Isolated Python bootstrap. The caller passes only pinned JS bytes + JSON.
    bootstrap = Path(__file__).resolve()
    lib = Path(quickjs.__file__).resolve().parents[1]
    data = json.dumps([source, payload], ensure_ascii=True, allow_nan=False).encode("ascii")
    if len(data) > 2_000_000:
        raise PermissionError("resource input limit")
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
    proc = subprocess.run([sys.executable, "-I", "-S", "-B", str(bootstrap), str(lib)],
                          env=env, cwd=bootstrap.parent, input=data, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=6, close_fds=True)
    if proc.returncode or len(proc.stdout) > 1_000_000:
        raise PermissionError("resource failed")
    return json.loads(proc.stdout)


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    import quickjs
    source, payload = json.load(sys.stdin.buffer)
    vm = quickjs.Context()
    vm.set_memory_limit(24 << 20)
    vm.set_max_stack_size(512 << 10)
    vm.set_time_limit(.35)
    # No callable back into Python. No std, os, filesystem, sockets or imports.
    vm.eval('"use strict";\n' + source)
    vm.set("inputJSON", json.dumps(payload, ensure_ascii=True))
    result = vm.eval("JSON.stringify(invoke(JSON.parse(inputJSON)))")
    if not isinstance(result, str) or len(result) > 900000:
        sys.exit(2)
    sys.stdout.buffer.write(result.encode("utf-8"))
