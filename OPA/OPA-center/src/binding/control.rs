use super::{
    detach, digest, invalid, keys, release_owner, single_agent, timestamp, unauthenticated, Auth,
    Ctx, Error, Result, LEASE_MS, MAX_SAFE,
};
use crate::fields;
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};

const HEARTBEAT: &str = "ReportHeartbeat";
const CLOSE: &str = "CloseSession";

struct Session {
    state: String,
    seq: i64,
    end: i64,
    lease_end: i64,
    method: Option<String>,
    digest: Option<String>,
}

fn session(ctx: &Ctx, sid: &str) -> Result<Session> {
    Ok(ctx.db.query_row(
        "SELECT state,seq,session_end,lease_end,last_method,last_digest
         FROM binding_sessions WHERE sid=?1",
        [sid],
        |r| {
            Ok(Session {
                state: r.get(0)?,
                seq: r.get(1)?,
                end: r.get(2)?,
                lease_end: r.get(3)?,
                method: r.get(4)?,
                digest: r.get(5)?,
            })
        },
    )?)
}

fn members(ctx: &Ctx, sid: &str, assigned_only: bool) -> Result<Vec<String>> {
    Ok(ctx.db.prepare_cached(
        "SELECT agent FROM binding_members WHERE sid=?1 AND (NOT ?2 OR assigned=1) ORDER BY position"
    )?.query_map(params![sid,assigned_only], |r| r.get(0))?
    .collect::<rusqlite::Result<_>>()?)
}

