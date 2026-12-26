"""Exercise explicit upgrade, wrong schema refusal and transaction rollback."""
import argparse
from pathlib import Path
import sqlite3
import subprocess
import tempfile

from https_acceptance import ROOT, Service


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("previous", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        s = Service(args.binary, root, ROOT / "models/zh-static-v1")
        s.configure()
        (root / "old.toml").write_text("""
[server]
listen = "127.0.0.1:18445"
tls_cert_file = "ca"
tls_key_file = "key"
[[organizations]]
domain = "example.test"
public_url = "https://localhost"
[storage]
sqlite_file = "registry.db"
[security]
session_signing_key_file = "session.pem"
lease_retry_key_file = "cursor"
[directory]
extension_uri = "urn:opa:directory:v1"
""")
        s.run("openssl", "genpkey", "-algorithm", "Ed25519", "-out", "session.pem")
        s.run(str(args.previous.resolve()), "--config", "old.toml", "--bootstrap-admin", "admin",
              "--bootstrap-password-file", "password")
        (root / "password").unlink()
        assert subprocess.run(s.cmd, capture_output=True, timeout=8).returncode != 0
        with sqlite3.connect(s.db) as db:
            db.execute("UPDATE agent_cards SET skills_json='[{}]'")
        upgrade = [*s.cmd, "--migrate"]
        assert subprocess.run(upgrade, capture_output=True, timeout=8).returncode != 0
        with sqlite3.connect(s.db) as db:
            assert db.execute("SELECT count(*) FROM accounts").fetchone() == (1,)
            assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='users'").fetchall()
            db.execute("UPDATE agent_cards SET skills_json='[]', description='信贷', semantic_opt_in=1, unreachable_hint='   '")
        s.run(*upgrade)
        assert subprocess.run(upgrade, capture_output=True, timeout=8).returncode != 0
        try:
            s.start()
            auth = s.manage()
            user = s.call("Query", {"resource": "user"}, auth)["items"][0]
            assert user["defaultAgent"] == "admin-defaultagent" and user["role"] == "admin"
            card = s.call("Query", {"resource": "profile", "text": "信贷"}, auth)["items"][0]
            assert card["name"] == "admin" and card["route"] is None
            assert "unreachableHint" not in card
            assert card["description"] == "信贷" and card["enabled"]
            assert s.login("admin")
        finally:
            s.stop()
        print("PASS explicit migration, failed migration rollback, preserved password and default mapping")


if __name__ == "__main__":
    main()
