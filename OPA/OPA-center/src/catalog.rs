//! Directory transactions for users, agents and profiles.
//!
//! The caller authenticates the management session inside the same transaction.
//! Each change replaces only the affected static revisions, never a sibling's.
mod create;
mod profile;
#[cfg(test)]
mod tests;

use crate::{
    agent_name, binding, fields, invalid, new_id, password_hash,
    policy::{require, require_patch},
    profile_name, required, string, username, Auth, Ctx, Error, Result,
};
use argon2::{Argon2, PasswordHash, PasswordVerifier};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};

pub use create::{init, register};

/// A migrated card follows the same skill contract as a new registration.
pub fn validate_import(skills: &Value) -> Result<()> {
    profile::validate_skills(skills).map(drop)
}

fn forbidden() -> Error {
    Error::new("FORBIDDEN")
}

fn conflict() -> Error {
    Error::new("REVISION_CONFLICT")
}

fn validate_permissions(ctx: &Ctx, value: &Value) -> Result<String> {
    let permissions: Vec<String> = serde_json::from_value(value.clone()).map_err(|_| invalid())?;
    ctx.policy.validate_user_permissions(&permissions)?;
    Ok(value.to_string())
}

fn editable<'a>(data: &'a Value, field: &str, fallback: &'a str) -> Result<&'a str> {
    match data.get(field) {
        None => Ok(fallback),
        Some(Value::String(s)) if s.is_empty() => Ok(fallback),
        Some(Value::String(s)) if !s.trim().is_empty() => Ok(s),
        _ => Err(invalid()),
    }
}

fn boolean(value: &Value) -> Result<bool> {
    value.as_bool().ok_or_else(invalid)
}

fn hash_password(value: &Value) -> Result<String> {
    password_hash(
        value
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or_else(invalid)?,
    )
}

// All three lookups follow current parent links, never a client-supplied owner.
struct Target {
    owner: String,
    generation: String,
    revision: String,
    // For profiles this is the parent to update even after the profile is removed.
    agent: Option<String>,
}

fn lookup(db: &Connection, resource: &str, key: &str) -> Result<Option<Target>> {
    let sql = match resource {
        "user" => "SELECT username,generation,revision,NULL FROM users WHERE username=?1",
        "agent" => {
            "SELECT u.username,u.generation,a.revision,NULL
            FROM agents a JOIN users u ON u.username=a.username WHERE a.name=?1"
        }
        "profile" => {
            "SELECT u.username,u.generation,p.revision,p.agent
            FROM profiles p JOIN agents a ON a.name=p.agent JOIN users u ON u.username=a.username
            WHERE p.name=?1"
        }
        _ => return Err(invalid()),
    };
    Ok(db
        .query_row(sql, [key], |r| {
            Ok(Target {
                owner: r.get(0)?,
                generation: r.get(1)?,
                revision: r.get(2)?,
                agent: r.get(3)?,
            })
        })
        .optional()?)
}

impl Target {
    fn check_owner(&self, auth: &Auth) -> Result<()> {
        if auth.admin || (self.owner == auth.username && self.generation == auth.generation) {
            Ok(())
        } else {
            Err(forbidden())
        }
    }
}

// Sensitive self-service operations require a second proof inside this
// transaction. Never accept or retain the target's password on an admin reset.
fn confirm_password(
    ctx: &Ctx,
    target: &Target,
    password: Option<&Value>,
    needed: bool,
) -> Result<()> {
    if !needed {
        return if password.is_some() {
            Err(invalid())
        } else {
            Ok(())
        };
    }
    let password = password
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .ok_or_else(invalid)?;
    let hash: String = ctx.db.query_row(
        "SELECT password FROM users WHERE generation=?",
        [&target.generation],
        |row| row.get(0),
    )?;
    let hash = PasswordHash::new(&hash).map_err(|_| forbidden())?;
    Argon2::default()
        .verify_password(password.as_bytes(), &hash)
        .map_err(|_| forbidden())
}

