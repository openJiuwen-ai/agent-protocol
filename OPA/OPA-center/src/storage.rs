//! One Center origin per SQLite file. Writers serialize using BEGIN IMMEDIATE.
//! Queries normally run on independent WAL snapshots.
use crate::policy::Policy;
use crate::{binding, catalog, config::Config, discovery::semantic::Model, query, Result, *};
use anyhow::{ensure, Context};
use rusqlite::{params, Connection, OpenFlags, OptionalExtension, TransactionBehavior};
use std::{
    fs,
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
    time::Duration,
};

pub fn schema(db: &Connection) -> Result<()> {
    db.execute_batch("
 CREATE TABLE IF NOT EXISTS users (
   username TEXT PRIMARY KEY, generation TEXT NOT NULL UNIQUE, password TEXT NOT NULL,
   display TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('admin','user')),
   enabled INTEGER NOT NULL DEFAULT 1, default_agent TEXT,
   permissions TEXT NOT NULL DEFAULT '[\"user.update\",\"profile.update\"]', revision TEXT NOT NULL
 );
 CREATE TABLE IF NOT EXISTS agents (
   name TEXT PRIMARY KEY,username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
   description TEXT NOT NULL,revision TEXT NOT NULL
 );
 CREATE UNIQUE INDEX IF NOT EXISTS one_agent_per_user ON agents(username);
 DROP INDEX IF EXISTS agents_by_user;
 CREATE TABLE IF NOT EXISTS profiles (
   name TEXT PRIMARY KEY,agent TEXT NOT NULL REFERENCES agents(name) ON DELETE CASCADE,
   display TEXT NOT NULL,description TEXT NOT NULL,skills TEXT NOT NULL,enabled INTEGER NOT NULL,
   visible INTEGER NOT NULL,semantic INTEGER NOT NULL,availability TEXT,hint TEXT,revision TEXT NOT NULL
 );
 CREATE INDEX IF NOT EXISTS profiles_by_agent ON profiles(agent);
 CREATE TABLE IF NOT EXISTS management (
   sid TEXT PRIMARY KEY,generation TEXT NOT NULL REFERENCES users(generation) ON DELETE CASCADE,
   expires INTEGER NOT NULL
 );
 CREATE INDEX IF NOT EXISTS management_by_generation ON management(generation);
 CREATE TABLE IF NOT EXISTS registry_meta (id INTEGER PRIMARY KEY CHECK(id=1),url TEXT NOT NULL);
 ")?;
    catalog::init(db)?;
    binding::init(db)?;
    query::init(db)?;
    Ok(())
}

