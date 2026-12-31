"""Run under each isolated interpreter so PYTHONPATH cannot mask a stale wheel."""
from importlib.util import find_spec
from importlib.metadata import distribution
import json
from pathlib import Path
import sys


def check_worker(commit):
    client = distribution("openjiuwen-agent-gateway")
    origin = json.loads(client.read_text("direct_url.json") or "{}")
    if origin.get("vcs_info", {}).get("commit_id") != commit:
        raise ValueError(f"Expected Worker openjiuwen-agent-gateway at {commit}")
    expected = client.locate_file("agent_gateway/__init__.py")
    spec = find_spec("agent_gateway")
    if not spec or not spec.origin or not expected.is_file() or not expected.samefile(spec.origin):
        raise ValueError("Worker Gateway client is shadowed")


def check_source(root, profile=None, *, worker=False):
    if profile:
        info = json.loads((Path(profile) / "acceptance.json").read_bytes())
        if Path(info["gateway"]) != Path(root).resolve():
            raise ValueError("ZIP Gateway root mismatch")
        if info.get("worker_gateway") and Path(sys.executable).absolute() == Path(info["worker_python"]).absolute():
            return check_worker(info["worker_gateway"])
        sys.path.insert(0, str(root))
    expected = (Path(root) / "agent_gateway" / "__init__.py").resolve()
    spec = find_spec("agent_gateway")
    actual = Path(spec.origin).resolve() if spec and spec.origin else None
    if worker and not profile and actual != expected and actual is not None:
        import os
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from host_versions import CURRENT, check_host
        from lifecycle import worker_gateway
        pin = CURRENT["gateway"].get("worker_dependency")
        if pin:
            from opa_layout import host_home
            home = host_home()
            sdk = os.getenv("OPA_WORKER_GATEWAY_ROOT") or home / ".test-runtime" / ("worker-gateway-" + pin[:9])
            check_host("gateway", root)
            expected = Path(worker_gateway(sdk, pin)) / "agent_gateway/__init__.py"
            if actual == expected:
                return
    if actual != expected or not expected.is_file():
        raise ValueError(
            f"{sys.executable} resolves agent_gateway to {actual}, expected {expected}. "
            "Run host setup with the same OPA_GATEWAY_ROOT."
        )
    if profile:
        return
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from host_versions import check_host
    check_host("gateway", root)
    if not (expected.parent / "peer").is_dir():
        raise ValueError(f"Missing native Gateway Peer SDK in {root}")


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--worker-commit"]:
            check_worker(sys.argv[2])
        else:
            args = sys.argv[1:]
            worker = args[-1:] == ["--worker"]
            check_source(*(args[:-1] if worker else args), worker=worker)
    except ValueError as error:
        raise SystemExit(str(error)) from None
