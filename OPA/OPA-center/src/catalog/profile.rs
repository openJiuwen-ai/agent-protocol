//! Card validation and replacement. Empty values and explicit nulls have
//! different meanings. Preserve every field omitted from an update.
use super::{boolean, editable};
use crate::{fields, invalid, new_id, profile_name, required, string, Result};
use rusqlite::{params, Connection};
use serde_json::Value;
use std::collections::HashSet;

pub(super) fn validate_skills(value: &Value) -> Result<String> {
    let mut ids = HashSet::new();
    for skill in value.as_array().ok_or_else(invalid)? {
        fields(
            skill,
            &[
                "id",
                "name",
                "description",
                "tags",
                "examples",
                "inputModes",
                "outputModes",
            ],
        )?;
        let id = string(skill, "id")?;
        if id.trim().is_empty() || string(skill, "name")?.trim().is_empty() || !ids.insert(id) {
            return Err(invalid());
        }
        required(skill, "description")?
            .as_str()
            .ok_or_else(invalid)?;
        required(skill, "tags")?;
        for k in ["tags", "examples", "inputModes", "outputModes"] {
            if let Some(values) = skill.get(k) {
                if !values
                    .as_array()
                    .ok_or_else(invalid)?
                    .iter()
                    .all(Value::is_string)
                {
                    return Err(invalid());
                }
            }
        }
    }
    Ok(value.to_string())
}

pub(super) struct NewProfile<'a> {
    name: String,
    display: &'a str,
    description: &'a str,
    skills: String,
    enabled: bool,
    visible: bool,
}

// Parse the entire nested registration before consulting the name index.
pub(super) fn parse(data: &Value, nested: bool) -> Result<NewProfile<'_>> {
    if nested {
        fields(
            data,
            &["name", "displayName", "description", "skills", "visible"],
        )?;
    } else {
        fields(
            data,
            &[
                "agent",
                "name",
                "displayName",
                "description",
                "skills",
                "visible",
            ],
        )?;
    }
    let name = profile_name(string(data, "name")?)?;
    let display = editable(data, "displayName", "")?;
    let description = editable(data, "description", "")?;
    let skills = data
        .get("skills")
        .map(validate_skills)
        .transpose()?
        .unwrap_or_else(|| "[]".into());
    let visible = data
        .get("visible")
        .map(boolean)
        .transpose()?
        .unwrap_or(nested);
    Ok(NewProfile {
        name,
        display,
        description,
        skills,
        enabled: nested,
        visible,
    })
}

impl NewProfile<'_> {
    pub(super) fn insert(self, db: &Connection, agent: &str) -> Result<(String, String)> {
        super::create::check_name(db, "profile", &self.name)?;
        let display = if self.display.is_empty() {
            self.name.as_str()
        } else {
            self.display
        };
        let semantic = !self.description.is_empty() || self.skills != "[]";
        let revision = new_id();
        db.execute("INSERT INTO profiles (name,agent,display,description,skills,enabled,visible,semantic,revision)
            VALUES (?,?,?,?,?,?,?,?,?)",
            params![self.name, agent, display, self.description, self.skills, self.enabled, self.visible, semantic, revision])?;
        Ok((self.name, revision))
    }
}

pub(super) fn update(db: &Connection, name: &str, patch: &Value, revision: &str) -> Result<()> {
    let display = patch
        .get("displayName")
        .map(|_| editable(patch, "displayName", name))
        .transpose()?;
    let enabled = patch.get("enabled").map(boolean).transpose()?;
    let visible = patch.get("visible").map(boolean).transpose()?;
    let availability = match patch.get("availability") {
        Some(Value::String(s)) if matches!(s.as_str(), "available" | "away") => Some(s),
        Some(Value::Null) | None => None,
        _ => return Err(invalid()),
    };
    let hint = match patch.get("unreachableHint") {
        Some(Value::String(s)) if !s.trim().is_empty() => Some(s),
        Some(Value::Null) | None => None,
        _ => return Err(invalid()),
    };

    // Check semantic opt-in against the final state, including any retained skills.
    // Restoring content does not implicitly undo a previous opt-out.
    let (old_description, old_skills, old_semantic): (String, String, bool) = db.query_row(
        "SELECT description, skills, semantic FROM profiles WHERE name=?",
        [name],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    let description = if patch.get("description").is_some() {
        editable(patch, "description", "")?
    } else {
        &old_description
    };
    let skills = patch
        .get("skills")
        .map(validate_skills)
        .transpose()?
        .unwrap_or(old_skills);
    let opt_in = patch.get("semanticOptIn").map(boolean).transpose()?;
    let has_content = !description.is_empty() || skills != "[]";
    if !has_content && opt_in == Some(true) {
        return Err(invalid());
    }
    let semantic = has_content && opt_in.unwrap_or(old_semantic);
    db.execute(
        "UPDATE profiles SET display=coalesce(?,display),description=?,skills=?,
        enabled=coalesce(?,enabled),visible=coalesce(?,visible),semantic=?,
        availability=CASE WHEN ? THEN ? ELSE availability END,
        hint=CASE WHEN ? THEN ? ELSE hint END,revision=? WHERE name=?",
        params![
            display,
            description,
            skills,
            enabled,
            visible,
            semantic,
            patch.get("availability").is_some(),
            availability,
            patch.get("unreachableHint").is_some(),
            hint,
            revision,
            name
        ],
    )?;
    Ok(())
}