fn result(ctx: &Ctx, sid: &str, method: &str) -> Result<Value> {
    let agents = members(ctx, sid, true)?;
    if method == CLOSE {
        return Ok(json!({"agents":agents}));
    }
    let (version, end): (i64, i64) = ctx.db.query_row(
        "SELECT version,lease_end FROM binding_sessions WHERE sid=?1",
        [sid],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    let kids = ctx
        .db
        .prepare_cached("SELECT kid FROM binding_keys WHERE sid=?1 ORDER BY position")?
        .query_map([sid], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(json!({"agents":agents,"bindingVersion":version,"expiresAt":timestamp(end),"kids":kids}))
}

fn cancel(ctx: &Ctx, sid: &str, state: &str) -> Result<Value> {
    match state {
        "pending" => {
            ctx.db.execute(
                "UPDATE binding_sessions SET state='cancelled' WHERE sid=?1",
                [sid],
            )?;
        }
        "cancelled" => {}
        "active" => return Err(Error::new("INVALID_STATE")),
        "replaced" => return Err(Error::new("BINDING_REPLACED")),
        _ => return Err(unauthenticated()),
    }
    Ok(json!({"agents":[]}))
}

fn close(ctx: &Ctx, sid: &str, params: &Value) -> Result<()> {
    if let Some(value) = params.get("agents") {
        let agent = single_agent(value)?;
        if !ctx
            .db
            .prepare_cached("SELECT 1 FROM binding_members WHERE sid=?1 AND agent=?2 AND assigned=1")?
            .exists([sid, agent])?
        {
            return Err(Error::new("FORBIDDEN"));
        }
        detach(ctx, sid, agent, "closed")?;
    } else {
        for agent in members(ctx, sid, true)? {
            detach(ctx, sid, &agent, "closed")?;
        }
    }
    Ok(())
}

fn heartbeat(ctx: &Ctx, auth: &Auth, s: &Session, params: &Value) -> Result<()> {
    let route = match params.get("route") {
        Some(Value::String(text))
            if text.len() == 34
                && text.starts_with("r-")
                && text[2..]
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) =>
        {
            Some(text.as_str())
        }
        Some(_) => return Err(invalid()),
        None => None,
    };
    let keys = params.get("publicKeys");
    if s.state == "pending" {
        if route.is_none() || keys.is_none() {
            return Err(invalid());
        }
        let agents = members(ctx, &auth.sid, false)?;
        for name in &agents {
            let owned = ctx
                .db
                .query_row(
                    "SELECT 1 FROM agents WHERE name=?1 AND username=?2",
                    [name, &auth.username],
                    |_| Ok(()),
                )
                .optional()?;
            if owned.is_none() {
                return Err(Error::new("FORBIDDEN"));
            }
        }
        // No member switches at login. If any part of this first publish fails,
        // the RPC transaction also rolls back all previous ownership changes.
        for name in agents {
            release_owner(ctx, &name)?;
        }
        ctx.db.execute(
            "UPDATE binding_members SET assigned=1 WHERE sid=?1",
            [&auth.sid],
        )?;
    } else if s.lease_end <= ctx.now && route.is_none() {
        return Err(Error::new("LEASE_EXPIRED"));
    }
    if let Some(keys) = keys {
        keys::rotate(ctx, auth, keys, s.end)?;
    }
    let lease_end = (ctx.now + LEASE_MS).min(s.end);
    if keys.is_some() || route.is_some() {
        let version: i64 = ctx.db.query_row(
            "INSERT INTO binding_versions(generation,version) VALUES(?1,1)
             ON CONFLICT(generation) DO UPDATE SET version=version+1 RETURNING version",
            [&auth.generation],
            |r| r.get(0),
        )?;
        if version > MAX_SAFE {
            return Err(Error::new("INVALID_STATE"));
        }
        ctx.db.execute(
            "UPDATE binding_sessions SET state='active',version=?2,route=coalesce(?3,route),
             lease_end=?4 WHERE sid=?1",
            params![auth.sid, version, route, lease_end],
        )?;
    } else {
        ctx.db.execute(
            "UPDATE binding_sessions SET lease_end=?2 WHERE sid=?1",
            params![auth.sid, lease_end],
        )?;
    }
    Ok(())
}

pub fn control(ctx: &Ctx, auth: &Auth, method: &str, params: &Value) -> Result<Value> {
    if auth.management {
        return Err(Error::new("FORBIDDEN"));
    }
    let sid = &auth.sid;
    let session = session(ctx, sid)?;
    if method == CLOSE && params.as_object().is_some_and(|v| v.is_empty()) {
        return cancel(ctx, sid, &session.state);
    }
    let seq = params["seq"]
        .as_i64()
        .filter(|s| (1..=MAX_SAFE).contains(s))
        .ok_or_else(invalid)?;
    match (method, seq) {
        (HEARTBEAT, 1) => fields(params, &["seq", "route", "publicKeys"])?,
        (HEARTBEAT, _) => fields(params, &["seq", "sig", "route", "publicKeys"])?,
        (CLOSE, 2..) => fields(params, &["seq", "sig", "agents"])?,
        _ => return Err(invalid()),
    }
    // Retry before verification against today's ring: an acknowledged rotation
    // can already have retired its authorizing key. The digest includes sig.
    let mut request = json!([method, params]);
    request.sort_all_objects();
    let hash = digest(&serde_json::to_string(&request)?);
    let retry = seq == session.seq
        && session.method.as_deref() == Some(method)
        && session.digest.as_ref() == Some(&hash);
    match session.state.as_str() {
        "closed" | "replaced" if retry && method == CLOSE => return result(ctx, sid, method),
        "replaced" => return Err(Error::new("BINDING_REPLACED")),
        "closed" | "cancelled" => return Err(unauthenticated()),
        _ if retry => return result(ctx, sid, method),
        _ if seq == session.seq => return Err(Error::new("IDEMPOTENCY_CONFLICT")),
        _ if seq != session.seq + 1 => return Err(Error::new("INVALID_SEQUENCE")),
        _ => {}
    }
    if seq > 1 {
        keys::verify(ctx, sid, method, params)?;
    }
    if method == CLOSE {
        close(ctx, sid, params)?;
    } else {
        heartbeat(ctx, auth, &session, params)?;
    }
    ctx.db.execute(
        "UPDATE binding_sessions SET seq=?2,last_method=?3,last_digest=?4,last_kid=?5 WHERE sid=?1",
        params![sid, seq, method, hash, params["sig"]["kid"].as_str()],
    )?;
    result(ctx, sid, method)
}
