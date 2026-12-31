"""Prepare only the native Jiuwenswarm Web assets, without editing tracked host files."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))
from host_versions import check_host, CURRENT

FRONTEND = Path("jiuwenswarm/channels/web/frontend")


def build(native, output, commit):
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not npm or not shutil.which("node"):
        raise RuntimeError("Web assets missing. Install Node.js and npm or supply a native checkout with frontend/dist.")
    # prebuild generates icons and agent folders elsewhere in the host checkout.
    env = dict(os.environ, GIT_LFS_SKIP_SMUDGE="1")
    with TemporaryDirectory(prefix="jw-web-") as tmp:
        root = Path(tmp) / "host"
        env["JIUWENSWARM_DATA_DIR"] = str(Path(tmp) / "data")
        subprocess.run(["git", "clone", "--quiet", "--shared", "--no-checkout", "-c", "core.longpaths=true",
                        "--", str(native), str(root)], env=env, check=True)
        subprocess.run(["git", "-C", str(root), "checkout", "--quiet", "--detach", commit], env=env, check=True)
        cwd = root / FRONTEND
        for args in (["ci", "--include=dev", "--no-audit", "--no-fund"], ["run", "build"]):
            subprocess.run([npm, *args], cwd=cwd, env=env, check=True)
        shutil.copytree(cwd / "dist", output)


def prepare(native):
    native = native.resolve(strict=True)
    check_host("jiuwenswarm", native)
    dest = native / FRONTEND / "dist"
    if dest.is_symlink() or dest.resolve() != dest:
        raise ValueError(f"Unexpected Web destination: {dest}")
    if (dest / "index.html").is_file():
        print(f"Reusing native Web at {dest}")
        return
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise ValueError(f"Incomplete native Web at {dest}. Use a clean --native-root or -NativeRoot.")
    with TemporaryDirectory(dir=dest.parent, prefix=".opa-web-") as temp:
        output = Path(temp) / "dist"
        build(native, output, CURRENT["jiuwenswarm"]["commit"])
        if not (output / "index.html").is_file():
            raise RuntimeError("Native Web build did not produce dist/index.html")
        if dest.exists():
            dest.rmdir()  # Only an empty directory may be replaced.
        output.rename(dest)
    print(f"Native Web ready at {dest}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", type=Path, required=True)
    args = parser.parse_args()
    try:
        prepare(args.native)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
