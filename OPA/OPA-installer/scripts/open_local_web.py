"""Open only the current instance's loopback Web with an isolated owner cookie."""
import argparse
from pathlib import Path

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lifecycle import open_owner


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument("run", type=Path)
    parser.add_argument("--browser", choices=("edge", "chrome"), default="edge")
    parser.add_argument("--check", action="store_true", help="Verify the native login form headlessly and exit")
    parser.add_argument("--account", help="Verify the signed-in demo account")
    args = parser.parse_args()
    open_owner(args.port, args.run, check=args.check, navigate=True, account=args.account,
               channel="chrome" if args.browser == "chrome" else "msedge")


if __name__ == "__main__":
    main()
