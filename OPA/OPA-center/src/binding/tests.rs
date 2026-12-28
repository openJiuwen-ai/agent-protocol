use super::*;
use base64::{engine::general_purpose::URL_SAFE_NO_PAD as B64, Engine};
use ed25519_dalek::{Signer, SigningKey};
use sha2::{Digest, Sha256};

const HEARTBEAT: &str = "ReportHeartbeat";
const CLOSE: &str = "CloseSession";
const ROUTE: &str = "r-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const URL: &str = "https://center.bank.example/opa/v1/center";
const TOKEN: &str = "<access-B>";

fn setup(db: &Connection) -> Result<Ctx<'_>> {
    db.execute_batch("PRAGMA foreign_keys=ON;")?;
    crate::storage::schema(db)?;
    db.execute_batch("
        INSERT INTO users(username,generation,password,display,default_agent,revision)
        VALUES('alice','gen-a','unused','Alice','work','ua');
        INSERT INTO agents VALUES('work','alice','Work','a1');
        INSERT INTO profiles(name,agent,display,description,skills,enabled,visible,semantic,revision)
        VALUES('Test','work','Test','Test','[]',1,1,0,'p');")?;
    Ok(Ctx {
        db,
        now: 1_800_000_000_000,
        key: &[0; 32],
        url: URL,
        policy: &crate::TEST_POLICY,
        model: None,
    })
}

fn start(ctx: &Ctx, token: &str, names: &[&str]) -> Result<Auth> {
    login(
        ctx,
        "alice",
        "gen-a",
        &json!({"agents":names}),
        token,
        ctx.now + 600_000,
    )?;
    Ok(Auth {
        username: "alice".to_string(),
        generation: "gen-a".to_string(),
        sid: digest(token),
        admin: false,
        management: false,
        permissions: vec![],
    })
}

fn rpc(ctx: &Ctx, auth: &Auth, method: &str, p: &Value) -> Result<Value> {
    let tx = ctx.db.unchecked_transaction()?;
    identity(ctx, &auth.sid, method)?;
    let value = control(ctx, auth, method, p)?;
    tx.commit()?;
    Ok(value)
}

fn public(seed: u8) -> String {
    format!(
        "MCowBQYDK2VwAyEA{}",
        B64.encode(
            SigningKey::from_bytes(&[seed; 32])
                .verifying_key()
                .as_bytes()
        )
    )
}

fn initial(keys: &[u8]) -> Value {
    json!({"seq":1,"route":ROUTE,"publicKeys":keys.iter().copied().map(public).collect::<Vec<_>>()})
}

fn signed(seed: u8, kid: &str, method: &str, mut p: Value) -> Value {
    let input = json!({"aud":URL,"method":method,"params":p,"sig":{"alg":"EdDSA","kid":kid},
        "tokenHash":format!("sha256:{:x}",Sha256::digest(TOKEN.as_bytes()))});
    let sig = SigningKey::from_bytes(&[seed; 32]).sign(format!("OPA3-CONTROL\n{input}").as_bytes());
    p["sig"] = json!({"alg":"EdDSA","kid":kid,"value":B64.encode(sig.to_bytes())});
    p
}

