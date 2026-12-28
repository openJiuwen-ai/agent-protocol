//! Query always runs on one SQLite snapshot. Authorization is applied before
//! matching, scoring and paging. Only paged rows are expanded into wire objects.
use crate::{
    agent_name, binding, discovery::semantic, fields, invalid, mac, nfc, profile_name, required,
    string, username, Auth, Ctx, Error, Result,
};
use rusqlite::{params_from_iter, Connection, Row};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use subtle::ConstantTimeEq;

pub fn init(db: &Connection) -> Result<()> {
    semantic::init(db)
}

pub fn query(ctx: &Ctx, auth: &Auth, params: &Value) -> Result<Value> {
    if string(params, "resource")? == "publicKey" {
        fields(params, &["resource", "filter"])?;
        let filter = required(params, "filter")?;
        fields(filter, &["agent", "kid"])?;
        let agent = agent_name(string(filter, "agent")?)?;
        let kid = string(filter, "kid")?;
        if kid.trim().is_empty() {
            return Err(invalid());
        }
        return binding::history(ctx, auth, agent, kid);
    }

    let search = Search::parse(params)?;
    let mut hits = search.scan(ctx, auth)?;
    hits.sort_unstable_by(|a, b| b.score.cmp(&a.score).then(a.key.cmp(&b.key)));

    // The surrounding read transaction checks for committed directory changes.
    // Leases also expire without writes, including during an expensive vector scan.
    let mut now = ctx.now.max(crate::now());
    loop {
        hits.retain(|h| h.online_until > now);
        let fresh = Ctx { now, ..*ctx };
        let (result, deadline) = search.page(&fresh, auth, &hits)?;
        now = now.max(crate::now());
        if now < deadline {
            return Ok(result);
        }
    }
}

struct Search<'a> {
    resource: &'a str,
    filter: BTreeMap<&'a str, String>,
    text: String,
    cursor: Option<&'a str>,
    limit: usize,
}

struct Hit {
    key: String,
    score: u8,
    digest: [u8; 32],
    // Directory management can still return the row after its lease expires.
    online_until: i64,
    lease_end: i64,
}

fn folded(value: &str) -> String {
    nfc(value).to_ascii_lowercase()
}

impl<'a> Search<'a> {
    fn parse(params: &'a Value) -> Result<Self> {
        fields(params, &["resource", "filter", "text", "cursor", "limit"])?;
        let resource = string(params, "resource")?;
        let allowed: &[&str] = match resource {
            "user" => &["username", "displayName", "keyword"],
            "agent" => &["name", "username", "description", "keyword"],
            "profile" => &[
                "name",
                "username",
                "agent",
                "displayName",
                "description",
                "skills",
                "keyword",
            ],
            _ => return Err(invalid()),
        };
        let mut filter = BTreeMap::new();
        if let Some(raw) = params.get("filter") {
            fields(raw, allowed)?;
            for (key, value) in raw
                .as_object()
                .filter(|o| !o.is_empty())
                .ok_or_else(invalid)?
            {
                let val = value
                    .as_str()
                    .filter(|s| !s.trim().is_empty())
                    .ok_or_else(invalid)?;
                let value = match key.as_str() {
                    "username" => username(val)?,
                    "name" if resource == "profile" => profile_name(val)?,
                    "agent" | "name" => agent_name(val)?.to_owned(),
                    _ => folded(val.trim()),
                };
                filter.insert(key.as_str(), value);
            }
        }
        let text = match params.get("text") {
            None => String::new(),
            Some(v) => nfc(v.as_str().ok_or_else(invalid)?.trim()),
        };
        if params.get("text").is_some() && resource != "profile" {
            return Err(invalid());
        }
        let cursor = match params.get("cursor") {
            None => None,
            Some(v) => Some(
                v.as_str()
                    .filter(|s| !s.trim().is_empty())
                    .ok_or_else(invalid)?,
            ),
        };
        let limit = match params.get("limit") {
            None => 5,
            Some(v) => v
                .as_u64()
                .filter(|n| (1..=100).contains(n))
                .ok_or_else(invalid)? as usize,
        };
        Ok(Self {
            resource,
            filter,
            text,
            cursor,
            limit,
        })
    }

