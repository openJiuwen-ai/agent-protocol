"""Launch each capacity profile separately and retain its original measurements."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

CASES = ("exact", "keyword", "semantic", "dialogue", "relay", "relay-2g")
HERE = Path(__file__).resolve().parent


def bundle(runs, selection="all"):
    return {"schema": 1, "profile": "capacity_suite", "selection": selection, "runs": runs}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--case", choices=CASES)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if os.geteuid() == 0 or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}:
        parser.error("use an unprivileged private network namespace")
    runs = []
    code = 0
    with args.output.open("x", encoding="utf-8") as file, tempfile.TemporaryDirectory() as tmp:
        for name in ([args.case] if args.case else CASES):
            script = {"relay": "relay_limits.py", "relay-2g": "relay_pool.py"}.get(name, "capacity.py")
            path = Path(tmp) / (name + ".json")
            cmd = [sys.executable, "-B", "-u", str(HERE / script), str(args.binary), "--output", str(path)]
            if script == "capacity.py":
                cmd.extend(["--case", name])
            status = subprocess.call(cmd)
            if name == "relay" and not status:
                refined = Path(tmp) / "refined.json"
                status = subprocess.call([sys.executable, "-B", "-u", str(HERE / "relay_refine.py"),
                                          str(args.binary), str(path), "--output", str(refined)])
                if not status:
                    path = refined
            if not path.is_file() or not path.stat().st_size:
                return 2
            result = json.loads(path.read_text(encoding="utf-8"))
            runs.append({"scenario": name, "data": result})
            file.seek(0)
            json.dump(bundle(runs, args.case or "all"), file, ensure_ascii=False)
            file.write("\n")
            file.truncate()
            file.flush()
            if status or result["status"] != "complete":
                code = max(code, 1 if result["status"] == "unconfirmed" else 2)
    return code


if __name__ == "__main__":
    sys.exit(main())
