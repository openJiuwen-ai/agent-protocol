"""Narrow the bracket after a successful default Relay confirmation and a higher failed probe."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path

from relay_limits import ROOT, digest, environment, trial


def refine(low, high, run):
    # Every newly accepted point must pass two full independent windows.
    while high - low > max(1, low * .05):
        mid = (low + high) // 2
        if run(mid) and run(mid):
            low = mid
        else:
            high = mid
    return low, high


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("previous", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if os.geteuid() == 0 or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}:
        parser.error("use an unprivileged private network namespace")
    binary = args.binary.resolve(strict=True)
    data = json.loads(args.previous.read_text(encoding="utf-8"))
    low = data["confirmed"]
    if (data["profile"] != "relay_limits" or data["environment"] != environment()
            or data["site_sha256"] != digest([ROOT / "deploy/opa-center.nginx", ROOT.parent / "OPA-relay/opa-relay.conf"])
            or data["binary_sha256"] != hashlib.sha256(binary.read_bytes()).hexdigest()
            or not low or any(r["phase"] != "confirm" or r["level"] != low or r["status"] != "pass"
                              for r in data["trials"][-2:])):
        parser.error("incompatible Relay confirmation")
    high = min((r["level"] for r in data["trials"] if r["phase"] != "closed"
                and r["status"] != "pass" and r["level"] > low), default=low)
    data["refinement"] = dict(started=datetime.now(timezone.utc).isoformat(),
                              offset=len(data["trials"]), low=low, high=high,
                              sha256=hashlib.sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest())

    def run(rate):
        row = trial(binary, "confirm", rate)
        data["trials"].append(row)
        print("refine", rate, row["status"], row["elapsed_s"], row["work"]["errors"], flush=True)
        return row["status"] == "pass"

    with args.output.open("x", encoding="utf-8") as file:
        data["confirmed"], data["refinement"]["upper"] = refine(low, high, run)
        data["ended"] = datetime.now(timezone.utc).isoformat()
        json.dump(data, file, ensure_ascii=False)
        file.write("\n")


if __name__ == "__main__":
    main()
