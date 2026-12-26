"""Exercise both presets against a real HTTPS Center using disposable storage."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import tempfile
import time

from https_acceptance import Service, PATH, ROOT


def refused(service, **settings):
    service.config["permission"] = settings
    service.configure()
    with sqlite3.connect(service.db) as db:
        before = list(db.iterdump())
    result = subprocess.run(service.cmd, timeout=6, capture_output=True)
    assert result.returncode != 0
    with sqlite3.connect(service.db) as db:
        assert before == list(db.iterdump()), "failed startup changed the directory"


def suite(s):
    call = s.call
    s.start()
    s.http(None, path="/opa/v1/registry", status=404)
    assert s.http(None, path="/", status=307)[1]["Location"] == PATH + "/"
    page = s.http(None, path=PATH + "/")[0]
    assert b'"selfRegistration":true' in page and b'maxAgentsPerUser' not in page
    params = {"resource": "user", "data": {"username": "Owner", "password": s.password,
              "displayName": "Owner Name", "agent": {"name": "home", "profile": {
                  "name": "primary", "displayName": "Front Desk", "description": "接待"}}}}
    for extra in ({"permissions":[]}, {"enabled":True}, {"role":"user"}, {"defaultAgent":"home"}):
        call("Create", {**params, "data": {**params["data"], **extra}}, error="INVALID_PARAMS")
    call("Create", params, {"Cookie":"opa_session=expired"}, "UNAUTHENTICATED")
    call("Create", params, {"Authorization":"Bearer missing"}, "UNAUTHENTICATED")
    call("Create", {"resource":"agent"}, error="UNAUTHENTICATED")

    def attempt(i):
        req = {"method":"Create", "params":params, "id":i, "jsonrpc":"2.0"}
        raw, headers = s.http(json.dumps(req).encode())
        assert "Set-Cookie" not in headers
        return json.loads(raw)

    with ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(attempt, range(4)))
    assert sum("result" in r for r in replies) == 1
    assert [r["error"]["data"]["errorCode"] for r in replies if "error" in r] == ["ALREADY_EXISTS"] * 3
    created = next(r["result"] for r in replies if "result" in r)
    assert created["username"] == "owner"
    admin = s.manage()
    stale = s.manage("owner")
    login = {"username":"OWNER","password":s.password,"purpose":"management"}
    call("CreateSession", {**login, "password":"bad"}, stale, "UNAUTHENTICATED", rid="login-fail")
    call("Query", {"resource":"user"}, stale)
    me = call("CreateSession", login, stale)
    call("Query", {"resource":"user"}, stale, "UNAUTHENTICATED")
    with sqlite3.connect(s.db) as db:
        remaining = db.execute("SELECT min(expires) FROM management").fetchone()[0]/1000 - time.time()
        assert 43150 < remaining <= 43201
    call("Create", params, me, "FORBIDDEN")
    bad_agent = {"resource":"agent","data":{"username":"owner","name":"extra","userRevision":created["userRevision"]}}
    for actor in (me, admin):
        call("Create", bad_agent, actor, "FORBIDDEN")
    call("CreateSession", {**login, "purpose":"binding", "agents":["home","extra"]}, error="FORBIDDEN")
    for resource in ("user", "agent"):
        call("Query", {"resource":resource, "text":""}, me, "INVALID_PARAMS")

    def row(kind="user", name="owner", actor=None):
        return call("Query", {"resource":kind, "filter":{"username" if kind=="user" else "name":name}}, actor or me)["items"][0]

    def account(patch, error=None, actor=None, **extra):
        return call("Update", {"resource":"user", "filter":{"username":"owner"}, "patch":patch,
                    "revision":row(actor=actor)["revision"], **extra}, actor or me, error)

    original = row()
    assert original["defaultAgent"] == "home" and len(original["permissions"]) == 14
    for field in ({"role":"admin"}, {"permissions":[]}, {"enabled":True}):
        account({"displayName":"must not change", **field}, "FORBIDDEN")
    assert row() == original
    for key, value, count in (("displayName","front",1), ("displayName","owner",0), ("keyword","owner name",1)):
        assert len(call("Query", {"resource":"profile","filter":{key:value}}, me)["items"]) == count
    first = row("profile","primary")
    assert first["displayName"] == "Front Desk" and first["enabled"] and first["visible"]
    extra = call("Create", {"resource":"profile","data":{"name":"second", "agent":"home"}}, me)
    profile = row("profile","second")
    assert not profile["enabled"] and not profile["visible"]
    call("Update", {"resource":"profile", "filter":{"name":"second"}, "revision":extra["revision"],
                    "patch":{"visible":True, "enabled":True, "displayName":"二号"}}, me)
    holder = s.login("owner")
    call("Create", params, holder, "FORBIDDEN")
    call("CreateSession", login, holder, "UNAUTHENTICATED")
    call("Query", {"resource":"user"}, {**holder, **me}, "UNAUTHENTICATED")
    key = call("ReportHeartbeat", {"seq":1, "route":"r-"+secrets.token_hex(16),
                                  "publicKeys":[s.key()[1]]}, holder)["kids"][0]
    call("Update", {"resource":"publicKey","filter":{"username":"owner","kid":key},
                    "patch":{"status":"revoked"}}, me)
    call("Query", {"resource":"profile"}, holder, "UNAUTHENTICATED")
    for_retirement = s.login("owner")
    old_key = call("ReportHeartbeat", {"seq":1,"route":"r-"+secrets.token_hex(16),
                                      "publicKeys":[s.key()[1]]}, for_retirement)["kids"][0]
    pending = s.login("owner")
    new_password = secrets.token_urlsafe()
    account({"password":new_password}, "INVALID_PARAMS")
    account({"password":new_password}, "FORBIDDEN", currentPassword="incorrect")
    account({"password":new_password}, currentPassword=s.password)
    call("Query", {"resource":"user"}, me, "UNAUTHENTICATED")
    call("CloseSession", {}, pending, "UNAUTHENTICATED")
    call("CreateSession", login, error="UNAUTHENTICATED")
    login["password"] = new_password
    me = call("CreateSession", login)
    account({"enabled":False}, currentPassword=new_password)
    call("Query", {"resource":"user"}, me, "UNAUTHENTICATED")
    call("CreateSession", login, error="UNAUTHENTICATED")
    account({"enabled":True}, actor=admin)
    me = call("CreateSession", login)
    previous = row()
    s.stop()
    refused(s, preset="regulated")
    for limit in (1, 2, None):
        refused(s, maxAgentsPerUser=limit)
    refused(s, selfRegistration=None)
    refused(s, preset="unknown")
    refused(s, defaultUserPermissions=["user.setRole"])
    refused(s, adminPermissions=["user.update","user.update"])
    del s.config["permission"]
    s.start()
    assert row() == previous
    account({"permissions":["user.update","profile.update"]}, actor=admin)
    account({"password":"disabled"}, "FORBIDDEN", currentPassword=new_password)
    s.stop()
    s.config["permission"] = {"preset":"regulated"}
    s.start()
    call("Create", params, error="FORBIDDEN")
    account({"permissions":["agent.create", "profile.create"]}, actor=admin)
    for actor in (admin, me):
        call("Create", bad_agent, actor, "FORBIDDEN")
    call("CreateSession", {**login, "purpose":"binding", "agents":["home","extra"]}, error="FORBIDDEN")
    call("Create", {"resource":"profile","data":{"name":"third","agent":"home"}}, me)
    account({"permissions":["user.update","profile.update"]}, actor=admin)
    s.stop()
    del s.config["permission"]
    s.start()
    call("Create", params, error="FORBIDDEN")
    call("Create", bad_agent, admin, "FORBIDDEN")
    assert row()["defaultAgent"] == "home"
    s.stop()
    s.config["permission"] = {"preset":"open"}
    s.start()
    assert row()["permissions"] == ["user.update","profile.update"]
    account({"permissions":["user.delete","agent.delete"]}, actor=admin)

    def remove(error=None):
        call("Delete", {"resource":"user","filter":{"username":"owner"},"revision":row()["revision"],
                        "currentPassword":new_password,"cascade":True}, me, error)
    remove("FORBIDDEN")
    account({"permissions":["user.delete","agent.delete","profile.delete"]}, actor=admin)
    remove()
    call("Query", {"resource":"user"}, me, "UNAUTHENTICATED")
    call("Create", params, error="ALREADY_EXISTS")
    assert not call("Query", {"resource":"user","filter":{"username":"owner"}}, admin)["items"]
    reopened = call("Create", {"resource":"user","data":{"username":"owner","password":s.password,
                        "agent":{"name":"new-home","profile":{"name":"new-primary"}}}})
    assert reopened["userRevision"] != created["userRevision"]
    me = s.manage("owner")
    call("Update", {"resource":"publicKey","filter":{"username":"owner","kid":old_key},
                    "patch":{"status":"revoked"}}, me, "FORBIDDEN")
    historic = {"resource":"publicKey", "filter":{"agent":"home","kid":old_key}}
    assert call("Query", historic, me)["items"] == []
    assert call("Query", historic, admin)["items"][0]["status"] == "retired"

    call("Delete", {"resource":"agent", "filter":{"name":"new-home"}, "cascade":True,
                    "revision":row("agent","new-home")["revision"]}, me)
    assert row()["defaultAgent"] is None

    def replace_agent(i):
        data = {"username":"owner", "userRevision":reopened["userRevision"], "name":f"candidate-{i}"}
        req = {"method":"Create", "params":{"resource":"agent","data":data},
               "id":f"replace-{i}", "jsonrpc":"2.0"}
        raw, _ = s.http(json.dumps(req).encode(), me if i % 2 else admin)
        return json.loads(raw)

    with ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(replace_agent, range(4)))
    winner, = [r["result"]["name"] for r in replies if "result" in r]
    assert [r["error"]["data"]["errorCode"] for r in replies if "error" in r] == ["FORBIDDEN"] * 3
    assert row()["defaultAgent"] == winner
    assert [a["name"] for a in call("Query", {"resource":"agent"}, me)["items"]] == [winner]
    s.stop()
    print("PASS open self-service, concurrent registration and agent creation, cookie replacement, mixed grants, "
          "revocation, password/freeze, conflict rollback, preset persistence and deletion")


def upgrade_policy(s):
    # Reconstruct the old unlimited directory, including policy overrides.
    s.config["permission"] = {"preset":"regulated", "selfRegistration":True}
    s.start()
    admin = s.manage()
    owner = s.call("Create", {"resource":"user","data":{"username":"alice","password":s.password,
                     "agent":{"name":"alice-work","profile":{"name":"work"}}}}, admin)
    s.stop()
    with sqlite3.connect(s.db) as db:
        expected = json.loads(db.execute("SELECT effective FROM center_policy").fetchone()[0])
        db.execute("UPDATE center_policy SET format=1,effective=?",
                   (json.dumps({**expected, "maxAgentsPerUser":None}),))
        db.execute("DROP INDEX one_agent_per_user")
        db.execute("CREATE INDEX agents_by_user ON agents(username)")
        db.execute("INSERT INTO agents VALUES ('second','alice','Second','a2')")
    for preset in ("regulated", "open"):
        refused(s, preset=preset)
    with sqlite3.connect(s.db) as db:
        db.execute("DELETE FROM agents WHERE name='second'")
    del s.config["permission"]
    s.start()
    assert b'"selfRegistration":true' in s.http(None, path=PATH + "/")[0]
    alice, = s.call("Query", {"resource":"user","filter":{"username":"alice"}}, admin)["items"]
    assert alice["userRevision"] == owner["userRevision"] and alice["defaultAgent"] == "alice-work"
    s.call("Create", {"resource":"agent","data":{"username":"alice", "name":"new",
                     "userRevision":owner["userRevision"]}}, admin, "FORBIDDEN")
    s.stop()
    with sqlite3.connect(s.db) as db:
        version, raw = db.execute("SELECT format,effective FROM center_policy").fetchone()
        assert version == 2 and json.loads(raw) == expected
        try:
            db.execute("INSERT INTO agents VALUES ('new','alice','New','a3')")
        except sqlite3.IntegrityError as e:
            assert "agents.username" in str(e)
        else:
            raise AssertionError("database accepted a second agent")
    print("PASS single-agent upgrade, old policy retention, incompatible directory rollback")


def legacy_policy(s):
    # Model the last pre-policy three-level schema and its old signing audience.
    s.start()
    admin = s.manage()
    for who, rights in (("old",["profile.update"]), ("empty",[])):
        s.call("Create", {"resource":"user", "data":{"username":who, "password":s.password,
               "permissions":rights}}, admin)
    s.stop()
    with sqlite3.connect(s.db) as db:
        db.execute("DROP TABLE center_policy")
        db.execute("UPDATE registry_meta SET url=?", (s.url.replace("/center","/registry"),))
    refused(s, preset="open")
    del s.config["permission"]
    s.start()
    s.call("Query", {"resource":"user"}, admin, "UNAUTHENTICATED")
    admin = s.manage()
    s.call("Create", {"resource":"user","data":{}}, error="FORBIDDEN")
    rows = {u["username"]:u for u in s.call("Query", {"resource":"user"}, admin)["items"]}
    assert rows["old"]["permissions"] == ["profile.update","profile.setEnabled","profile.setVisibility"]
    assert rows["empty"]["permissions"] == []
    s.call("Update", {"resource":"user","filter":{"username":"old"}, "revision":rows["old"]["revision"],
           "patch":{"permissions":["profile.update"]}}, admin)
    s.stop()
    s.start()
    old, = s.call("Query", {"resource":"user","filter":{"username":"old"}}, admin)["items"]
    assert old["permissions"] == ["profile.update"]
    s.stop()
    print("PASS unmarked policy migration, previous audience invalidation, preservation and no regrant")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    args = parser.parse_args()
    for test in (suite, upgrade_policy, legacy_policy):
        with tempfile.TemporaryDirectory(prefix="opa-center-") as tmp:
            service = Service(args.binary, Path(tmp), ROOT / "models/zh-static-v1")
            try:
                test(service)
            finally:
                service.stop()