// Called only with explicit --migrate and a consistent external backup.
// No legacy session, lease or key is an authenticated V3 binding.
fn migrate(db: &Connection) -> anyhow::Result<()> {
    let count = |sql: &str| db.query_row(sql, [], |r| r.get::<_, i64>(0));
    ensure!(
        count("SELECT count(DISTINCT org) FROM accounts")? == 1,
        "仅支持单组织旧库"
    );
    ensure!(
        count("SELECT count(*) FROM users")? == 0,
        "目标目录已有数据"
    );
    let mut rows = db.prepare(
        "SELECT a.username,a.password_hash,a.role,c.description,c.skills_json,
 c.semantic_opt_in,c.availability_state,c.unreachable_hint
 FROM accounts a JOIN agent_cards c USING(org,username)",
    )?;
    let mut it = rows.query([])?;
    while let Some(row) = it.next()? {
        let name = row.get::<_, String>(0)?;
        ensure!(username(&name)? == name, "旧账号格式不符");
        let agent = format!("{name}-defaultagent");
        agent_name(&agent).context("旧账号无法直接形成默认 Agent 名，请先明确映射")?;
        let password: String = row.get(1)?;
        ensure!(
            argon2::PasswordHash::new(&password).is_ok(),
            "旧密码摘要无法识别"
        );
        let role = if row.get::<_, String>(2)? == "admin" {
            "admin"
        } else {
            "user"
        };
        let desc: String = row.get(3)?;
        let skills: String = row.get(4)?;
        let opt_in: bool = row.get(5)?;
        let availability: Option<String> = row.get(6)?;
        let hint = row
            .get::<_, Option<String>>(7)?
            .filter(|s| !s.trim().is_empty());
        let card: Value = serde_json::from_str(&skills)?;
        catalog::validate_import(&card)?;
        ensure!(desc.is_empty() || !desc.trim().is_empty(), "旧职责为空白");
        db.execute("INSERT INTO users(username,generation,password,display,role,default_agent,revision) VALUES(?1,?2,?3,?1,?4,?5,?6)",
      params![name,new_id(),password,role,agent,new_id()])?;
        db.execute(
            "INSERT INTO agents VALUES(?1,?2,?1,?3)",
            params![agent, name, new_id()],
        )?;
        let searchable =
            opt_in && (!desc.is_empty() || card.as_array().is_some_and(|a| !a.is_empty()));
        db.execute(
            "INSERT INTO profiles VALUES(?1,?2,?1,?3,?4,1,1,?5,?6,?7,?8)",
            params![
                name,
                agent,
                desc,
                card.to_string(),
                searchable,
                availability,
                hint,
                new_id()
            ],
        )?;
    }
    drop(it);
    drop(rows);
    ensure!(
        count("SELECT count(*) FROM accounts")? == count("SELECT count(*) FROM users")?,
        "旧账号和名片数量不匹配"
    );
    db.execute_batch(
        "DROP TABLE IF EXISTS binding_retries; DROP TABLE IF EXISTS semantic_vectors;
   DROP TABLE IF EXISTS agent_bindings; DROP TABLE agent_cards; DROP TABLE accounts;",
    )?;
    Ok(())
}
fn connect(path: &Path, create: bool) -> rusqlite::Result<Connection> {
    let mut flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    if create {
        flags |= OpenFlags::SQLITE_OPEN_CREATE;
    }
    let db = Connection::open_with_flags(path, flags)?;
    db.busy_timeout(Duration::from_secs(5))?;
    db.execute_batch("PRAGMA foreign_keys=ON;")?;
    Ok(db)
}

