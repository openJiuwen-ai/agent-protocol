//! A business session owns one agent, one route and one ordered key ring.
//! All mutations run inside the RPC transaction. A pending group is a reservation,
//! never a live route. Historical grants survive deletion of their owner.

mod control;
mod keys;
#[cfg(test)]
mod tests;

use crate::{agent_name, digest, invalid, timestamp, Auth, Ctx, Error, Result};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use std::collections::HashSet;

pub use control::control;
pub use keys::{history, revoke};

const PENDING_MS: i64 = 120_000;
const LEASE_MS: i64 = 90_000;
const MAX_SAFE: i64 = 9_007_199_254_740_991;

pub fn init(db: &Connection) -> Result<()> {
    db.execute_batch(include_str!("binding/schema.sql"))?;
    Ok(())
}

fn unauthenticated() -> Error {
    Error::new("UNAUTHENTICATED")
}

// Keep the wire array and distinguish malformed lists from valid but forbidden ones.
fn single_agent(value: &Value) -> Result<&str> {
    let list = value.as_array().ok_or_else(invalid)?;
    fn parse(value: &Value) -> Result<&str> {
        agent_name(value.as_str().ok_or_else(invalid)?)
    }
    match list.as_slice() {
        [] => Err(invalid()),
        [name] => parse(name),
        _ => {
            let mut seen = HashSet::new();
            for name in list {
                if !seen.insert(parse(name)?) {
                    return Err(invalid());
                }
            }
            Err(Error::new("FORBIDDEN"))
        }
    }
}

pub fn login(
    ctx: &Ctx,
    username: &str,
    generation: &str,
    params: &Value,
    token: &str,
    expires: i64,
) -> Result<Value> {
    let default;
    let agent = match params.get("agents") {
        Some(names) => single_agent(names)?,
        None => {
            default = ctx
                .db
                .query_row(
                    "SELECT default_agent FROM users WHERE generation=?1",
                    [generation],
                    |row| row.get::<_, Option<String>>(0),
                )?
                .ok_or_else(|| Error::new("NO_DEFAULT"))?;
            default.as_str()
        }
    };
    if !ctx
        .db
        .prepare_cached("SELECT 1 FROM agents WHERE name=?1 AND username=?2")?
        .exists([agent, username])?
    {
        return Err(Error::new("FORBIDDEN"));
    }
    let sid = digest(token);
    ctx.db.execute(
        "DELETE FROM binding_sessions WHERE state='pending'
         AND sid IN (SELECT sid FROM binding_members WHERE agent=?1)",
        [agent],
    )?;
    ctx.db.execute(
        "INSERT INTO binding_sessions(sid,generation,state,pending_end,session_end)
         VALUES(?1,?2,'pending',?3,?4)",
        params![sid, generation, ctx.now + PENDING_MS, expires],
    )?;
    ctx.db.execute(
        "INSERT INTO binding_members(sid,agent,position) VALUES(?1,?2,0)",
        params![sid, agent],
    )?;
    Ok(
        json!({"purpose":"binding","agents":[agent],"accessToken":token,
               "sessionExpiresAt":timestamp(expires)}),
    )
}

