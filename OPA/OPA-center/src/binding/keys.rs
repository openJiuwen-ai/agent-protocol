use super::{unauthenticated, Auth, Ctx, Error, Result};
use crate::{fields, invalid, new_id, string, timestamp};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD as B64, Engine};
use curve25519_dalek::edwards::CompressedEdwardsY;
use ed25519_dalek::{Signature, VerifyingKey};
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};
use std::collections::HashSet;
use std::fmt::Write;

// RFC 8410 Ed25519 SubjectPublicKeyInfo, absent parameters and 32-byte point.
fn verifier(text: &str) -> Result<VerifyingKey> {
    let encoded = text
        .strip_prefix("MCowBQYDK2VwAyEA")
        .filter(|s| s.len() == 43)
        .ok_or_else(invalid)?;
    let bytes: [u8; 32] = B64
        .decode(encoded)
        .map_err(|_| invalid())?
        .try_into()
        .map_err(|_| invalid())?;
    let point = CompressedEdwardsY(bytes).decompress().ok_or_else(invalid)?;
    if point.compress().to_bytes() != bytes || !point.is_torsion_free() {
        return Err(invalid());
    }
    let key = VerifyingKey::from_bytes(&bytes).map_err(|_| invalid())?;
    if key.is_weak() {
        return Err(invalid());
    }
    Ok(key)
}

/// OPA3-CONTROL includes no floats or user-defined field names. Sorted JSON
/// object keys, UTF-8 strings and the checked safe integer are JCS in this domain.
pub(super) fn verify(ctx: &Ctx, sid: &str, method: &str, params: &Value) -> Result<()> {
    let sig = &params["sig"];
    fields(sig, &["kid", "alg", "value"])?;
    let kid = string(sig, "kid")?;
    let value = string(sig, "value")?;
    if string(sig, "alg")? != "EdDSA" || kid.trim().is_empty() || value.len() != 86 {
        return Err(invalid());
    }
    let raw = B64.decode(value).map_err(|_| invalid())?;
    let signature = Signature::from_slice(&raw).map_err(|_| invalid())?;
    let public: String = ctx
        .db
        .query_row(
            "SELECT public_key FROM binding_keys WHERE sid=?1 AND kid=?2 AND revoked=0",
            [sid, kid],
            |r| r.get(0),
        )
        .optional()?
        .ok_or_else(unauthenticated)?;
    let mut token_hash = String::from("sha256:");
    for byte in B64.decode(sid).map_err(|_| unauthenticated())? {
        write!(token_hash, "{byte:02x}").expect("writing a String");
    }
    let mut unsigned = params.clone();
    unsigned.as_object_mut().ok_or_else(invalid)?.remove("sig");
    let mut input = json!({"aud":ctx.url,"tokenHash":token_hash,"method":method,
        "params":unsigned,"sig":{"alg":"EdDSA","kid":kid}});
    input.sort_all_objects();
    let mut bytes = b"OPA3-CONTROL\n".to_vec();
    serde_json::to_writer(&mut bytes, &input)?;
    verifier(&public)?
        .verify_strict(&bytes, &signature)
        .map_err(|_| unauthenticated())
}