    // These are the only fields used by filter.keyword. In particular, profile
    // searches may match a person's name but never expose it or match a private hint.
    fn searchable(&self) -> &'static [&'static str] {
        match self.resource {
            "user" => &["username", "displayName"],
            "agent" => &["name", "username", "description"],
            _ => &[
                "name",
                "username",
                "owner_display",
                "displayName",
                "description",
                "skills",
            ],
        }
    }

    fn matches(&self, row: &Row) -> Result<bool> {
        let matches_field = |key: &str, value: &str| -> Result<bool> {
            let raw = column(row, key)?;
            if key != "skills" {
                return Ok(folded(raw).contains(value));
            }
            let skills: Value = serde_json::from_str(raw)?;
            Ok(skills.as_array().into_iter().flatten().any(|skill| {
                ["id", "name", "description", "tags", "examples"]
                    .iter()
                    .any(|key| {
                        let v = &skill[*key];
                        let contains = |s: &str| folded(s).contains(value);
                        v.as_str().is_some_and(contains)
                            || v.as_array()
                                .into_iter()
                                .flatten()
                                .filter_map(Value::as_str)
                                .any(contains)
                    })
            }))
        };
        for (&key, value) in &self.filter {
            match key {
                "name" | "username" | "agent" => (), // exact predicates are pushed into SQL
                "keyword" => {
                    let mut found = false;
                    for field in self.searchable() {
                        if matches_field(field, value)? {
                            found = true;
                            break;
                        }
                    }
                    if !found {
                        return Ok(false);
                    }
                }
                _ if !matches_field(key, value)? => return Ok(false),
                _ => (),
            }
        }
        Ok(true)
    }

    // Search material, including the raw texts used for Gateway exact_match,
    // survives in a digest only. Keys, routes and ordinary renewals are excluded.
    fn fingerprint(&self, row: &Row) -> Result<[u8; 32]> {
        let mut h = Sha256::new();
        for &field in self.searchable().iter().chain(["generation"].iter()) {
            let s = column(row, field)?;
            h.update((s.len() as u64).to_be_bytes());
            h.update(s.as_bytes());
        }
        if self.resource == "profile" {
            // A hidden or disabled card remains visible to some readers.
            // Invalidate their pages as well when those flags change.
            h.update([
                row.get::<_, bool>("enabled")? as u8,
                row.get::<_, bool>("public")? as u8,
            ]);
        }
        Ok(h.finalize().into())
    }

    fn scan(&self, ctx: &Ctx, auth: &Auth) -> Result<Vec<Hit>> {
        let vector = if self.text.is_empty() {
            None
        } else {
            let model = ctx.model.ok_or_else(semantic::unavailable)?;
            Some((model, model.embed(&self.text)))
        };
        let mut args: Vec<&str> = Vec::new();
        let mut sql = match self.resource {
            "user" => String::from(
                "SELECT u.username, u.generation, u.display AS displayName FROM users u"
            ),
            "agent" => String::from(
                "SELECT a.name, u.generation, u.username, a.description, u.enabled AS account_enabled,
                    (SELECT lease_end FROM binding_online WHERE agent=a.name) AS lease_end,
                    EXISTS(SELECT 1 FROM profiles p
                           WHERE p.agent=a.name AND p.enabled=1 AND p.visible=1) AS public
                 FROM agents a JOIN users u ON u.username=a.username"
            ),
            _ => {
                let mut select = String::from(
                    "SELECT p.name, u.generation, u.username, u.display AS owner_display,
                        p.display AS displayName, p.description, p.skills, p.enabled,
                        p.visible AS public, u.enabled AS account_enabled,
                        (SELECT lease_end FROM binding_online WHERE agent=a.name) AS lease_end"
                );
                if vector.is_some() {
                    select.push_str(",v.vector");
                }
                select.push_str(
                    " FROM profiles p JOIN agents a ON a.name=p.agent
                      JOIN users u ON u.username=a.username"
                );
                if let Some((model, _)) = &vector {
                    select.push_str(
                        " LEFT JOIN profile_vectors v ON v.name=p.name
                          AND v.revision=p.revision AND v.model=?"
                    );
                    args.push(&model.id);
                }
                select
            }
        };
        sql.push_str(" WHERE 1");
        if self.resource == "user" && !auth.admin {
            sql.push_str(" AND u.generation=?");
            args.push(&auth.generation);
        }
        if vector.is_some() {
            sql.push_str(" AND p.semantic=1");
        }
        for (&field, value) in &self.filter {
            sql.push_str(match field {
                "username" => " AND u.username=?",
                "name" if self.resource == "profile" => " AND p.name=?",
                "name" => " AND a.name=?",
                "agent" => " AND p.agent=?",
                _ => continue,
            });
            args.push(value);
        }

        let mut stmt = ctx.db.prepare_cached(&sql)?;
        let mut rows = stmt.query(params_from_iter(args))?;
        let mut hits = Vec::new();
        while let Some(row) = rows.next()? {
            let self_or_admin = auth.admin || column(row, "generation")? == auth.generation;
            let mut online_until = i64::MAX;
            let mut lease_end = 0;
            if self.resource != "user" {
                let enabled = row.get::<_, bool>("account_enabled")?
                    && (self.resource == "agent" || row.get::<_, bool>("enabled")?);
                if enabled {
                    lease_end = row.get::<_, Option<i64>>("lease_end")?.unwrap_or_default();
                }
                if !(auth.management && self_or_admin) {
                    if lease_end <= ctx.now || (!self_or_admin && !row.get::<_, bool>("public")?) {
                        continue;
                    }
                    online_until = lease_end;
                }
            }
            if !self.matches(row)? {
                continue;
            }
            let mut score = 0;
            if let Some((model, q)) = &vector {
                let cache = row.get_ref("vector")?.as_blob().ok();
                score = model.score(
                    q,
                    cache,
                    column(row, "displayName")?,
                    column(row, "description")?,
                    column(row, "skills")?,
                )?;
                if score < semantic::MIN_SCORE {
                    continue;
                }
            }
            hits.push(Hit {
                key: row.get(0)?,
                score,
                digest: self.fingerprint(row)?,
                online_until,
                lease_end,
            });
        }
        Ok(hits)
    }

    fn cursor_tag(&self, ctx: &Ctx, auth: &Auth, hits: &[Hit], pos: usize) -> Result<String> {
        let mut revision = Sha256::new();
        for hit in hits {
            revision.update([hit.score]);
            revision.update(hit.digest);
        }
        let mut permissions = auth.permissions.clone();
        permissions.sort_unstable();
        let model = ctx
            .model
            .filter(|_| !self.text.is_empty())
            .map(|m| (&m.id, semantic::MIN_SCORE));
        let payload = serde_json::to_vec(&(
            "OPA3-CURSOR",
            ctx.url,
            &auth.username,
            &auth.generation,
            auth.admin,
            auth.management,
            permissions,
            self.resource,
            &self.filter,
            &self.text,
            self.limit,
            model,
            revision.finalize().as_slice(),
            pos,
        ))?;
        Ok(mac(ctx.key, &payload))
    }

    fn page(&self, ctx: &Ctx, auth: &Auth, hits: &[Hit]) -> Result<(Value, i64)> {
        let invalid_cursor = || Error::new("INVALID_CURSOR");
        let start = if let Some(cursor) = self.cursor {
            let (index, tag) = cursor.split_once('.').ok_or_else(invalid_cursor)?;
            let offset = index
                .parse::<usize>()
                .ok()
                .filter(|n| *n > 0 && *n < hits.len() && n.to_string() == index)
                .ok_or_else(invalid_cursor)?;
            let expected = self.cursor_tag(ctx, auth, hits, offset)?;
            if !bool::from(tag.as_bytes().ct_eq(expected.as_bytes())) {
                return Err(invalid_cursor());
            }
            offset
        } else {
            0
        };
        let end = (start + self.limit).min(hits.len());
        let mut items = Vec::with_capacity(end - start);
        let mut deadline = hits
            .iter()
            .map(|h| h.online_until)
            .min()
            .unwrap_or(i64::MAX);
        for hit in &hits[start..end] {
            let online = hit.lease_end > ctx.now;
            if online {
                deadline = deadline.min(hit.lease_end);
            }
            let item = match self.resource {
                "user" => user(ctx, &hit.key)?,
                "agent" => agent(ctx, auth, &hit.key, online)?,
                _ => profile(ctx, auth, &hit.key, online)?,
            };
            items.push(item);
        }
        let mut response = json!({"items":items});
        if end < hits.len() {
            response["nextCursor"] =
                json!(format!("{end}.{}", self.cursor_tag(ctx, auth, hits, end)?));
        }
        Ok((response, deadline))
    }
}

