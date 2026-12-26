"""Verify an offline Center release on a database copy before live activation."""
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

import yaml


SITE = "opa-ioa.com"
PUBLIC_PORT = 9000
URL = f"https://{SITE}:{PUBLIC_PORT}/opa/v1/center"
ETC = Path("/etc/opa-center")
STATE = Path("/var/lib/opa-center")
DB = STATE / "center.sqlite3"
CURRENT = Path("/opt/opa-center/current")
UNIT = Path("/etc/systemd/system/opa-center.service")
CFG = ETC / "center.yaml"
CA = ETC / "tls/preview-9000/ca.crt"
UPSTREAM = ETC / "tls/loopback.pem"
ARCHIVE = Path("opa-center-linux-x86_64.tar.gz")
SERVICE = ACCOUNT = "opa-center"
PORT = 18444


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def check(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def snapshot(source, target):
    check(source.resolve() == source and source.is_file() and not target.exists(), "invalid DB path")
    with closing(sqlite3.connect(f"file:{source}?mode=ro", uri=True)) as src, \
            closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
        check(dst.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "DB integrity")
        check(not dst.execute("PRAGMA foreign_key_check").fetchall(), "foreign keys")
        check(dst.execute("SELECT url FROM registry_meta WHERE id=1").fetchone() == (URL,),
              "wrong database URL")


def config():
    cfg = yaml.safe_load(CFG.read_text())
    check(cfg["listen"] == "127.0.0.1:18443" and cfg["publicUrl"] == URL
          and cfg["database"] == str(DB) and "bootstrap" not in cfg
          and cfg["discovery"]["modelDir"] == str(CURRENT / "models/zh-static-v1")
          and cfg["discovery"]["cursorKeyFile"] == str(ETC / "cursor.key")
          and cfg["tls"]["certFile"] == str(UPSTREAM)
          and cfg["tls"]["keyFile"] == str(UPSTREAM.with_suffix(".key")),
          "unexpected Center paths or bootstrap still enabled")
    return cfg


def probe(port):
    for _ in range(60):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                break
        except OSError:
            time.sleep(.2)
    trust = CA if port == PUBLIC_PORT else UPSTREAM
    data = run("curl", "-fsS", "--noproxy", "*", "--max-time", "8", "--cacert", trust,
               "--connect-to", f"{SITE}:{PUBLIC_PORT}:127.0.0.1:{port}",
               "-H", "Content-Type: application/json",
               "--data", '{"jsonrpc":"2.0","id":1,"method":"Query","params":{"resource":"profile"}}',
               URL, capture_output=True).stdout
    check(json.loads(data)["error"]["data"]["errorCode"] == "UNAUTHENTICATED", "anonymous access")
    print("verified HTTPS Center on", port, flush=True)


def owned(path):
    shutil.chown(path, user=ACCOUNT, group=ACCOUNT)
    path.chmod(0o600)


@contextmanager
def candidate(release, tmp):
    db = tmp / DB.name
    cfg = tmp / CFG.name
    snapshot(DB, db)
    owned(db)
    trial = config()
    trial["listen"] = f"127.0.0.1:{PORT}"
    trial["database"] = str(db)
    trial["discovery"]["modelDir"] = str(release / "models/zh-static-v1")
    cfg.write_text(yaml.safe_dump(trial))
    owned(cfg)
    shutil.chown(tmp, user=ACCOUNT, group=ACCOUNT)
    proc = subprocess.Popen([release / SERVICE, "--config", cfg], user=ACCOUNT, group=ACCOUNT,
                            extra_groups=[], cwd=tmp)
    try:
        yield
        check(proc.poll() is None, "candidate exited")
    finally:
        proc.terminate()
        proc.wait(timeout=8)


def trial_id(release):
    # Reject activation after a configuration change or another deployment.
    return "\n".join((release.name, str(CURRENT.resolve(strict=True)),
                      hashlib.sha256(CFG.read_bytes()).hexdigest()))


def stage(release):
    check(release.resolve() == release and release != CURRENT.resolve(), "unexpected release directory")
    if not release.exists():
        release.mkdir(mode=0o755)
        run("tar", "--no-same-owner", "-xzf", ARCHIVE, "-C", release)
    run("sha256sum", "--quiet", "-c", "SHA256SUMS", cwd=release)
    run("chmod", "-R", "a+rX", release)
    expected = trial_id(release)
    with tempfile.TemporaryDirectory(prefix="opa-center-") as tmp:
        with candidate(release, Path(tmp)):
            probe(PORT)
    Path("trial.ok").write_text(expected)


def switch(release):
    link = CURRENT.with_name("next-" + secrets.token_hex(8))
    link.symlink_to(release)
    link.replace(CURRENT)


def activate(release):
    check(Path("trial.ok").read_text() == trial_id(release), "stage first or repeat staging")
    check(release.resolve() == release, "unexpected release directory")
    run("sha256sum", "--quiet", "-c", "SHA256SUMS", cwd=release)
    previous = CURRENT.resolve(strict=True)
    check(previous.parent == release.parent and previous != release, "unexpected previous release")
    backup = Path(tempfile.mkdtemp(prefix="opa-center-", dir="/var/backups"))
    print("rollback directory", backup, flush=True)
    (backup / "previous.release").write_text(str(previous))
    shutil.copy2(UNIT, backup / UNIT.name)
    shutil.copy2(CFG, backup / CFG.name)
    run("systemctl", "stop", SERVICE)
    ready = False
    try:
        snapshot(DB, backup / DB.name)
        ready = True
        switch(release)
        run("install", "-m", "644", UNIT.name, UNIT)
        run("systemctl", "daemon-reload")
        run("systemctl", "enable", "--now", SERVICE)
        probe(18443)
        probe(PUBLIC_PORT)
        run("systemctl", "is-active", SERVICE, "nginx")
        pid = run("systemctl", "show", "-p", "MainPID", "--value", SERVICE,
                  capture_output=True, text=True).stdout.strip()
        check(Path("/proc", pid, "exe").resolve() == release / SERVICE, "running binary differs")
    except BaseException:
        if ready:
            run("systemctl", "stop", SERVICE)
            shutil.copy2(backup / UNIT.name, UNIT)
            for suffix in ("", "-wal", "-shm"):
                path = DB.with_name(DB.name + suffix)
                if path.exists():
                    shutil.move(path, backup / ("failed" + suffix))
            snapshot(backup / DB.name, DB)
            owned(DB)
            switch(previous)
        run("systemctl", "daemon-reload")
        run("systemctl", "enable", "--now", SERVICE)
        raise
    print("live release", release.name)


if __name__ == "__main__":
    os.umask(0o077)
    os.chdir(Path(__file__).resolve().parent)
    lock = open("/run/lock/opa-center-upgrade.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    run("sha256sum", "--quiet", "-c", "package.sha256")
    config()
    run("nginx", "-t")
    run("systemctl", "is-active", SERVICE, "nginx")
    probe(PUBLIC_PORT)
    release = CURRENT.parent / "releases" / hashlib.sha256(ARCHIVE.read_bytes()).hexdigest()
    {"stage": stage, "activate": activate}[sys.argv[1]](release)