// Check the actual subtree, including hidden and disabled cards, before
// examining the requested revision. A cascade flag only confirms the scope.
fn check_delete(
    ctx: &Ctx,
    auth: &Auth,
    owner: &str,
    resource: &str,
    key: &str,
    cascade: bool,
) -> Result<bool> {
    require(ctx, auth, owner, &format!("{resource}.delete"))?;
    let (agents, profiles): (bool, bool) = match resource {
        "user" => ctx.db.query_row(
            "SELECT EXISTS(SELECT 1 FROM agents WHERE username=?1),
                EXISTS(SELECT 1 FROM agents a JOIN profiles p ON p.agent=a.name WHERE a.username=?1)",
            [key], |r| Ok((r.get(0)?, r.get(1)?))
        )?,
        "agent" => (false, ctx.db.query_row(
            "SELECT EXISTS(SELECT 1 FROM profiles WHERE agent=?)", [key], |r| r.get(0)
        )?),
        "profile" => (false, false),
        _ => return Err(invalid()),
    };
    if cascade && agents {
        require(ctx, auth, owner, "agent.delete")?;
    }
    if cascade && profiles {
        require(ctx, auth, owner, "profile.delete")?;
    }
    Ok(!cascade && (agents || profiles))
}

fn touch_ancestors(db: &Connection, owner: &str, agent: Option<&str>) -> Result<()> {
    if let Some(parent) = agent {
        db.execute(
            "UPDATE agents SET revision=? WHERE name=?",
            params![new_id(), parent],
        )?;
    }
    db.execute(
        "UPDATE users SET revision=? WHERE username=?",
        params![new_id(), owner],
    )?;
    Ok(())
}

pub fn write(ctx: &Ctx, auth: &Auth, method: &str, id: &Value, params: &Value) -> Result<Value> {
    if !auth.management {
        return Err(forbidden());
    }
    if method == "Create" {
        return create::execute(ctx, auth, id, params);
    }
    let resource = string(params, "resource")?;
    let filter = required(params, "filter")?;
    let key = match resource {
        "user" => {
            fields(filter, &["username"])?;
            username(string(filter, "username")?)?
        }
        "agent" | "profile" => {
            fields(filter, &["name"])?;
            let name = string(filter, "name")?;
            if resource == "agent" {
                agent_name(name)?.to_owned()
            } else {
                profile_name(name)?
            }
        }
        _ => return Err(invalid()),
    };
    let rev = string(params, "revision")?;
    if rev.trim().is_empty() {
        return Err(invalid());
    }
    let target = lookup(ctx.db, resource, &key)?.ok_or_else(|| Error::new("NOT_FOUND"))?;
    target.check_owner(auth)?;
    let mut blocked_by_children = false;
    let mut permissions = None;
    match method {
        "Update" => {
            fields(
                params,
                &["resource", "filter", "revision", "patch", "currentPassword"],
            )?;
            let patch = required(params, "patch")?;
            require_patch(ctx, auth, &target.owner, resource, patch)?;
            permissions = patch
                .get("permissions")
                .map(|v| validate_permissions(ctx, v))
                .transpose()?;
        }
        "Delete" => {
            fields(
                params,
                &[
                    "resource",
                    "filter",
                    "revision",
                    "cascade",
                    "currentPassword",
                ],
            )?;
            if resource == "profile" && params.get("cascade").is_some() {
                return Err(invalid());
            }
            let cascade = params
                .get("cascade")
                .map(boolean)
                .transpose()?
                .unwrap_or(false);
            blocked_by_children = check_delete(ctx, auth, &target.owner, resource, &key, cascade)?;
        }
        _ => return Err(invalid()),
    }
    if target.revision != rev {
        return Err(conflict());
    }
    let confirm = resource == "user"
        && target.generation == auth.generation
        && (method == "Delete"
            || params["patch"].get("password").is_some()
            || params["patch"]["enabled"] == false);
    confirm_password(ctx, &target, params.get("currentPassword"), confirm)?;

    let mut result = if resource == "user" {
        json!({"username":key, "userRevision":target.generation})
    } else {
        json!({"name":key})
    };
    if method == "Update" {
        let patch = &params["patch"];
        let revision = new_id();
        match resource {
            "user" => update_user(ctx, &target, patch, &revision, permissions)?,
            "agent" => {
                ctx.db.execute(
                    "UPDATE agents SET description=?,revision=? WHERE name=?",
                    params![editable(patch, "description", &key)?, revision, key],
                )?;
            }
            "profile" => profile::update(ctx.db, &key, patch, &revision)?,
            _ => return Err(invalid()),
        }
        result["revision"] = Value::String(revision);
    } else {
        delete(ctx, &target, resource, &key, blocked_by_children)?;
    }
    if resource != "user" {
        touch_ancestors(ctx.db, &target.owner, target.agent.as_deref())?;
    }
    Ok(result)
}

