//! Session-bound idempotency for Create. The receipt lives exactly as long
//! as the management session. No request body or plaintext password is stored.
use super::{
    conflict, editable, forbidden, hash_password, lookup, profile, require, touch_ancestors,
    validate_permissions,
};
use crate::{
    agent_name, fields, invalid, mac, new_id, required, string, username, Auth, Ctx, Error, Result,
};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use subtle::ConstantTimeEq;

pub fn init(db: &Connection) -> Result<()> {
    db.execute_batch(
        "
        CREATE TABLE IF NOT EXISTS create_receipts(
            sid TEXT NOT NULL REFERENCES management(sid) ON DELETE CASCADE,
            rpc_id TEXT NOT NULL,
            digest TEXT NOT NULL,
            generation TEXT,
            result TEXT,
            refusal TEXT,
            PRIMARY KEY(sid,rpc_id)
        );
        CREATE TABLE IF NOT EXISTS reserved_names(
            resource TEXT NOT NULL,
            name TEXT NOT NULL,
            PRIMARY KEY(resource,name)
        );
        INSERT OR IGNORE INTO reserved_names SELECT 'agent',name FROM agents;
        INSERT OR IGNORE INTO reserved_names SELECT 'profile',name FROM profiles;
        CREATE TRIGGER IF NOT EXISTS reserve_agent AFTER INSERT ON agents BEGIN
            INSERT INTO reserved_names VALUES('agent',NEW.name);
        END;
        CREATE TRIGGER IF NOT EXISTS reserve_profile AFTER INSERT ON profiles BEGIN
            INSERT INTO reserved_names VALUES('profile',NEW.name);
        END;
    ",
    )?;
    Ok(())
}

pub(super) fn check_name(db: &Connection, resource: &str, name: &str) -> Result<()> {
    let reserved: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM reserved_names WHERE resource=? AND name=?)",
        [resource, name],
        |r| r.get(0),
    )?;
    if reserved {
        Err(Error::new("ALREADY_EXISTS"))
    } else {
        Ok(())
    }
}

const REFUSALS: &[&str] = &[
    "INVALID_PARAMS",
    "FORBIDDEN",
    "NOT_FOUND",
    "ALREADY_EXISTS",
    "REVISION_CONFLICT",
];

struct Receipt {
    digest: String,
    generation: Option<String>,
    result: Option<String>,
    refusal: Option<String>,
}

impl Receipt {
    fn replay(self, ctx: &Ctx, auth: &Auth, digest: &str, params: &Value) -> Result<Value> {
        if !bool::from(self.digest.as_bytes().ct_eq(digest.as_bytes())) {
            return Err(Error::new("IDEMPOTENCY_CONFLICT"));
        }
        if let Some(code) = self.refusal {
            let refusal = REFUSALS
                .iter()
                .copied()
                .find(|c| *c == code)
                .unwrap_or("INTERNAL_ERROR");
            return Err(Error::new(refusal));
        }
        let resource = string(params, "resource")?;
        let result: Value = serde_json::from_str(self.result.as_deref().ok_or_else(conflict)?)?;
        let name = string(
            &result,
            if resource == "user" {
                "username"
            } else {
                "name"
            },
        )?;
        let target = lookup(ctx.db, resource, name)?.ok_or_else(conflict)?;
        if Some(target.generation.as_str()) != self.generation.as_deref() {
            return Err(conflict());
        }
        target.check_owner(auth)?;
        require_create(ctx, auth, &target.owner, resource, &params["data"])?;
        // Return the original revision, even if another edit has superseded it.
        Ok(result)
    }
}

pub(super) fn execute(ctx: &Ctx, auth: &Auth, id: &Value, params: &Value) -> Result<Value> {
    let db = ctx.db;
    let rpc_id = id.to_string(); // JSON keeps the integer 1 distinct from the string "1".
                                 // serde_json maps use sorted keys. Bind the MAC to the session and request id.
    let digest = mac(
        ctx.key,
        &serde_json::to_vec(&("opa-create-v1", &auth.sid, id, params))?,
    );
    let saved = db
        .query_row(
            "SELECT digest,generation,result,refusal FROM create_receipts WHERE sid=? AND rpc_id=?",
            params![auth.sid, rpc_id],
            |r| {
                Ok(Receipt {
                    digest: r.get(0)?,
                    generation: r.get(1)?,
                    result: r.get(2)?,
                    refusal: r.get(3)?,
                })
            },
        )
        .optional()?;
    if let Some(receipt) = saved {
        return receipt.replay(ctx, auth, &digest, params);
    }

    // A refused nested create must leave no rows or reserved names. Keep only
    // the refusal in the outer transaction, so retry cannot later create data.
    db.execute_batch("SAVEPOINT provision")?;
    match provision(ctx, auth, params) {
        Ok((generation, result)) => {
            db.execute(
                "INSERT INTO create_receipts (sid,rpc_id,digest,generation,result)
                VALUES (?,?,?,?,?)",
                params![auth.sid, rpc_id, digest, generation, result.to_string()],
            )?;
            db.execute_batch("RELEASE provision")?;
            Ok(result)
        }
        Err(mut err) => {
            db.execute_batch("ROLLBACK TO provision; RELEASE provision;")?;
            if REFUSALS.contains(&err.code) {
                db.execute(
                    "INSERT INTO create_receipts (sid,rpc_id,digest,refusal)
                    VALUES (?,?,?,?)",
                    params![auth.sid, rpc_id, digest, err.code],
                )?;
                err.commit = true;
            }
            Err(err)
        }
    }
}

