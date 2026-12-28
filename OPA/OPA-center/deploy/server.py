"""Stage or activate a server-built Center package on the OPA host."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ARCHIVE = HERE.parent / "dist" / "opa-center-linux-x86_64.tar.gz"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--activate", type=Path, metavar="STAGED_PATH")
    args = parser.parse_args()
    if sys.platform != "linux" or os.geteuid() != 0:
        parser.error("run on the OPA server as root")
    if "publicUrl: https://opa-ioa.com:9000/opa/v1/center" not in (
        Path("/etc/opa-center/center.yaml").read_text().splitlines()
    ):
        parser.error("unexpected Center endpoint")
    os.umask(0o077)
    files = [ARCHIVE, HERE / "upgrade.py", HERE / "opa-center.service"]
    manifest = "".join(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.name}\n" for f in files)
    if args.activate:
        work = args.activate
        if not (re.fullmatch(r"/var/tmp/opa-center\.[a-zA-Z0-9_-]+", str(work))
                and work.resolve(strict=True) == work and work.stat().st_uid == 0
                and not work.stat().st_mode & 0o077):
            parser.error("unexpected staging directory")
    else:
        work = Path(tempfile.mkdtemp(prefix="opa-center.", dir="/var/tmp"))
        for path in files:
            shutil.copyfile(path, work / path.name)
        (work / "package.sha256").write_text(manifest)
    if (work / "package.sha256").read_text() != manifest:
        parser.error("package changed since staging")
    subprocess.run(["sha256sum", "--check", "--strict", "--quiet", "-"],
                   input=manifest, text=True, cwd=work, check=True)
    action = "activate" if args.activate else "stage"
    subprocess.run([sys.executable, "-I", "upgrade.py", action], cwd=work, check=True)
    if not args.activate:
        print("Verified staging directory:", work)


if __name__ == "__main__":
    main()
