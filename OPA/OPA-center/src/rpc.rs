//! Authentication is checked against the live account in the same transaction
//! as each operation. Only the expensive password verification runs beforehand.
use crate::*;
use argon2::{Argon2, PasswordHash, PasswordVerifier};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior};
use serde_json::json;

pub(crate) enum Credential {
    None,
    Management(String),
    Bearer(String),
}
pub(crate) struct Reply {
    pub value: Value,
    pub cookie: Option<String>,
}
const MANAGEMENT_MS: i64 = 12 * 60 * 60 * 1000;
const SESSION_MS: i64 = 8 * 60 * 60 * 1000;
const DUMMY_HASH:&str="$argon2id$v=19$m=19456,t=2,p=1$YWJjZGVmZ2hpamtsbW5vcA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";
fn unauth() -> Error {
    Error::new("UNAUTHENTICATED")
}
fn forbidden() -> Error {
    Error::new("FORBIDDEN")
}
fn verify(db: &Connection, p: &Value) -> Result<(String, String, String)> {
    fields(p, &["username", "password", "purpose", "agents"])?;
    let name = username(string(p, "username")?)?;
    let password = string(p, "password")?;
    if password.is_empty() {
        return Err(invalid());
    }
    match p.get("purpose") {
        None => (),
        Some(Value::String(s))
            if s == "binding" || s == "management" && p.get("agents").is_none() =>
        {
            ()
        }
        _ => return Err(invalid()),
    }
    let row = db
        .query_row(
            "SELECT generation,password FROM users WHERE username=? AND enabled",
            [&name],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
        )
        .optional()?;
    let hash =
        PasswordHash::new(row.as_ref().map_or(DUMMY_HASH, |r| &r.1)).map_err(|_| unauth())?;
    Argon2::default()
        .verify_password(password.as_bytes(), &hash)
        .map_err(|_| unauth())?;
    let (generation, hash) = row.ok_or_else(unauth)?;
    Ok((name, generation, hash))
}
fn login(
    ctx: &Ctx,
    p: &Value,
    cred: &Credential,
    verified: (String, String, String),
) -> Result<Reply> {
    let (name, generation, hash) = verified;
    if !ctx.db.query_row("SELECT EXISTS(SELECT 1 FROM users WHERE username=? AND generation=? AND password=? AND enabled)",[&name,&generation,&hash],|r|r.get::<_,bool>(0))?{return Err(unauth())}
    let token = B64.encode(rand::random::<[u8; 32]>());
    if p["purpose"] == "management" {
        if let Credential::Management(previous) = cred {
            ctx.db
                .execute("DELETE FROM management WHERE sid=?", [previous])?;
        }
        let expires = ctx.now + MANAGEMENT_MS;
        ctx.db.execute(
            "INSERT INTO management(sid,generation,expires) VALUES(?,?,?)",
            rusqlite::params![digest(&token), generation, expires],
        )?;
        Ok(Reply {
            value: json!({"purpose":"management"}),
            cookie: Some(token),
        })
    } else {
        Ok(Reply {
            value: binding::login(ctx, &name, &generation, p, &token, ctx.now + SESSION_MS)?,
            cookie: None,
        })
    }
}
fn authenticate(ctx: &Ctx, cred: &Credential, method: &str) -> Result<Auth> {
    let (sid, management, generation) = match cred {
        Credential::None => return Err(unauth()),
        Credential::Management(sid) => {
            let generation = ctx
                .db
                .query_row(
                    "SELECT generation FROM management WHERE sid=? AND expires>?",
                    rusqlite::params![sid, ctx.now],
                    |r| r.get::<_, String>(0),
                )
                .optional()?
                .ok_or_else(unauth)?;
            (sid, true, generation)
        }
        Credential::Bearer(sid) => (sid, false, binding::identity(ctx, sid, method)?),
    };
    let (username, role, permissions) = ctx
        .db
        .query_row(
            "SELECT username,role,permissions FROM users WHERE generation=? AND enabled",
            [&generation],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                ))
            },
        )
        .optional()?
        .ok_or_else(unauth)?;
    Ok(Auth {
        username,
        generation,
        admin: management && role == "admin",
        management,
        permissions: serde_json::from_str(&permissions)?,
        sid: sid.clone(),
    })
}
fn write(ctx: &Ctx, auth: &Auth, method: &str, id: &Value, p: &Value) -> Result<Reply> {
    let value =
        match method {
            "CloseSession" if auth.management => {
                fields(p, &[])?;
                ctx.db
                    .execute("DELETE FROM management WHERE sid=?", [&auth.sid])?;
                return Ok(Reply {
                    value: json!({"closed":true}),
                    cookie: Some(String::new()),
                });
            }
            "ReportHeartbeat" | "CloseSession" if !auth.management => {
                binding::control(ctx, auth, method, p)?
            }
            "Update" if auth.management && p["resource"] == "publicKey" => {
                fields(p, &["resource", "filter", "patch"])?;
                let filter = required(p, "filter")?;
                fields(filter, &["username", "kid"])?;
                let kid = string(filter, "kid")?;
                if kid.trim().is_empty() || p["patch"] != json!({"status":"revoked"}) {
                    return Err(invalid());
                }
                let owner = username(string(filter, "username")?)?;
                policy::require(ctx, auth, &owner, "publicKey.revoke")?;
                if !auth.admin
                && ctx.db.prepare_cached(
                    "SELECT 1 FROM binding_keys WHERE kid=? AND username=? AND generation<>?"
                )?.exists(rusqlite::params![kid, owner, auth.generation])?
            {
                return Err(forbidden());
            }
                binding::revoke(ctx, &owner, kid)?
            }
            "Create" | "Update" | "Delete" if auth.management => {
                catalog::write(ctx, auth, method, id, p)?
            }
            _ => return Err(forbidden()),
        };
    // A password change, freeze or deletion invalidates every management
    // session of the affected account, including the caller's own cookie.
    let clear = auth.management
        && p["resource"] == "user"
        && matches!(method, "Delete" | "Update")
        && !ctx
            .db
            .prepare_cached("SELECT 1 FROM management WHERE sid=?")?
            .exists([&auth.sid])?;
    Ok(Reply {
        value,
        cookie: clear.then(String::new),
    })
}
impl Center {
    pub(crate) fn page_username(&self, cred: &Credential) -> Result<Option<String>> {
        match cred {
            Credential::None => Ok(None),
            Credential::Bearer(_) => Err(unauth()),
            Credential::Management(_) => self.run(|db| {
                let tx = db.transaction()?;
                Ok(Some(authenticate(&self.ctx(&tx), cred, "Query")?.username))
            }),
        }
    }
    fn read_query(&self, db: &mut Connection, cred: &Credential, p: &Value) -> Result<Reply> {
        // Re-evaluate if another connection changed the snapshot while ranking.
        // On contention a reserved write lock caps the number of retries.
        let version =
            |c: &Connection| c.query_row("PRAGMA data_version", [], |r| r.get::<_, i64>(0));
        for behavior in [
            TransactionBehavior::Deferred,
            // One more read snapshot handles isolated writes (e.g. a concurrent
            // heartbeat) without excluding any other writers during ranking.
            TransactionBehavior::Deferred,
            TransactionBehavior::Immediate,
        ] {
            let before = version(db)?;
            let tx = db.transaction_with_behavior(behavior)?;
            let ctx = self.ctx(&tx);
            let auth = authenticate(&ctx, cred, "Query")?;
            let value = query::query(&ctx, &auth, p)?;
            authenticate(&self.ctx(&tx), cred, "Query")?;
            tx.commit()?;
            if matches!(behavior, TransactionBehavior::Immediate) || before == version(db)? {
                return Ok(Reply {
                    value,
                    cookie: None,
                });
            }
        }
        unreachable!()
    }
    pub(crate) fn execute(&self, body: &Value, cred: Credential) -> Result<Reply> {
        let method = string(body, "method")?;
        let p = required(body, "params")?;
        self.run(|db| {
            if method == "Query" {
                return self.read_query(db, &cred, p);
            }
            let checked = if method == "CreateSession" {
                if matches!(cred, Credential::Bearer(_)) {
                    return Err(unauth());
                }
                Some(verify(db, p)?)
            } else {
                None
            };
            let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
            let ctx = self.ctx(&tx);
            let response = match checked {
                Some(account) => login(&ctx, p, &cred, account),
                None if method == "Create"
                    && p["resource"] == "user"
                    && matches!(cred, Credential::None) =>
                {
                    catalog::register(&ctx, p).map(|value| Reply {
                        value,
                        cookie: None,
                    })
                }
                None => write(
                    &ctx,
                    &authenticate(&ctx, &cred, method)?,
                    method,
                    &body["id"],
                    p,
                ),
            };
            if response.as_ref().err().is_none_or(|e| e.commit) {
                tx.commit()?;
            }
            response
        })
    }
}
