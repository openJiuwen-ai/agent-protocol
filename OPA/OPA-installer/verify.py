"""Validation shared by the build gate and the offline installer."""
from hashlib import sha256
import json
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


def verify(root, fingerprint):
    public = (root / "public.key").read_bytes()
    if sha256(public).hexdigest() != fingerprint.lower():
        raise ValueError("Unexpected OPA publisher key")
    sums = (root / "checksums.sha256").read_bytes()
    Ed25519PublicKey.from_public_bytes(public).verify((root / "signature").read_bytes(), sums)
    files = json.loads(sums)
    paths = list(root.rglob("*"))
    if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in paths):
        raise ValueError("Links in distribution")
    names = {p.relative_to(root).as_posix() for p in paths if p.is_file()}
    if names != set(files) | {"public.key", "signature", "checksums.sha256"}:
        raise ValueError("Missing or unexpected files")
    for name, digest in files.items():
        if sha256((root / name).read_bytes()).hexdigest() != digest:
            raise ValueError(f"Changed file: {name}")
    manifest = json.loads((root / "plugin.yaml").read_bytes())
    if manifest["schema_version"] != 1 or manifest["id"] != "opa":
        raise ValueError("Unsupported plugin")
    if "gateway_patch" in manifest:
        raise ValueError("Legacy Gateway patch bundles are unsupported. Use a native Gateway release.")
    return manifest


def check_gateway(path, manifest, bundle):
    """Verify the signed service commit and native Peer SDK."""
    from importlib.util import module_from_spec, spec_from_file_location
    script = Path(__file__).resolve().parent / "scripts/gateway_checkout.py"
    spec = spec_from_file_location("opa_gateway_checkout", script)
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    if "gateway_patch" in manifest:
        raise ValueError("Legacy Gateway patch bundles are unsupported")
    mod.verify_gateway(path, dict(commit=manifest["gateway"], branch=manifest["gateway_branch"]))
    return str(path.resolve())


if __name__ == "__main__":
    import sys
    print(verify(Path(__file__).resolve().parent, sys.argv[1]))