fn protect_admin(db: &Connection, owner: &str) -> Result<()> {
    let another_admin: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM users WHERE role='admin' AND enabled=1 AND username<>?)",
        [owner],
        |r| r.get(0),
    )?;
    if !another_admin {
        return Err(Error::new("INVALID_STATE"));
    }
    Ok(())
}

fn update_user(
    ctx: &Ctx,
    target: &Target,
    patch: &Value,
    revision: &str,
    permissions: Option<String>,
) -> Result<()> {
    let owner = &target.owner;
    let display = patch
        .get("displayName")
        .map(|_| editable(patch, "displayName", owner))
        .transpose()?;
    let role = match patch.get("role") {
        None => None,
        Some(Value::String(s)) if matches!(s.as_str(), "user" | "admin") => Some(s),
        _ => return Err(invalid()),
    };
    let enabled = patch.get("enabled").map(boolean).transpose()?;
    if role.map(String::as_str) == Some("user") || enabled == Some(false) {
        protect_admin(ctx.db, owner)?;
    }
    let default = if patch.get("defaultAgent").is_some() {
        let name = agent_name(string(patch, "defaultAgent")?)?;
        let agent = lookup(ctx.db, "agent", name)?.ok_or_else(|| Error::new("NOT_FOUND"))?;
        if agent.owner != *owner {
            return Err(forbidden());
        }
        Some(name)
    } else {
        None
    };
    let password = patch.get("password").map(hash_password).transpose()?;
    if password.is_some() || enabled == Some(false) {
        binding::invalidate(ctx, &target.generation)?;
    }
    ctx.db.execute("UPDATE users SET display=coalesce(?,display),role=coalesce(?,role),
        enabled=coalesce(?,enabled),default_agent=coalesce(?,default_agent),
        permissions=coalesce(?,permissions),password=coalesce(?,password),revision=? WHERE username=?",
        params![display, role, enabled, default, permissions, password, revision, owner])?;
    Ok(())
}

fn delete(
    ctx: &Ctx,
    target: &Target,
    resource: &str,
    key: &str,
    blocked_by_children: bool,
) -> Result<()> {
    let db = ctx.db;
    match resource {
        "user" => {
            protect_admin(db, key)?;
            if blocked_by_children {
                return Err(Error::new("HAS_CHILDREN"));
            }
            binding::invalidate(ctx, &target.generation)?;
            db.execute("DELETE FROM users WHERE username=?", [key])?;
        }
        "agent" => {
            if blocked_by_children {
                return Err(Error::new("HAS_CHILDREN"));
            }
            binding::remove_agent(ctx, key)?;
            db.execute(
                "UPDATE users SET default_agent=NULL WHERE username=? AND default_agent=?",
                params![target.owner, key],
            )?;
            db.execute("DELETE FROM agents WHERE name=?", [key])?;
        }
        "profile" => {
            db.execute("DELETE FROM profiles WHERE name=?", [key])?;
        }
        _ => return Err(invalid()),
    }
    Ok(())
}
