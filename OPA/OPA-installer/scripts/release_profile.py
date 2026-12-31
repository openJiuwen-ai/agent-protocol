"""ZIP assets and host selection for local acceptance, independent of source-mode pins."""
from hashlib import sha256
import json
from tempfile import TemporaryDirectory
import os
from pathlib import Path
import shutil
import subprocess
import sys


def check_host(root, commit):
    root = Path(root).resolve()
    top, head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "--show-toplevel", "HEAD"],
                                         encoding="utf8").splitlines()
    if Path(top).resolve() != root or head != commit:
        raise ValueError(f"Expected {commit} at {root}")


class Profile:
    def __init__(self, home):
        self.home = Path(home).resolve()
        self.bundle = self.home / "bundle"
        self.info = json.loads((self.home / "acceptance.json").read_bytes())
        self.gateway = Path(self.info["gateway"])
        self.swarm = Path(self.info["swarm"])
        self.worker = Path(self.info["worker_python"])
        self.lib = self.home / "instance/gateway/lib"
        self.source = self.lib / "opa_gateway_plugins"

    def validate(self):
        from importlib.util import module_from_spec, spec_from_file_location
        verifier = Path(__file__).resolve().parents[1] / "verify.py"
        spec = spec_from_file_location("opa_release_verify", verifier)
        mod = module_from_spec(spec)
        spec.loader.exec_module(mod)
        manifest = mod.verify(self.bundle, self.info["publisher"])
        if manifest.get("worker_gateway") != self.info.get("worker_gateway"):
            raise ValueError("Worker Gateway revision differs from the signed ZIP")
        if manifest.get("gateway_patch") or manifest.get("gateway_branch"):
            mod.check_gateway(self.gateway, manifest, self.bundle)
        else:
            check_host(self.gateway, manifest["gateway"])
        check_host(self.swarm, manifest["jiuwenswarm"])
        if not self.worker.is_file():
            raise ValueError("Missing Worker interpreter")
        gateway = {"opa_gateway_plugins", "opa_service", "opa_tool_common"}
        worker = {"opa_tool", "opa_tool_common"}
        for role, expected in (("gateway", gateway), ("worker", worker)):
            lib = self.home / "instance" / role / "lib"
            actual = {name for name in gateway | worker if (lib / name).is_dir()}
            if role == "gateway" and not (lib / "opa_service/communication/transport.py").is_file():
                raise ValueError("Missing built-in Gateway service communication module")
            if actual != expected:
                raise ValueError(f"Invalid ZIP package layout for {role}: {sorted(actual ^ expected)}")
        return manifest

    def ensure_instance(self, home, account, agent, *, web, binding=None, password_env=None):
        """Install once per identity/transport. Never reconfigure an existing installation in place."""
        from lifecycle import clean_environment

        profile = "direct" if binding else "relay"
        if not home.exists():
            home.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=home.parent) as tmp:
                command = [self.info["gateway_python"], "-I", "-B", str(self.bundle / "install.py"),
                           "--home", str(home), "--publisher", self.info["publisher"],
                           "--target", "all", "--profile", profile,
                           "--gateway-root", str(self.gateway), "--swarm-root", str(self.swarm),
                           "--gateway-python", self.info["gateway_python"], "--worker-python", str(self.worker),
                           "--account", account, "--agent", agent]
                if web:
                    command.append("--web")
                if binding:
                    path = Path(tmp) / "binding.json"
                    path.write_text(json.dumps(binding), encoding="utf8")
                    command.extend(["--binding", str(path)])
                subprocess.run(command, check=True, timeout=175, env=clean_environment(password_env))
        info = json.loads((home / "instance.json").read_bytes())
        settings = json.loads((home / "gateway/settings.json").read_bytes())
        opa = settings["gateway"]["opa_local_integration"]
        expected = dict(local=account, profile=profile, web=web, gateway_root=str(self.gateway),
                        worker_root=str(self.swarm), worker_python=str(self.worker),
                        gateway_python=self.info["gateway_python"],
                        digest=sha256((self.bundle / "checksums.sha256").read_bytes()).hexdigest())
        if (any(info.get(k) != v for k, v in expected.items())
                or opa["managed_bindings"].get(account, {}).get("agent") != agent
                or any((home / name).read_bytes() != (self.bundle / name).read_bytes()
                       for name in ("launch.py", "lifecycle.py"))):
            raise ValueError(f"Installed instance mismatch at {home}. Choose a new profile.")

    def paths(self, role):
        base = self.home / "instance" / role
        roots = [self.swarm] if role == "worker" else []
        if role != "worker" or not self.info.get("worker_gateway"):
            roots.append(self.gateway)
        return os.pathsep.join(map(str, [*roots, base / "lib", base / "vendor"]))

    def stage(self, destination, direct=False):
        if destination.exists():
            raise FileExistsError(destination)
        return Path(shutil.copytree(self.bundle / "gateway", destination,
                                     ignore=None if direct else shutil.ignore_patterns("opa_protocol")))


PROFILE = Profile(os.environ["OPA_ACCEPTANCE_HOME"]) if os.getenv("OPA_ACCEPTANCE_HOME") and __name__ != "__main__" else None


def validate_install(profile):
    manifest = profile.validate()
    home = profile.home / "instance"
    info = json.loads((home / "instance.json").read_bytes())
    if (manifest.get("managed_launch") != 1 or not info["web"] or info["local"] != "local-web"
            or info["profile"] != "relay" or set(info["roles"]) != {"gateway", "worker"}):
        raise ValueError("Select a full local Web Relay installation")
    if info["digest"] != sha256((profile.bundle / "checksums.sha256").read_bytes()).hexdigest():
        raise ValueError("Instance digest differs from the verified ZIP")
    for name in ("launch.py", "lifecycle.py"):
        if (home / name).read_bytes() != (profile.bundle / name).read_bytes():
            raise ValueError(f"Installed {name} differs from the verified ZIP")
    for role, root in (("gateway", profile.gateway), ("worker", profile.swarm)):
        if (Path(info[role + "_root"]) != root or
                Path(info[role + "_python"]) != Path(profile.info[role + "_python"])):
            raise ValueError(f"Wrong {role} root or interpreter")
    if Path(sys.executable).absolute() != Path(info["gateway_python"]).absolute():
        raise ValueError("Use the installed Gateway interpreter")
    checker = Path(__file__).with_name("check_source_origin.py")
    for role in ("gateway", "worker"):
        subprocess.run([info[role + "_python"], "-I", "-B", checker, profile.gateway, profile.home], check=True)
    return home


def main():
    p = Profile(sys.argv[1])
    m = p.validate()
    print("ZIP verified:", m["version"], m["source"])


if __name__ == "__main__":
    main()