fn column<'r>(row: &'r Row<'_>, field: &str) -> Result<&'r str> {
    row.get_ref(field)?
        .as_str()
        .map_err(|_| Error::new("INTERNAL_ERROR"))
}

fn user(ctx: &Ctx, name: &str) -> Result<Value> {
    let mut stmt = ctx.db.prepare_cached(
        "SELECT username,generation,display,role,enabled,default_agent,permissions,revision
         FROM users WHERE username=?",
    )?;
    let mut rows = stmt.query([name])?;
    let row = rows.next()?.ok_or_else(|| Error::new("INTERNAL_ERROR"))?;
    Ok(json!({
        "username":name,"userRevision":column(row,"generation")?,"displayName":column(row,"display")?,
        "role":column(row,"role")?,"enabled":row.get::<_,bool>("enabled")?,
        "defaultAgent":row.get::<_,Option<String>>("default_agent")?,
        "permissions":serde_json::from_str::<Value>(column(row,"permissions")?)?,
        "revision":column(row,"revision")?,
    }))
}

fn connection(ctx: &Ctx, name: &str, online: bool) -> Result<Value> {
    if online {
        binding::view(ctx, name)
    } else {
        Ok(json!({"route":null}))
    }
}

fn agent(ctx: &Ctx, auth: &Auth, name: &str, online: bool) -> Result<Value> {
    let mut stmt = ctx.db.prepare_cached(
        "SELECT a.username,a.description,a.revision,u.generation FROM agents a
         JOIN users u ON u.username=a.username WHERE a.name=?",
    )?;
    let mut rows = stmt.query([name])?;
    let row = rows.next()?.ok_or_else(|| Error::new("INTERNAL_ERROR"))?;
    let mut item = connection(ctx, name, online)?;
    item["name"] = json!(name);
    item["username"] = json!(column(row, "username")?);
    item["description"] = json!(column(row, "description")?);
    if auth.admin || column(row, "generation")? == auth.generation {
        item["revision"] = json!(column(row, "revision")?);
    }
    Ok(item)
}