/// A replaced or closed group can at most retry the last committed signed exit.
/// The session digest and method alone never authorize such a retry.
pub fn identity(ctx: &Ctx, sid: &str, method: &str) -> Result<String> {
    let (generation, state): (String, String) = ctx
        .db
        .query_row(
            "SELECT generation,state FROM binding_sessions WHERE sid=?1 AND session_end>?2
         AND (state NOT IN ('pending','cancelled') OR pending_end>?2)",
            params![sid, ctx.now],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?
        .ok_or_else(unauthenticated)?;
    match (state.as_str(), method) {
        ("active", "ReportHeartbeat" | "CloseSession" | "Query")
        | ("pending", "ReportHeartbeat" | "CloseSession")
        | ("cancelled" | "closed" | "replaced", "CloseSession") => Ok(generation),
        ("pending", "Create" | "Delete" | "Update") => Err(Error::new("FORBIDDEN")),
        ("pending", _) => Err(Error::new("INVALID_STATE")),
        ("active", _) => Err(Error::new("FORBIDDEN")),
        ("replaced", _) => Err(Error::new("BINDING_REPLACED")),
        _ => Err(unauthenticated()),
    }
}

/// Dynamic projection for Query. Lease expiry only hides the route; it does not
/// destroy the keys needed to authenticate a later reconnect.
pub fn view(ctx: &Ctx, agent: &str) -> Result<Value> {
    let live: Option<(String,String,i64,i64)> = ctx.db.prepare_cached(
        "SELECT sid,route,version,lease_end FROM binding_online WHERE agent=?1 AND lease_end>?2",
    )?.query_row(params![agent,ctx.now], |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?))).optional()?;
    let Some((sid, route, version, end)) = live else {
        return Ok(json!({"route":null}));
    };
    let keys = ctx
        .db
        .prepare_cached("SELECT kid,public_key FROM binding_keys WHERE sid=?1 ORDER BY position")?
        .query_map([sid], |r| {
            Ok(json!({"kid":r.get::<_,String>(0)?,
                                    "publicKey":r.get::<_,String>(1)?}))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(json!({"route":route,"bindingVersion":version,"expiresAt":timestamp(end),"keys":keys}))
}

/// Move one member only if the original session still owns it. Keep its
/// original membership row to distinguish stale exits from out-of-group names.
fn detach(ctx: &Ctx, sid: &str, agent: &str, reason: &str) -> Result<()> {
    if ctx.db.execute(
        "UPDATE binding_members SET assigned=0 WHERE sid=?1 AND agent=?2 AND assigned=1",
        params![sid, agent],
    )? == 0
    {
        return Ok(());
    }
    ctx.db.execute(
        "UPDATE binding_grants SET valid_to=?3 WHERE agent=?2 AND valid_to>?3
         AND kid IN (SELECT kid FROM binding_keys WHERE sid=?1)",
        params![sid, agent, ctx.now],
    )?;
    if ctx.db.execute(
        "UPDATE binding_sessions SET state=?2,route=NULL WHERE sid=?1 AND NOT EXISTS
         (SELECT 1 FROM binding_members WHERE sid=?1 AND assigned=1)",
        params![sid, reason],
    )? > 0
    {
        ctx.db
            .execute("UPDATE binding_keys SET sid=NULL WHERE sid=?1", [sid])?;
    }
    Ok(())
}

fn release_owner(ctx: &Ctx, agent: &str) -> Result<()> {
    let sid: Option<String> = ctx
        .db
        .query_row(
            "SELECT sid FROM binding_members WHERE agent=?1 AND assigned=1",
            [agent],
            |r| r.get(0),
        )
        .optional()?;
    if let Some(sid) = sid {
        detach(ctx, &sid, agent, "replaced")?;
    }
    Ok(())
}

pub fn remove_agent(ctx: &Ctx, agent: &str) -> Result<()> {
    ctx.db.execute(
        "DELETE FROM binding_sessions WHERE state='pending'
         AND sid IN (SELECT sid FROM binding_members WHERE agent=?1)",
        [agent],
    )?;
    release_owner(ctx, agent)
}

pub fn invalidate(ctx: &Ctx, generation: &str) -> Result<()> {
    ctx.db.execute(
        "UPDATE binding_grants SET valid_to=?2 WHERE valid_to>?2
         AND kid IN (SELECT kid FROM binding_keys WHERE generation=?1 AND sid IS NOT NULL)",
        params![generation, ctx.now],
    )?;
    ctx.db.execute(
        "DELETE FROM binding_sessions WHERE generation=?1",
        [generation],
    )?;
    ctx.db
        .execute("DELETE FROM management WHERE generation=?1", [generation])?;
    Ok(())
}

/// Expiry is enforced on every read. Cleanup just frees credentials and rows.
pub fn purge(ctx: &Ctx) -> Result<()> {
    ctx.db.execute(
        "DELETE FROM binding_sessions WHERE session_end<=?1",
        [ctx.now],
    )?;
    ctx.db.execute(
        "DELETE FROM binding_sessions WHERE state IN ('pending','cancelled') AND pending_end<=?1",
        [ctx.now],
    )?;
    Ok(())
}
