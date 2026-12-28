"""Run a controlled Relay comparison against independent copies of both site templates."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if os.geteuid() == 0 or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}:
        parser.error("use an unprivileged private network namespace")
    repo = Path(__file__).resolve().parents[3]
    sources = ["OPA-center/openapi.yaml", "OPA-center/tests/relay_v3.py",
               "OPA-center/tests/https_acceptance.py", "OPA-relay/docs/frame.schema.json",
               "OPA-center/deploy/opa-center.nginx", "OPA-relay/opa-relay.conf"]
    sources += ["OPA-center/deploy/test/" + name + ".py" for name in
                ("capacity", "capacity_plan", "capacity_http", "perf", "workload", "metrics")]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for rel in sources:
            (root/rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(repo/rel, root/rel)
        model = Path("OPA-center/models/zh-static-v1")
        shutil.copytree(repo/model, root/model)
        conf = root / "OPA-relay/opa-relay.conf"
        conf.write_bytes(b"nchan_shared_memory_size 2G;\n" + conf.read_bytes())
        return subprocess.call([sys.executable, "-B", "-u", str(root / "OPA-center/deploy/test/capacity.py"),
                                str(args.binary.resolve()), "--case", "relay", "--output", str(args.output.resolve())])


if __name__ == "__main__":
    sys.exit(main())
