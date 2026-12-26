//! One effective policy per database. Resolve presets only when opening the
//! database; never branch on the preset while serving an RPC.
use crate::{invalid, Auth, Ctx, Error, Result};
use anyhow::{ensure, Context};
use serde::{Deserialize, Deserializer, Serialize};
use std::collections::{HashMap, HashSet};

const ADMIN_ONLY: &[&str] = &["user.create", "user.setRole", "user.setPermissions"];
const OWNER: &[&str] = &[
    "user.update",
    "user.disable",
    "user.resetPassword",
    "user.delete",
    "user.setDefaultAgent",
    "agent.create",
    "agent.update",
    "agent.delete",
    "profile.create",
    "profile.update",
    "profile.setEnabled",
    "profile.setVisibility",
    "profile.delete",
    "publicKey.revoke",
];

// Omitted fields inherit the preset. Explicit nulls are invalid.
fn specified<'de, D: Deserializer<'de>, T: Deserialize<'de>>(
    d: D,
) -> std::result::Result<Option<T>, D::Error> {
    Option::<T>::deserialize(d)?
        .map(Some)
        .ok_or_else(|| serde::de::Error::custom("权限配置项不能为 null"))
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct PermissionConfig {
    #[serde(default, deserialize_with = "specified")]
    pub preset: Option<String>,
    #[serde(default, deserialize_with = "specified")]
    self_registration: Option<bool>,
    #[serde(default, deserialize_with = "specified")]
    default_user_permissions: Option<Vec<String>>,
    #[serde(default, deserialize_with = "specified")]
    allowed_user_permissions: Option<Vec<String>>,
    #[serde(default, deserialize_with = "specified")]
    admin_permissions: Option<Vec<String>>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Policy {
    #[serde(default)]
    pub preset: String,
    pub self_registration: bool,
    pub default_user_permissions: Vec<String>,
    pub allowed_user_permissions: Vec<String>,
    pub admin_permissions: Vec<String>,
}

fn valid_actions(names: &[String], admin: bool) -> bool {
    let mut seen = HashSet::new();
    names.iter().all(|action| {
        (OWNER.contains(&action.as_str()) || (admin && ADMIN_ONLY.contains(&action.as_str())))
            && seen.insert(action)
    })
}

impl Policy {
    pub fn resolve(cfg: Option<&PermissionConfig>, saved: Option<&Policy>) -> anyhow::Result<Self> {
        if let (None, Some(previous)) = (cfg, saved) {
            previous.validate()?;
            return Ok(previous.clone());
        }
        let cfg = cfg.cloned().unwrap_or_default();
        let mut presets: HashMap<String, Policy> =
            serde_yaml::from_str(include_str!("../permission-presets.yaml"))?;
        let name = cfg
            .preset
            .as_deref()
            .or_else(|| saved.map(|s| s.preset.as_str()))
            .unwrap_or("open");
        let base = presets.remove(name).context("未知 permission.preset")?;
        let policy = Self {
            preset: name.to_owned(),
            self_registration: cfg.self_registration.unwrap_or(base.self_registration),
            default_user_permissions: cfg
                .default_user_permissions
                .unwrap_or(base.default_user_permissions),
            allowed_user_permissions: cfg
                .allowed_user_permissions
                .unwrap_or(base.allowed_user_permissions),
            admin_permissions: cfg.admin_permissions.unwrap_or(base.admin_permissions),
        };
        policy.validate()?;
        Ok(policy)
    }

    /// Before the split, profile.update covered the two publication switches.
    pub fn legacy() -> Self {
        let cfg = PermissionConfig {
            preset: Some("regulated".into()),
            ..Default::default()
        };
        let mut policy = Self::resolve(Some(&cfg), None).expect("内置监管预设");
        policy
            .default_user_permissions
            .extend(["profile.setEnabled".into(), "profile.setVisibility".into()]);
        policy
    }

    fn validate(&self) -> anyhow::Result<()> {
        ensure!(
            matches!(self.preset.as_str(), "open" | "regulated"),
            "未知 permission.preset"
        );
        ensure!(
            valid_actions(&self.admin_permissions, true),
            "adminPermissions 含重复或非法权限"
        );
        ensure!(
            valid_actions(&self.allowed_user_permissions, false),
            "allowedUserPermissions 含重复或非法权限"
        );
        self.validate_user_permissions(&self.default_user_permissions)
            .context("defaultUserPermissions 含重复、非法或超出可授权范围的权限")
    }

    fn grantable(&self, action: &str) -> bool {
        self.allowed_user_permissions.iter().any(|a| a == action)
            && self.admin_permissions.iter().any(|a| a == action)
    }

    pub fn validate_user_permissions(&self, permissions: &[String]) -> Result<()> {
        if !valid_actions(permissions, false) {
            return Err(invalid());
        }
        if permissions.iter().any(|action| !self.grantable(action)) {
            return Err(Error::new("FORBIDDEN"));
        }
        Ok(())
    }
}

/// The caller resolves ownership and checks the account generation inside
/// the write transaction. An administrator never inherits owner privileges.
pub fn require(ctx: &Ctx, auth: &Auth, owner: &str, action: &str) -> Result<()> {
    let permitted = if auth.admin {
        ctx.policy.admin_permissions.iter().any(|a| a == action)
    } else {
        auth.username == owner
            && ctx.policy.grantable(action)
            && auth.permissions.iter().any(|a| a == action)
    };
    if auth.management && permitted {
        Ok(())
    } else {
        Err(Error::new("FORBIDDEN"))
    }
}

pub(crate) fn require_patch(
    ctx: &Ctx,
    auth: &Auth,
    owner: &str,
    resource: &str,
    patch: &serde_json::Value,
) -> Result<()> {
    let fields = patch
        .as_object()
        .filter(|m| !m.is_empty())
        .ok_or_else(invalid)?;
    for (key, value) in fields {
        let action = match (resource, key.as_str()) {
            ("user", "displayName") => "user.update",
            ("user", "password") => "user.resetPassword",
            ("user", "enabled") if !auth.admin && value == true => {
                return Err(Error::new("FORBIDDEN"))
            }
            ("user", "enabled") => "user.disable",
            ("user", "defaultAgent") => "user.setDefaultAgent",
            ("user", "role") => "user.setRole",
            ("user", "permissions") => "user.setPermissions",
            ("agent", "description") => "agent.update",
            ("profile", "enabled") => "profile.setEnabled",
            ("profile", "visible") => "profile.setVisibility",
            (
                "profile",
                "displayName" | "description" | "skills" | "semanticOptIn" | "availability"
                | "unreachableHint",
            ) => "profile.update",
            _ => return Err(invalid()),
        };
        require(ctx, auth, owner, action)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn resolve(yaml: &str, saved: Option<&Policy>) -> anyhow::Result<Policy> {
        let cfg = serde_yaml::from_str(yaml)?;
        Policy::resolve(Some(&cfg), saved)
    }

    #[test]
    fn defaults_overrides_and_restart_preserve_their_distinct_meanings() {
        let open = Policy::resolve(None, None).unwrap();
        assert_eq!(open.preset, "open");
        assert!(open.self_registration);
        assert_eq!(open.admin_permissions.len(), 17);
        assert_eq!(open.default_user_permissions.len(), 14);
        assert_eq!(open.allowed_user_permissions, open.default_user_permissions);
        let modified = resolve(
            "preset: regulated\nselfRegistration: true\ndefaultUserPermissions: []",
            None,
        )
        .unwrap();
        assert!(modified.default_user_permissions.is_empty());
        assert!(modified.self_registration);
        let stored = serde_json::from_str(&serde_json::to_string(&modified).unwrap()).unwrap();
        assert_eq!(Policy::resolve(None, Some(&stored)).unwrap(), modified);
        let regulated = resolve("{}", Some(&stored)).unwrap();
        assert_eq!(regulated.preset, "regulated");
        assert!(!regulated.self_registration);
        assert_eq!(regulated.admin_permissions, open.admin_permissions);
        assert_eq!(regulated.allowed_user_permissions.len(), 9);
        assert_eq!(
            regulated.default_user_permissions,
            ["user.update", "profile.update"]
        );
        assert_eq!(Policy::legacy().default_user_permissions.len(), 4);
    }

    #[test]
    fn invalid_or_ambiguous_overrides_do_not_silently_relax_policy() {
        for bad in [
            "preset: personal",
            "preset: null",
            "bogus: true",
            "maxAgentsPerUser: 1",
            "maxAgentsPerUser: 2",
            "preset: regulated\nmaxAgentsPerUser: null",
            "selfRegistration: 'true'",
            "selfRegistration: null",
            "adminPermissions: [user.create, user.create]",
            "allowedUserPermissions: [user.setRole]",
            "allowedUserPermissions: [user.update]",
            "defaultUserPermissions:",
            "defaultUserPermissions: null",
            "defaultUserPermissions: [role.admin]",
            "adminPermissions: []",
            "preset: regulated\ndefaultUserPermissions: [user.delete]",
        ] {
            assert!(resolve(bad, None).is_err(), "{bad}");
        }
        let reduced = resolve(
            "defaultUserPermissions: []\nadminPermissions: [user.create]",
            None,
        )
        .unwrap();
        for name in [
            "user.create",
            "user.setRole",
            "user.setPermissions",
            "role.admin",
        ] {
            assert_eq!(
                reduced
                    .validate_user_permissions(&[name.into()])
                    .unwrap_err()
                    .code,
                "INVALID_PARAMS"
            );
        }
        assert_eq!(
            reduced
                .validate_user_permissions(&["user.update".into()])
                .unwrap_err()
                .code,
            "FORBIDDEN"
        );
        assert!(reduced.validate_user_permissions(&[]).is_ok());
    }
}