// The policy and the directory are activated atomically. A failed switch must
// leave both the effective policy and all existing grants untouched.
fn activate_policy(db: &Connection, cfg: &Config, new: bool) -> anyhow::Result<Policy> {
    db.execute_batch(
        "CREATE TABLE IF NOT EXISTS center_policy(
        id INTEGER PRIMARY KEY CHECK(id=1), format INTEGER NOT NULL, effective TEXT NOT NULL
    )",
    )?;
    let row: Option<(i64, String)> = db
        .query_row(
            "SELECT format,effective FROM center_policy WHERE id=1",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    let mut previous = match row {
        Some((2, raw)) => Some(serde_json::from_str::<Policy>(&raw)?),
        Some((1, raw)) => {
            // Discard only the former per-account limit from persisted policies.
            let mut saved: Value = serde_json::from_str(&raw)?;
            saved
                .as_object_mut()
                .context("权限记录格式错误")?
                .remove("maxAgentsPerUser")
                .context("旧版权限记录不完整")?;
            Some(serde_json::from_value::<Policy>(saved)?)
        }
        Some(_) => anyhow::bail!("不支持该库的权限格式"),
        None => None,
    };
    let old = !new && previous.is_none();
    ensure!(
        cfg.permission_mode.is_none() || (old && cfg.permission.is_none()),
        "permissionMode 仅适用于首次迁移，且不能与 permission 并存"
    );
    if old {
        let personal = match cfg.permission_mode.as_deref() {
            Some("personal") => true,
            None | Some("enterprise") => false,
            _ => anyhow::bail!("未知旧版 permissionMode"),
        };
        let mut prior = Policy::legacy();
        if personal {
            prior.preset = "open".into();
            prior.self_registration = true;
            prior
                .default_user_permissions
                .clone_from(&prior.allowed_user_permissions);
        } else {
            ensure!(
                cfg.permission.as_ref().and_then(|p| p.preset.as_deref()) != Some("open"),
                "旧企业或无标记库须先完成监管模式迁移"
            );
        }
        previous = Some(prior);
        // Previous profile.update included both switches. Migrate exactly once.
        let mut stmt = db.prepare("SELECT generation,permissions FROM users")?;
        let entries = stmt
            .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        for (generation, raw) in entries {
            let mut rights: Vec<String> = serde_json::from_str(&raw)?;
            if rights.iter().any(|s| s == "profile.update") {
                for action in ["profile.setEnabled", "profile.setVisibility"] {
                    if !rights.iter().any(|s| s == action) {
                        rights.push(action.into());
                    }
                }
                db.execute(
                    "UPDATE users SET permissions=?,revision=? WHERE generation=?",
                    params![serde_json::to_string(&rights)?, new_id(), generation],
                )?;
            }
        }
        // Old credentials are bound to the previous signing audience and path.
        db.execute(
            "UPDATE binding_grants SET valid_to=?1 WHERE valid_to>?1",
            [now()],
        )?;
        db.execute_batch("DELETE FROM binding_sessions; DELETE FROM management;")?;
        let former = cfg
            .public_url
            .strip_suffix("/opa/v1/center")
            .context("中心路径")?
            .to_owned()
            + "/opa/v1/registry";
        db.execute(
            "UPDATE registry_meta SET url=?1 WHERE url=?2",
            params![cfg.public_url, former],
        )?;
    }
    let policy = Policy::resolve(cfg.permission.as_ref(), previous.as_ref())?;
    let mut stmt = db.prepare("SELECT username,permissions FROM users")?;
    let mut rows = stmt.query([])?;
    while let Some(row) = rows.next()? {
        let user: String = row.get(0)?;
        let stored: String = row.get(1)?;
        let rights: Vec<String> = serde_json::from_str(&stored)?;
        policy
            .validate_user_permissions(&rights)
            .with_context(|| format!("账号 {user} 已保存的本人权限与策略不兼容"))?;
    }
    db.execute(
        "INSERT INTO center_policy VALUES(1,2,?) ON CONFLICT(id)
        DO UPDATE SET format=excluded.format,effective=excluded.effective",
        [serde_json::to_string(&policy)?],
    )?;
    Ok(policy)
}