pub(super) fn rotate(ctx: &Ctx, auth: &Auth, keys: &Value, end: i64) -> Result<()> {
    let list = keys
        .as_array()
        .filter(|l| !l.is_empty())
        .ok_or_else(invalid)?;
    let mut seen = HashSet::new();
    let mut target = Vec::new();
    for value in list {
        let public = value.as_str().ok_or_else(invalid)?;
        if !seen.insert(public) {
            return Err(invalid());
        }
        let existing: Option<(String, Option<String>)> = ctx
            .db
            .query_row(
                "SELECT kid,sid FROM binding_keys WHERE public_key=?1",
                [public],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;
        let kid = match existing {
            Some((kid, Some(sid))) if sid == auth.sid => Some(kid),
            Some(_) => return Err(invalid()),
            None => {
                verifier(public)?;
                None
            }
        };
        target.push((public, kid));
    }
    let old = ctx
        .db
        .prepare("SELECT kid,public_key FROM binding_keys WHERE sid=?1")?
        .query_map([&auth.sid], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for (kid, public) in old {
        if !seen.contains(public.as_str()) {
            ctx.db
                .execute("UPDATE binding_keys SET sid=NULL WHERE kid=?1", [&kid])?;
            ctx.db.execute(
                "UPDATE binding_grants SET valid_to=?2 WHERE kid=?1 AND valid_to>?2",
                params![kid, ctx.now],
            )?;
        }
    }
    for (position, (public, kid)) in target.into_iter().enumerate() {
        if let Some(kid) = kid {
            ctx.db.execute(
                "UPDATE binding_keys SET position=?2 WHERE kid=?1",
                params![kid, position],
            )?;
        } else {
            let kid = new_id();
            ctx.db.execute(
                "INSERT INTO binding_keys(kid,username,generation,public_key,sid,position)
                 VALUES(?1,?2,?3,?4,?5,?6)",
                params![
                    kid,
                    auth.username,
                    auth.generation,
                    public,
                    auth.sid,
                    position
                ],
            )?;
            ctx.db.execute(
                "INSERT INTO binding_grants(kid,agent,valid_from,valid_to)
                 SELECT ?1,agent,?2,?3 FROM binding_members WHERE sid=?4 AND assigned=1",
                params![kid, ctx.now, end, auth.sid],
            )?;
        }
    }
    Ok(())
}

pub fn history(ctx: &Ctx, auth: &Auth, agent: &str, kid: &str) -> Result<Value> {
    // A historic owner is identified by account incarnation, not by username.
    // Other readers must be using a business session and still see the agent.
    let item = ctx.db.query_row(
        "SELECT k.username,k.public_key,k.revoked,g.valid_from,g.valid_to
         FROM binding_keys k JOIN binding_grants g USING(kid)
         WHERE g.agent=?1 AND g.kid=?2 AND (
            ?3 OR k.generation=?4 OR (NOT ?5 AND EXISTS (
                SELECT 1 FROM binding_online b
                JOIN agents a ON a.name=b.agent JOIN users u ON u.username=a.username
                WHERE b.agent=g.agent AND b.lease_end>?6 AND u.enabled=1 AND u.generation=k.generation
                  AND EXISTS (SELECT 1 FROM profiles p WHERE p.agent=b.agent AND p.enabled=1 AND p.visible=1)
            )))",
        params![agent,kid,auth.admin,auth.generation,auth.management,ctx.now],
        |row| {
            let revoked: bool = row.get(2)?;
            let end: i64 = row.get(4)?;
            let status = if revoked { "revoked" } else if end <= ctx.now { "retired" } else { "active" };
            let mut result = json!({"agent":agent,"kid":kid,"username":row.get::<_,String>(0)?,
                "publicKey":row.get::<_,String>(1)?,"status":status,
                "validFrom":timestamp(row.get(3)?)});
            if status != "active" {
                result["validTo"] = json!(timestamp(end));
            }
            Ok(result)
        },
    ).optional()?;
    Ok(json!({"items":item.into_iter().collect::<Vec<_>>()}))
}

pub fn revoke(ctx: &Ctx, username: &str, kid: &str) -> Result<Value> {
    // A grant can have ended on one agent while the same key still controls
    // another. Decide by session ownership, not the state of any one grant.
    let sid: Option<String> = ctx
        .db
        .query_row(
            "SELECT s.sid FROM binding_keys k LEFT JOIN binding_sessions s
         ON s.sid=k.sid AND s.state='active' AND s.session_end>?3
         WHERE k.username=?1 AND k.kid=?2",
            params![username, kid, ctx.now],
            |r| r.get(0),
        )
        .optional()?
        .ok_or_else(|| Error::new("NOT_FOUND"))?;
    if let Some(sid) = sid {
        ctx.db.execute(
            "UPDATE binding_grants SET valid_to=?2 WHERE valid_to>?2
             AND kid IN (SELECT kid FROM binding_keys WHERE sid=?1)",
            params![sid, ctx.now],
        )?;
        ctx.db
            .execute("UPDATE binding_keys SET revoked=1 WHERE sid=?1", [&sid])?;
        ctx.db
            .execute("DELETE FROM binding_sessions WHERE sid=?1", [&sid])?;
    } else {
        ctx.db
            .execute("UPDATE binding_keys SET revoked=1 WHERE kid=?1", [kid])?;
        ctx.db.execute(
            "UPDATE binding_sessions SET last_digest=NULL WHERE last_kid=?1",
            [kid],
        )?;
    }
    Ok(json!({"username":username,"kid":kid,"status":"revoked"}))
}