#[test]
fn documented_control_signature_binds_url_method_and_payload() -> Result<()> {
    let db = Connection::open_in_memory()?;
    let mut ctx = setup(&db)?;
    let a = start(&ctx, TOKEN, &["work"])?;
    // Independent vector from README, step 3-04.
    db.execute("INSERT INTO binding_keys(kid,username,generation,public_key,sid,position)
      VALUES('kb1','alice','gen-a','MCowBQYDK2VwAyEADB9zI4ekYf9ZviyWCIIKWNMQr0N83qGckXAP1GCj8RY',?1,0)",[&a.sid])?;
    let mut p = json!({"seq":2,"sig":{"alg":"EdDSA","kid":"kb1",
        "value":"g-ChoWambNyunDlSBFuGPcCJjwjzjoo2frZ9OQFWs_XgpY4g8VJbm8tdoJlZRv0mN9cnsuT2ZZR0wUS__Y-1Dg"}});
    keys::verify(&ctx, &a.sid, HEARTBEAT, &p)?;
    assert!(keys::verify(&ctx, &a.sid, CLOSE, &p).is_err());
    ctx.url = "https://example.com/opa/v1/center";
    assert!(keys::verify(&ctx, &a.sid, HEARTBEAT, &p).is_err());
    ctx.url = URL;
    p["route"] = json!(ROUTE);
    assert!(keys::verify(&ctx, &a.sid, HEARTBEAT, &p).is_err());
    Ok(())
}

#[test]
fn pending_overlap_cancel_expiry_and_atomic_takeover() -> Result<()> {
    let db = Connection::open_in_memory()?;
    let mut ctx = setup(&db)?;
    let a = start(&ctx, TOKEN, &["work"])?;
    for (names, code) in [
        (json!([]), "INVALID_PARAMS"),
        (json!(["work", "work"]), "INVALID_PARAMS"),
        (json!(["work", "lab"]), "FORBIDDEN"),
        (json!(["lab"]), "FORBIDDEN"),
    ] {
        let p = json!({"agents":names});
        let err = login(&ctx, "alice", "gen-a", &p, "rejected", ctx.now + 600_000).unwrap_err();
        assert_eq!(err.code, code);
        identity(&ctx, &a.sid, HEARTBEAT)?;
    }
    let b = start(&ctx, "two", &["work"])?;
    assert!(identity(&ctx, &a.sid, HEARTBEAT).is_err());
    assert_eq!(
        identity(&ctx, &b.sid, "Query").unwrap_err().code,
        "INVALID_STATE"
    );
    for _ in 0..2 {
        assert_eq!(rpc(&ctx, &b, CLOSE, &json!({}))?, json!({"agents":[]}));
    }
    assert!(rpc(&ctx, &b, HEARTBEAT, &initial(&[1])).is_err());
    let c = start(&ctx, "three", &["work"])?;
    ctx.now += PENDING_MS;
    assert!(rpc(&ctx, &c, HEARTBEAT, &initial(&[1])).is_err());
    let d = start(&ctx, "four", &["work"])?;
    let r = rpc(&ctx, &d, HEARTBEAT, &initial(&[1]))?;
    assert_eq!(
        rpc(&ctx, &d, CLOSE, &json!({})).unwrap_err().code,
        "INVALID_STATE"
    );
    let e = start(&ctx, "five", &["work"])?;
    for bad in [
        initial(&[1]),
        initial(&[2, 2]),
        initial(&[]),
        json!({"seq":1,"route":ROUTE,"publicKeys":[format!("MCowBQYDK2VwAyEA{}",B64.encode([0;32]))]}),
    ] {
        assert_eq!(
            rpc(&ctx, &e, HEARTBEAT, &bad).unwrap_err().code,
            "INVALID_PARAMS"
        );
        assert_eq!(rpc(&ctx, &d, HEARTBEAT, &initial(&[1]))?, r);
    }
    let r2 = rpc(&ctx, &e, HEARTBEAT, &initial(&[2]))?;
    assert_eq!(r2["bindingVersion"], 2);
    assert_eq!(
        rpc(&ctx, &d, HEARTBEAT, &initial(&[1])).unwrap_err().code,
        "BINDING_REPLACED"
    );
    assert_eq!(view(&ctx, "work")?["keys"][0]["kid"], r2["kids"][0]);
    Ok(())
}

#[test]
fn lease_reconnect_rotation_replay_and_revoke() -> Result<()> {
    let db = Connection::open_in_memory()?;
    let mut ctx = setup(&db)?;
    let a = start(&ctx, TOKEN, &["work"])?;
    let r = rpc(&ctx, &a, HEARTBEAT, &initial(&[1, 2]))?;
    let k = r["kids"][0].as_str().unwrap();
    let k2 = r["kids"][1].as_str().unwrap();
    let mut other = start(&ctx, "other", &["work"])?;
    other.generation = "another".into();
    assert_eq!(
        history(&ctx, &other, "work", k)?["items"][0]["status"],
        "active"
    );
    ctx.now += LEASE_MS;
    assert_eq!(view(&ctx, "work")?, json!({"route":null}));
    assert_eq!(history(&ctx, &other, "work", k)?["items"], json!([]));
    assert_eq!(rpc(&ctx, &a, HEARTBEAT, &initial(&[1, 2]))?, r);
    let late = signed(1, k, HEARTBEAT, json!({"seq":2}));
    assert_eq!(
        rpc(&ctx, &a, HEARTBEAT, &late).unwrap_err().code,
        "LEASE_EXPIRED"
    );
    let rotate = signed(
        1,
        k,
        HEARTBEAT,
        json!({"seq":2,"route":ROUTE,"publicKeys":[public(2),public(3)]}),
    );
    let published = rpc(&ctx, &a, HEARTBEAT, &rotate)?;
    assert_eq!(published["kids"][0], k2);
    assert_eq!(published["bindingVersion"], 2);
    assert_eq!(
        history(&ctx, &a, "work", k)?["items"][0]["status"],
        "retired"
    );
    ctx.now += 1;
    assert_eq!(rpc(&ctx, &a, HEARTBEAT, &rotate)?, published);
    assert_eq!(
        rpc(&ctx, &a, HEARTBEAT, &late).unwrap_err().code,
        "IDEMPOTENCY_CONFLICT"
    );
    for (seq, code) in [(3, "UNAUTHENTICATED"), (4, "INVALID_SEQUENCE")] {
        let bad = signed(1, k, HEARTBEAT, json!({"seq":seq}));
        assert_eq!(rpc(&ctx, &a, HEARTBEAT, &bad).unwrap_err().code, code);
    }
    revoke(&ctx, "alice", k)?;
    let renew = signed(2, k2, HEARTBEAT, json!({"seq":3}));
    assert_eq!(rpc(&ctx, &a, HEARTBEAT, &renew)?["bindingVersion"], 2);
    revoke(&ctx, "alice", k2)?;
    assert_eq!(view(&ctx, "work")?, json!({"route":null}));
    assert!(rpc(&ctx, &a, HEARTBEAT, &renew).is_err());
    for kid in published["kids"].as_array().unwrap() {
        assert_eq!(
            history(&ctx, &a, "work", kid.as_str().unwrap())?["items"][0]["status"],
            "revoked"
        );
    }
    Ok(())
}

#[test]
fn explicit_exit_retries_do_not_affect_new_owner() -> Result<()> {
    let db = Connection::open_in_memory()?;
    let mut ctx = setup(&db)?;
    let a = start(&ctx, TOKEN, &["work"])?;
    let r = rpc(&ctx, &a, HEARTBEAT, &initial(&[1]))?;
    let k = r["kids"][0].as_str().unwrap();
    let wrong = signed(1, k, CLOSE, json!({"seq":2,"agents":["lab"]}));
    assert_eq!(rpc(&ctx, &a, CLOSE, &wrong).unwrap_err().code, "FORBIDDEN");
    let close = signed(1, k, CLOSE, json!({"seq":2,"agents":["work"]}));
    ctx.now += 1;
    assert_eq!(rpc(&ctx, &a, CLOSE, &close)?, json!({"agents":[]}));
    let b = start(&ctx, "next", &["work"])?;
    ctx.now += 1;
    rpc(&ctx, &b, HEARTBEAT, &initial(&[2]))?;
    assert_eq!(rpc(&ctx, &a, CLOSE, &close)?, json!({"agents":[]}));
    assert_eq!(
        rpc(&ctx, &a, HEARTBEAT, &initial(&[1])).unwrap_err().code,
        "UNAUTHENTICATED"
    );
    assert_eq!(view(&ctx, "work")?["bindingVersion"], 2);
    assert_eq!(
        history(&ctx, &a, "work", k)?["items"][0]["validTo"],
        timestamp(ctx.now - 1)
    );
    invalidate(&ctx, "gen-a")?;
    assert!(rpc(&ctx, &a, CLOSE, &close).is_err());
    assert_eq!(view(&ctx, "work")?, json!({"route":null}));
    Ok(())
}

#[test]
fn purge_and_removal_keep_authorization_end_times() -> Result<()> {
    let db = Connection::open_in_memory()?;
    let mut ctx = setup(&db)?;
    let a = start(&ctx, "prior", &["work"])?;
    let r = rpc(&ctx, &a, HEARTBEAT, &initial(&[1]))?;
    let k = r["kids"][0].as_str().unwrap();
    let b = start(&ctx, "next", &["work"])?;
    ctx.now += 1;
    remove_agent(&ctx, "work")?;
    assert!(identity(&ctx, &b.sid, HEARTBEAT).is_err());
    assert_eq!(
        history(&ctx, &a, "work", k)?["items"][0]["status"],
        "retired"
    );
    let removed_at = timestamp(ctx.now);
    let next = start(&ctx, TOKEN, &["work"])?;
    let result = rpc(&ctx, &next, HEARTBEAT, &initial(&[2]))?;
    let next_kid = result["kids"][0].as_str().unwrap();
    ctx.now += 599_999;
    let p = signed(2, next_kid, HEARTBEAT, json!({"seq":2,"route":ROUTE}));
    assert_eq!(
        rpc(&ctx, &next, HEARTBEAT, &p)?["expiresAt"],
        timestamp(ctx.now + 1)
    );
    ctx.now += 1;
    assert!(identity(&ctx, &next.sid, "Query").is_err());
    purge(&ctx)?;
    assert_eq!(
        history(&ctx, &next, "work", next_kid)?["items"][0]["validTo"],
        timestamp(ctx.now)
    );
    assert_eq!(
        history(&ctx, &a, "work", k)?["items"][0]["validTo"],
        removed_at
    );
    Ok(())
}

#[test]
fn revocation_follows_the_key_even_after_move_and_lease_expiry() -> Result<()> {
    let db = Connection::open_in_memory()?;
    let mut ctx = setup(&db)?;
    let original = start(&ctx, TOKEN, &["work"])?;
    let first = rpc(&ctx, &original, HEARTBEAT, &initial(&[1, 2]))?;
    let key = first["kids"][0].as_str().unwrap();
    ctx.now += 30_000;
    let replacement = start(&ctx, "new", &["work"])?;
    let next = rpc(&ctx, &replacement, HEARTBEAT, &initial(&[3]))?;
    let moved_at = timestamp(ctx.now);
    assert_eq!(
        history(&ctx, &original, "work", key)?["items"][0]["status"],
        "retired"
    );
    // After takeover, revoking one retired key leaves its old peers untouched.
    assert_eq!(revoke(&ctx, "alice", key)?, revoke(&ctx, "alice", key)?);
    let old = history(&ctx, &replacement, "work", key)?;
    assert_eq!(old["items"][0]["status"], "revoked");
    assert_eq!(old["items"][0]["validTo"], moved_at);
    let peer = first["kids"][1].as_str().unwrap();
    assert_eq!(
        history(&ctx, &replacement, "work", peer)?["items"][0]["status"],
        "retired"
    );
    assert_eq!(view(&ctx, "work")?["keys"][0]["kid"], next["kids"][0]);
    ctx.now += LEASE_MS;
    assert_eq!(view(&ctx, "work")?, json!({"route":null}));
    let current = next["kids"][0].as_str().unwrap();
    revoke(&ctx, "alice", current)?;
    assert!(identity(&ctx, &replacement.sid, HEARTBEAT).is_err());
    assert_eq!(
        history(&ctx, &replacement, "work", current)?["items"][0]["status"],
        "revoked"
    );
    Ok(())
}

#[test]
fn closed_session_replays_stop_at_account_deletion_and_history_is_not_inherited() -> Result<()> {
    let db = Connection::open_in_memory()?;
    let mut ctx = setup(&db)?;
    let owner = start(&ctx, TOKEN, &["work"])?;
    let first = rpc(&ctx, &owner, HEARTBEAT, &initial(&[1]))?;
    let kid = first["kids"][0].as_str().unwrap();
    let exit = signed(1, kid, CLOSE, json!({"seq":2}));
    ctx.now += 10;
    for _ in 0..2 {
        assert_eq!(rpc(&ctx, &owner, CLOSE, &exit)?, json!({"agents":[]}));
    }
    assert!(identity(&ctx, &owner.sid, "Query").is_err());
    invalidate(&ctx, "gen-a")?;
    db.execute_batch(
        "
        DELETE FROM users WHERE username='alice';
        INSERT INTO users(username,generation,password,display,revision)
        VALUES('alice','gen-next','unused','Alice','u2');",
    )?;
    assert!(rpc(&ctx, &owner, CLOSE, &exit).is_err());
    let mut reader = Auth {
        management: true,
        generation: "gen-next".into(),
        sid: "new".into(),
        ..owner
    };
    assert_eq!(history(&ctx, &reader, "work", kid)?, json!({"items":[]}));
    reader.admin = true;
    assert_eq!(
        history(&ctx, &reader, "work", kid)?["items"][0]["status"],
        "retired"
    );
    Ok(())
}
