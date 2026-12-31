"""Resolve acceptance dependencies from the native Jiuwenswarm contract."""
import argparse
from pathlib import Path
import re
import tomllib


def gateway_pin(metadata, name):
    """Preserve Git revisions even when pip runs with --no-sources."""
    deps = [line for line in metadata["project"]["dependencies"]
            if re.match(re.escape(name) + r"(?=\s|[<>=!~@]|$)", line)]
    if len(deps) != 1:
        raise ValueError(f"Expected a single Gateway {name} pin")
    source = metadata.get("tool", {}).get("uv", {}).get("sources", {}).get(name, {})
    if "git" in source:
        url = f"git+{source['git']}@{source.get('rev', '')}"
        if source.get("subdirectory"):
            url += "#subdirectory=" + source["subdirectory"]
    elif "@" in deps[0]:
        url = deps[0].split("@", 1)[1].strip()
    elif re.fullmatch(re.escape(name) + r"\s*==\s*[\w.+-]+", deps[0]):
        return deps[0]
    else:
        raise ValueError(f"Expected a version or Git commit for {name}")
    if not re.fullmatch(r"git\+\S+@[0-9a-fA-F]{7,40}(?:#subdirectory=[^\s#]+)?", url):
        raise ValueError(f"Expected a pinned Git commit for {name}")
    return f"{name} @ {url}"


def overrides(native, gateway=None, role=None, *, worker_sdk=None):
    with (native / "pyproject.toml").open("rb") as stream:
        dependencies = tomllib.load(stream)["project"]["dependencies"]
    if gateway is not None and (role is not None or any(
            dep.startswith("openjiuwen-agent-gateway @ ") for dep in dependencies)):
        # Replace the upstream Git requirement with this checkout and its E2A pin.
        with (gateway / "pyproject.toml").open("rb") as stream:
            metadata = tomllib.load(stream)
        # Both interpreters use the service's E2A pin. Keep the Worker's
        # native Core and SDK separate from the Gateway service checkout.
        lines = [gateway_pin(metadata, "openjiuwen-e2a")]
        if worker_sdk is not None and metadata["project"]["name"] == "agent-gateway":
            if role == "gateway":
                raise ValueError("Worker SDK cannot be used by Gateway")
            lines.append("-e " + worker_sdk.resolve().as_uri())
            lines.extend(d for d in dependencies if d.startswith(("openjiuwen @ git+", "openjiuwen-security==")))
        elif role != "worker":
            lines.insert(0, metadata["project"]["name"] + " @ " + gateway.resolve().as_uri())
        if role == "gateway":
            if "openjiuwen" in metadata.get("tool", {}).get("uv", {}).get("sources", {}):
                lines.append(gateway_pin(metadata, "openjiuwen"))
            return "\n".join(lines) + "\n"
    else:
        protocol = [item for item in dependencies if item.startswith(("openjiuwen-e2a @ ", "openjiuwen-e2a=="))]
        if len(protocol) != 1:
            raise ValueError("Native Jiuwenswarm must declare exactly one openjiuwen-e2a source")
        lines = [protocol[0]]
    lines.extend(item for item in dependencies if item.startswith("openjiuwen-runtime-foundation=="))
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", type=Path, required=True)
    parser.add_argument("--native", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--worker-output", type=Path)
    parser.add_argument("--worker-sdk", type=Path)
    parser.add_argument("--role", choices=("gateway", "worker"))
    parser.add_argument("--verified-zip-hosts", action="store_true")
    args = parser.parse_args()
    if not args.verified_zip_hosts:
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import host_versions
        host_versions.check_pair(args.gateway, args.native)
    if args.worker_output:
        # Source installation passes both local checkouts as editable roots.
        # An additional named file URL would force uv to build a wheel instead.
        if args.role or not args.worker_sdk:
            parser.error("--worker-output requires --worker-sdk and no --role")
        gateway = overrides(args.native, args.gateway, "gateway").splitlines()
        if gateway[0].startswith("agent-gateway @ "):
            gateway.pop(0)
        args.output.write_text("\n".join(gateway) + "\n", encoding="utf-8")
        args.worker_output.write_text(overrides(args.native, args.gateway, worker_sdk=args.worker_sdk), encoding="utf-8")
    else:
        args.output.write_text(overrides(args.native, args.gateway, args.role, worker_sdk=args.worker_sdk), encoding="utf-8")


if __name__ == "__main__":
    main()