fn profile(ctx: &Ctx, auth: &Auth, name: &str, online: bool) -> Result<Value> {
    let mut stmt = ctx.db.prepare_cached(
        "SELECT p.*,a.username,u.generation FROM profiles p JOIN agents a ON a.name=p.agent
         JOIN users u ON u.username=a.username WHERE p.name=?",
    )?;
    let mut rows = stmt.query([name])?;
    let row = rows.next()?.ok_or_else(|| Error::new("INTERNAL_ERROR"))?;
    let agent = column(row, "agent")?;
    let mut item = connection(ctx, agent, online)?;
    item["name"] = json!(name);
    item["username"] = json!(column(row, "username")?);
    item["agent"] = json!(agent);
    item["displayName"] = json!(column(row, "display")?);
    item["description"] = json!(column(row, "description")?);
    item["skills"] = serde_json::from_str(column(row, "skills")?)?;
    if auth.admin || column(row, "generation")? == auth.generation {
        item["revision"] = json!(column(row, "revision")?);
        item["enabled"] = json!(row.get::<_, bool>("enabled")?);
        item["visible"] = json!(row.get::<_, bool>("visible")?);
        item["semanticOptIn"] = json!(row.get::<_, bool>("semantic")?);
        if let Some(availability) = row.get::<_, Option<String>>("availability")? {
            item["availability"] = json!(availability);
        }
        if let Some(hint) = row.get::<_, Option<String>>("hint")? {
            item["unreachableHint"] = json!(hint);
        }
    }
    Ok(item)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{digest, now, storage};
    use std::path::Path;

    fn actor(username: &str, management: bool) -> Auth {
        Auth {
            username: username.into(),
            generation: format!("generation-{username}"),
            admin: management && username == "admin",
            management,
            permissions: vec!["profile.update".into()],
            sid: digest(username),
        }
    }

    fn setup() -> Connection {
        let db = Connection::open_in_memory().unwrap();
        storage::schema(&db).unwrap();
        db.execute_batch(r#"
            INSERT INTO users(username,generation,display,password,default_agent,revision) VALUES
                ('sunlan','generation-sunlan','孙岚','x','work','u1'),
                ('linyue','generation-linyue','林悦','x',null,'u2');
            INSERT INTO agents VALUES ('work','sunlan','业务助手','a1');
            INSERT INTO profiles VALUES
                ('A','work','分析','信贷','[]',1,0,1,'away','值班电话','p1'),
                ('B','work','测试','信贷','[]',0,1,1,null,null,'p2'),
                ('C','work','咨询','负责北京海淀区信贷业务','[]',1,1,1,'away','值班电话','p3'),
                ('Démo','work','咨询','负责北京海淀区信贷业务',
                   '[{"id":"risk","name":"风控","description":"","tags":["信贷"],"examples":["谁来评估风险"],"inputModes":["audio"]}]',1,1,1,null,null,'p4');
        "#).unwrap();
        let c = ctx(&db);
        let owner = actor("sunlan", false);
        binding::login(
            &c,
            "sunlan",
            &owner.generation,
            &json!({}),
            "sunlan",
            c.now + 3600000,
        )
        .unwrap();
        binding::control(
            &c,
            &owner,
            "ReportHeartbeat",
            &json!({
                "seq":1,"route":"r-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "publicKeys":["MCowBQYDK2VwAyEAogxOCS9Dh_PMWnTzJ0ytn7l947A8HTLCfnAaK5LUYy8"]
            }),
        )
        .unwrap();
        db
    }

    fn ctx(db: &Connection) -> Ctx<'_> {
        Ctx {
            db,
            now: now(),
            url: "https://center.example/opa/v1/center",
            policy: &crate::TEST_POLICY,
            key: &[1; 32],
            model: None,
        }
    }

    fn names(c: &Ctx, a: &Auth, p: Value) -> Vec<String> {
        query(c, a, &p).unwrap()["items"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| row["name"].as_str().unwrap().to_owned())
            .collect()
    }

    #[test]
    fn permission_scopes_and_lease_expiry_are_checked_before_paging() {
        let db = setup();
        let mut c = ctx(&db);
        let owner = actor("sunlan", false);
        let other = actor("linyue", true);
        let admin = actor("admin", true);
        let cards = json!({"resource":"profile"});
        assert_eq!(names(&c, &owner, cards.clone()), ["A", "C", "Démo"]);
        assert_eq!(names(&c, &other, cards.clone()), ["C", "Démo"]);
        assert_eq!(names(&c, &admin, cards.clone()), ["A", "B", "C", "Démo"]);
        let mut check = cards.clone();
        check["filter"] = json!({"name":"C"});
        let outsider = query(&c, &other, &check).unwrap();
        let item = &outsider["items"][0];
        assert_eq!(item["displayName"], "咨询");
        assert!(!item.to_string().contains("孙岚"));
        assert!(item.get("route").unwrap().is_string());
        assert_eq!(item["keys"].as_array().unwrap().len(), 1);
        for key in [
            "enabled",
            "visible",
            "semanticOptIn",
            "unreachableHint",
            "availability",
            "revision",
            "owner_display",
            "display_name",
            "userRevision",
        ] {
            assert!(item.get(key).is_none(), "{key}");
        }
        let disabled = query(
            &c,
            &admin,
            &json!({"resource":"profile","filter":{"name":"B"}}),
        )
        .unwrap();
        assert_eq!(disabled["items"][0]["route"], Value::Null);
        assert!(disabled["items"][0].get("keys").is_none());
        assert_eq!(
            query(&c, &owner, &check).unwrap()["items"][0]["unreachableHint"],
            "值班电话"
        );
        let users = json!({"resource":"user","filter":{"username":"SUNLAN"}});
        assert_eq!(query(&c, &other, &users).unwrap(), json!({"items":[]}));
        assert_eq!(
            query(&c, &admin, &users).unwrap()["items"][0]["displayName"],
            "孙岚"
        );
        let agents = json!({"resource":"agent","filter":{"name":"work"}});
        assert_eq!(names(&c, &other, agents.clone()), ["work"]);
        db.execute("UPDATE profiles SET visible=0", []).unwrap();
        assert!(names(&c, &other, agents.clone()).is_empty());
        assert_eq!(names(&c, &owner, agents.clone()), ["work"]);
        c.now += 90001;
        assert!(names(&c, &owner, cards.clone()).is_empty());
        assert!(names(&c, &owner, agents.clone()).is_empty());
        assert_eq!(
            query(&c, &admin, &agents).unwrap()["items"][0]["route"],
            Value::Null
        );
        assert_eq!(names(&c, &actor("sunlan", true), cards).len(), 4);
    }

    #[test]
    fn exact_and_keyword_filters_do_not_require_a_model_or_leak_private_fields() {
        let db = setup();
        let c = ctx(&db);
        let other = actor("linyue", false);
        let find = |filter| {
            names(
                &c,
                &other,
                json!({"resource":"profile","text":" \t","filter":filter}),
            )
        };
        assert_eq!(find(json!({"name":"De\u{301}mo"})), ["Démo"]);
        for field in ["D", "démo"] {
            assert!(find(json!({"name":field})).is_empty());
        }
        assert_eq!(
            find(
                json!({"keyword":" 孙岚 ","description":"海淀","username":"SUNLAN","agent":"work"})
            ),
            ["C", "Démo"]
        );
        for term in [" RISK ", "风控", "信贷", "评估风险"] {
            assert_eq!(find(json!({"skills":term})), ["Démo"]);
        }
        for term in ["audio", "值班电话", "away", "work"] {
            assert!(find(json!({"keyword":term})).is_empty());
        }
        assert_eq!(
            query(&c, &other, &json!({"resource":"profile","text":"海淀"}))
                .unwrap_err()
                .code,
            "SEMANTIC_UNAVAILABLE"
        );
        for p in [
            json!({"resource":"profile","limit":0}),
            json!({"resource":"user","limit":101}),
            json!({"resource":"agent","text":"abc"}),
            json!({"resource":"user","filter":{}}),
            json!({"resource":"profile","filter":{"skills":["tag"]}}),
            json!({"resource":"profile","filter":{"keyword":" "}}),
            json!({"resource":"profile","filter":{"enabled":true}}),
            json!({"resource":"publicKey","filter":{"agent":"work","kid":"k"},"text":""}),
            json!({"resource":"publicKey","filter":{"agent":"work","kid":"k"},"limit":1}),
        ] {
            assert_eq!(
                query(&c, &other, &p).unwrap_err().code,
                "INVALID_PARAMS",
                "{p}"
            );
        }
    }

    #[test]
    fn cursors_follow_members_and_search_material_but_not_route_changes() {
        let db = setup();
        let c = ctx(&db);
        let other = actor("linyue", false);
        let mut p = json!({"resource":"profile","filter":{"keyword":"信贷"},"limit":1,"text":""});
        let first = query(&c, &other, &p).unwrap();
        assert_eq!(first["items"][0]["name"], "C");
        p["cursor"] = first["nextCursor"].clone();
        let reject =
            |a: &Auth, p: &Value| assert_eq!(query(&c, a, p).unwrap_err().code, "INVALID_CURSOR");
        reject(&actor("linyue", true), &p);
        let mut changed = actor("linyue", false);
        changed.permissions.clear();
        reject(&changed, &p);
        for (key, v) in [
            ("limit", json!(2)),
            ("filter", json!({"keyword":"海淀"})),
            ("cursor", json!("1.wrong")),
        ] {
            let mut q = p.clone();
            q[key] = v;
            reject(&other, &q);
        }
        db.execute(
            "UPDATE binding_sessions SET route='r-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',version=2",
            [],
        )
        .unwrap();
        let last = query(&c, &other, &p).unwrap();
        assert_eq!(last["items"][0]["name"], "Démo");
        assert_eq!(last["items"][0]["bindingVersion"], 2);
        assert!(last.get("nextCursor").is_none());
        db.execute(
            "UPDATE profiles SET description='信贷',revision='p5' WHERE name='C'",
            [],
        )
        .unwrap();
        reject(&other, &p);
        p.as_object_mut().unwrap().remove("cursor");
        let owner = actor("sunlan", false);
        let mut own = p.clone();
        own["cursor"] = query(&c, &owner, &p).unwrap()["nextCursor"].clone();
        p["cursor"] = query(&c, &other, &p).unwrap()["nextCursor"].clone();
        db.execute("UPDATE profiles SET visible=0 WHERE name='C'", [])
            .unwrap();
        reject(&other, &p);
        reject(&owner, &own);
    }

    #[test]
    fn semantic_mixed_search_is_immediate_and_cursor_binds_actual_scores() {
        let model = &semantic::Model::load(
            &Path::new(env!("CARGO_MANIFEST_DIR")).join("models/zh-static-v1"),
        )
        .unwrap();
        let db = setup();
        let c = Ctx {
            model: Some(model),
            ..ctx(&db)
        };
        let other = actor("linyue", false);
        let mut p = json!({"resource":"profile","filter":{"username":"SUNLAN"},"text":"负责北京海淀区信贷业务","limit":1});
        let first = query(&c, &other, &p).unwrap();
        assert_eq!(first["items"][0]["name"], "C");
        assert_eq!(semantic::index_batch(&db, model).unwrap(), 4);
        assert_eq!(query(&c, &other, &p).unwrap(), first);
        p["cursor"] = first["nextCursor"].clone();
        assert_eq!(names(&c, &other, p.clone()), ["Démo"]);
        // Hold all searchable fields and order constant while changing one score.
        let plan = Search::parse(&p).unwrap();
        let mut hits = plan.scan(&c, &other).unwrap();
        hits.sort_by(|a, b| a.key.cmp(&b.key));
        hits[1].score -= 1;
        assert_eq!(
            plan.page(&c, &other, &hits).unwrap_err().code,
            "INVALID_CURSOR"
        );
        p.as_object_mut().unwrap().remove("cursor");
        db.execute(
            "UPDATE profiles SET semantic=0, revision='p5' WHERE name='C'",
            [],
        )
        .unwrap();
        assert_eq!(names(&c, &other, p.clone()), ["Démo"]);
        p["text"] = json!("");
        assert_eq!(names(&c, &other, p), ["C"]);
    }
}