// Recheck every requested action on a successful retry. In particular an
// embedded card implicitly enables and publishes it unless marked private.
fn require_create(ctx: &Ctx, auth: &Auth, owner: &str, resource: &str, data: &Value) -> Result<()> {
    let check = |action: &str| require(ctx, auth, owner, action);
    check(&format!("{resource}.create"))?;
    match resource {
        "user" => {
            if let Some(permissions) = data.get("permissions") {
                check("user.setPermissions")?;
                validate_permissions(ctx, permissions)?;
            }
            if let Some(agent) = data.get("agent") {
                check("agent.create")?;
                if agent.get("profile").is_some() {
                    check("profile.create")?;
                    check("profile.setEnabled")?;
                    check("profile.setVisibility")?;
                }
            }
        }
        "profile" if data.get("visible").is_some() => check("profile.setVisibility")?,
        _ => {}
    }
    Ok(())
}

// The dispatcher has already ruled out *all* session credentials. Anonymous
// Create has no retry receipt; the enclosing RPC transaction is all-or-nothing.
pub fn register(ctx: &Ctx, params: &Value) -> Result<Value> {
    if params["resource"] != "user" {
        return Err(Error::new("UNAUTHENTICATED"));
    }
    if !ctx.policy.self_registration {
        return Err(forbidden());
    }
    fields(params, &["resource", "data"])?;
    create_user(ctx, None, required(params, "data")?).map(|(_, result)| result)
}

fn create_user(ctx: &Ctx, auth: Option<&Auth>, data: &Value) -> Result<(String, Value)> {
    let db = ctx.db;
    let owner = username(string(data, "username")?)?;
    if let Some(auth) = auth {
        require_create(ctx, auth, &owner, "user", data)?;
        fields(
            data,
            &[
                "username",
                "password",
                "displayName",
                "permissions",
                "agent",
            ],
        )?;
    } else {
        fields(data, &["username", "password", "displayName", "agent"])?;
        required(required(data, "agent")?, "profile")?;
    }
    let display = editable(data, "displayName", &owner)?;
    let password = required(data, "password")?;
    if password.as_str().is_none_or(str::is_empty) {
        return Err(invalid());
    }
    let mut first_card = None;
    if let Some(agent) = data.get("agent") {
        fields(agent, &["name", "description", "profile"])?;
        agent_name(string(agent, "name")?)?;
        editable(agent, "description", "")?;
        first_card = agent
            .get("profile")
            .map(|p| profile::parse(p, true))
            .transpose()?;
    }
    if lookup(db, "user", &owner)?.is_some() {
        return Err(Error::new("ALREADY_EXISTS"));
    }
    let permissions = match data.get("permissions") {
        Some(value) => value.to_string(),
        None => serde_json::to_string(&ctx.policy.default_user_permissions)?,
    };
    let generation = new_id();
    let revision = new_id();
    let hash = hash_password(password)?;
    db.execute(
        "INSERT INTO users (username,generation,password,display,permissions,revision)
        VALUES (?,?,?,?,?,?)",
        params![owner, generation, hash, display, permissions, revision],
    )?;
    if let Some(agent) = data.get("agent") {
        let (name, _) = insert_agent(ctx, agent, &owner)?;
        if let Some(profile) = first_card {
            profile.insert(db, name)?;
        }
    }
    let result = json!({"username":owner,"userRevision":generation,"revision":revision});
    Ok((generation, result))
}

fn provision(ctx: &Ctx, auth: &Auth, params: &Value) -> Result<(String, Value)> {
    let db = ctx.db;
    fields(params, &["resource", "data"])?;
    let data = required(params, "data")?;
    let resource = string(params, "resource")?;
    match resource {
        "user" => create_user(ctx, Some(auth), data),
        "agent" => {
            fields(data, &["username", "userRevision", "name", "description"])?;
            let owner = username(string(data, "username")?)?;
            let generation = string(data, "userRevision")?;
            if generation.trim().is_empty() {
                return Err(invalid());
            }
            let parent = lookup(db, "user", &owner)?.ok_or_else(|| Error::new("NOT_FOUND"))?;
            parent.check_owner(auth)?;
            require_create(ctx, auth, &parent.owner, resource, data)?;
            if generation != parent.generation {
                return Err(conflict());
            }
            let (name, revision) = insert_agent(ctx, data, &owner)?;
            touch_ancestors(db, &owner, None)?;
            Ok((parent.generation, json!({"name":name,"revision":revision})))
        }
        "profile" => {
            let agent = agent_name(string(data, "agent")?)?;
            let parent = lookup(db, "agent", agent)?.ok_or_else(|| Error::new("NOT_FOUND"))?;
            parent.check_owner(auth)?;
            require_create(ctx, auth, &parent.owner, resource, data)?;
            let (name, revision) = profile::parse(data, false)?.insert(db, agent)?;
            touch_ancestors(db, &parent.owner, Some(agent))?;
            Ok((parent.generation, json!({"name":name,"revision":revision})))
        }
        _ => Err(invalid()),
    }
}

fn insert_agent<'a>(ctx: &Ctx, data: &'a Value, owner: &str) -> Result<(&'a str, String)> {
    let db = ctx.db;
    let name = agent_name(string(data, "name")?)?;
    if db
        .prepare_cached("SELECT 1 FROM agents WHERE username=?")?
        .exists([owner])?
    {
        return Err(forbidden());
    }
    check_name(db, "agent", name)?;
    let description = editable(data, "description", name)?;
    let revision = new_id();
    db.execute(
        "INSERT INTO agents(name,username,description,revision) VALUES (?,?,?,?)",
        params![name, owner, description, revision],
    )?;
    db.execute(
        "UPDATE users SET default_agent=? WHERE username=? AND default_agent IS NULL",
        params![name, owner],
    )?;
    Ok((name, revision))
}
