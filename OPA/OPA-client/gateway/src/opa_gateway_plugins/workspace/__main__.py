"""Manage local, user-approved resource bindings. Never accept paths from an Agent."""
import argparse
import json
from pathlib import Path
from types import SimpleNamespace

from . import binding, database, digest, identity, inspect_folder, publish, require


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["inspect", "bind", "status", "revoke"])
    parser.add_argument("--folder", type=Path)
    for name in ("org", "username", "agent", "revision", "card", "approve"):
        parser.add_argument("--" + name)
    parser.add_argument("--visitor", action="append", default=[])
    args = parser.parse_args()
    if args.action in {"inspect", "bind"}:
        if not args.folder:
            parser.error("--folder required")
        root = args.folder.absolute()
        plan = inspect_folder(root)
        if plan["tools"]:
            from .runner import run
            require(run("function invoke(x){return x}", {"ready":True}) == {"ready":True})
        if args.action == "inspect":
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            print("Approval digest", digest(plan))
            return
    user = SimpleNamespace(org=args.org, username=args.username, agent=args.agent, revision=args.revision)
    identity(user)
    if args.action == "bind":
        version = publish(user, root, card=args.card, visitors=args.visitor, expected=args.approve)
        print("Bound", version)
    elif args.action == "status":
        plan = binding(user)
        if not plan:
            print("Unbound")
            return
        require(inspect_folder(plan["root"])["pins"] == plan["pins"])
        print(json.dumps({k: plan[k] for k in ("version", "root", "card", "visitors")}, ensure_ascii=False))
    elif args.action == "revoke":
        with database(True) as db:
            db.execute("DELETE FROM publication WHERE id=?", (identity(user),))
        print("Unbound. Private data retained.")


if __name__ == "__main__":
    main()