pub struct Center {
    pub policy: Policy,
    pub url: String,
    key: [u8; 32],
    path: PathBuf,
    pool: Mutex<Vec<Connection>>,
    pub model: Option<Model>,
    pub(crate) slots: Arc<tokio::sync::Semaphore>,
    pub(crate) logins: Arc<tokio::sync::Semaphore>,
}
impl Center {
    pub fn open(cfg: &Config, upgrade: bool) -> anyhow::Result<Arc<Self>> {
        let key = fs::read(&cfg.discovery.cursor_key_file)
            .context("读取 cursorKeyFile")?
            .try_into()
            .map_err(|_| anyhow::anyhow!("cursorKeyFile 需要 32 字节随机密钥"))?;
        if let Some(dir) = cfg.database.parent() {
            fs::create_dir_all(dir)?;
        }
        let mut db = connect(&cfg.database, !upgrade)?;
        db.execute_batch("PRAGMA journal_mode=WAL;")?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let has = |name: &str| {
            tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?)",
                [name],
                |r| r.get::<_, bool>(0),
            )
        };
        let legacy = has("accounts")?;
        ensure!(!legacy || upgrade, "请备份旧库，再显式执行 --migrate");
        ensure!(!upgrade || legacy, "--migrate 仅适用于旧库");
        let new = tx.query_row(
            "SELECT count(*) FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'",
            [],
            |r| r.get::<_, i64>(0),
        )? == 0;
        ensure!(new || legacy || has("registry_meta")?, "无法识别数据库");
        if has("agents")? {
            let conflict = tx
                .query_row(
                    "SELECT username FROM agents GROUP BY username HAVING count(*)>1 LIMIT 1",
                    [],
                    |r| r.get::<_, String>(0),
                )
                .optional()?;
            if let Some(user) = conflict {
                anyhow::bail!("账号 {user} 有多个助手，请在升级前处理");
            }
        }
        schema(&tx)?;
        if legacy {
            migrate(&tx)?;
        }
        if new {
            let b = cfg.bootstrap.as_ref().context("空库需要 bootstrap")?;
            let name = username(&b.username)?;
            let secret =
                fs::read_to_string(&b.password_file).context("读取 bootstrap.passwordFile")?;
            let hash = password_hash(secret.trim_end_matches(['\r', '\n']))?;
            tx.execute("INSERT INTO users(username,generation,password,display,role,permissions,revision) VALUES(?1,?2,?3,?1,'admin','[]',?4)",params![name,new_id(),hash,new_id()])?;
        }
        if new || legacy {
            tx.execute("INSERT INTO registry_meta VALUES(1,?)", [&cfg.public_url])?;
        }
        let policy = activate_policy(&tx, cfg, new)?;
        ensure!(
            tx.query_row("SELECT url FROM registry_meta WHERE id=1", [], |r| r
                .get::<_, String>(0))?
                == cfg.public_url,
            "数据库归属与 publicUrl 不一致"
        );
        ensure!(
            tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM users WHERE enabled AND role='admin')",
                [],
                |r| r.get::<_, bool>(0)
            )?,
            "没有启用的管理员"
        );
        tx.commit()?;
        let model = Model::load(&cfg.discovery.model_dir);
        if model.is_none() {
            eprintln!("语义模型不可用，仍可使用 filter 查询");
        }
        Ok(Arc::new(Self {
            policy,
            url: cfg.public_url.clone(),
            path: cfg.database.clone(),
            key,
            model,
            pool: Mutex::new(vec![db]),
            slots: Arc::new(tokio::sync::Semaphore::new(16)),
            logins: Arc::new(tokio::sync::Semaphore::new(2)),
        }))
    }
    pub(crate) fn ctx<'a>(&'a self, db: &'a Connection) -> Ctx<'a> {
        Ctx {
            db,
            now: now(),
            key: &self.key,
            url: &self.url,
            policy: &self.policy,
            model: self.model.as_ref(),
        }
    }
    pub(crate) fn run<T>(&self, f: impl FnOnce(&mut Connection) -> Result<T>) -> Result<T> {
        let db = self
            .pool
            .lock()
            .map_err(|_| Error::new("INTERNAL_ERROR"))?
            .pop();
        let mut db = match db {
            Some(c) => c,
            None => connect(&self.path, false)?,
        };
        let result = f(&mut db);
        if db.is_autocommit() {
            self.pool
                .lock()
                .map_err(|_| Error::new("INTERNAL_ERROR"))?
                .push(db);
        }
        result
    }
    pub fn maintain(self: Arc<Self>) {
        std::thread::spawn(move || {
            let mut purge_after = 0;
            loop {
                let result = self.run(|db| {
                    if now() >= purge_after {
                        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
                        tx.execute("DELETE FROM management WHERE expires<=?", [now()])?;
                        binding::purge(&self.ctx(&tx))?;
                        tx.commit()?;
                        purge_after = now() + 30_000;
                    }
                    match &self.model {
                        Some(model) => discovery::semantic::index_batch(db, model),
                        None => Ok(0),
                    }
                });
                match result {
                    Ok(0) => std::thread::sleep(Duration::from_secs(1)),
                    Ok(_) => std::thread::yield_now(),
                    Err(e) => {
                        eprintln!("center maintenance: {e}");
                        std::thread::sleep(Duration::from_secs(3));
                    }
                }
            }
        });
    }
}
