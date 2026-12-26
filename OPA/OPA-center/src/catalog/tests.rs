use super::*;
use crate::policy::Policy;

fn setup() -> Connection {
    let db = Connection::open_in_memory().unwrap();
    db.execute_batch("PRAGMA foreign_keys=ON").unwrap();
    crate::storage::schema(&db).unwrap();
    db.execute_batch(
        "
        INSERT INTO users(username,generation,password,display,role,revision) VALUES
            ('admin','admin-1','','Admin','admin','a0'),('sun','sun-1','','Sun','user','u0');
        INSERT INTO management VALUES('admin','admin-1',999999), ('sun','sun-1',999999);
    ",
    )
    .unwrap();
    db
}

fn ctx(db: &Connection) -> Ctx<'_> {
    Ctx {
        db,
        key: &[0; 32],
        now: 1000,
        url: "https://example.org/opa/v1/center",
        policy: &crate::TEST_POLICY,
        model: None,
    }
}

// Match the transaction boundary of the RPC dispatcher, including business
// refusals that intentionally commit a receipt and nothing else.
fn call(db: &Connection, sid: &str, method: &str, id: Value, p: Value) -> Result<Value> {
    call_with(db, &crate::TEST_POLICY, sid, method, id, p)
}

fn call_with(
    db: &Connection,
    policy: &Policy,
    sid: &str,
    method: &str,
    id: Value,
    p: Value,
) -> Result<Value> {
    let tx = db.unchecked_transaction()?;
    let auth = tx.query_row(
        "SELECT username,generation,role,permissions FROM management JOIN users USING(generation) WHERE sid=?",
        [sid], |r| Ok(Auth {
            username:r.get(0)?, generation:r.get(1)?, admin:r.get::<_,String>(2)?=="admin",
            management:true, sid:sid.into(), permissions:serde_json::from_str(&r.get::<_,String>(3)?).unwrap(),
        })
    )?;
    let result = write(&Ctx { policy, ..ctx(&tx) }, &auth, method, &id, &p);
    if result.as_ref().map_or_else(|e| e.commit, |_| true) {
        tx.commit()?;
    }
    result
}

fn admin(db: &Connection, method: &str, p: Value) -> Result<Value> {
    call(db, "admin", method, json!(new_id()), p)
}

fn rev(db: &Connection, resource: &str, key: &str) -> String {
    lookup(db, resource, key).unwrap().unwrap().revision
}

fn agent(db: &Connection, name: &str) -> Value {
    admin(
        db,
        "Create",
        json!({"resource":"agent","data":{
            "name":name,"username":"SUN","userRevision":"sun-1"
        }}),
    )
    .unwrap()
}

fn profile(name: &str) -> Value {
    json!({"resource":"profile","data":{"name":name,"agent":"work","description":"风控"}})
}

#[test]
fn nested_failure_releases_reserved_names_but_retains_receipt() {
    let db = setup();
    agent(&db, "work");
    admin(&db, "Create", profile("风控")).unwrap();
    let mut request = json!({"resource":"user","data":{"username":"Bob","password":"temp",
        "agent":{"name":"bob-main","profile":{"name":"风控"}}}});
    let create = |id: Value, p: Value| call(&db, "admin", "Create", id, p);
    assert_eq!(
        create(json!(1), request.clone()).unwrap_err().code,
        "ALREADY_EXISTS"
    );
    assert!(lookup(&db, "user", "bob").unwrap().is_none());
    assert!(lookup(&db, "agent", "bob-main").unwrap().is_none());
    request["data"]["agent"]["profile"]["name"] = json!("Cafe\u{301}");
    assert_eq!(
        create(json!(1), request.clone()).unwrap_err().code,
        "IDEMPOTENCY_CONFLICT"
    );
    let created = create(json!("1"), request.clone()).unwrap();
    assert_eq!(created["username"], "bob");
    let initial: (bool, bool, String) = db
        .query_row(
            "SELECT enabled,semantic,display FROM profiles WHERE name='Café'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .unwrap();
    assert_eq!(initial, (true, false, "Café".to_owned()));
    let mut altered = request.clone();
    altered["data"]["password"] = json!("changed");
    assert_eq!(
        create(json!("1"), altered).unwrap_err().code,
        "IDEMPOTENCY_CONFLICT"
    );

    let updated = admin(
        &db,
        "Update",
        json!({"resource":"user","filter":{"username":"bob"},
        "revision":created["revision"],"patch":{"displayName":"Bob"}}),
    )
    .unwrap();
    assert_eq!(create(json!("1"), request.clone()).unwrap(), created);
    admin(
        &db,
        "Delete",
        json!({"resource":"user","filter":{"username":"bob"},
        "revision":updated["revision"],"cascade":true}),
    )
    .unwrap();
    assert_eq!(
        create(json!("1"), request.clone()).unwrap_err().code,
        "REVISION_CONFLICT"
    );
    assert_eq!(
        create(json!(2), request.clone()).unwrap_err().code,
        "ALREADY_EXISTS"
    );
    create(
        json!(3),
        json!({"resource":"user","data":{"username":"bob","password":"other"}}),
    )
    .unwrap();
    assert_eq!(
        create(json!("1"), request).unwrap_err().code,
        "REVISION_CONFLICT"
    );
    assert_eq!(
        create(
            json!(4),
            json!({"resource":"agent",
        "data":{"username":"bob","userRevision":created["userRevision"],"name":"late"}})
        )
        .unwrap_err()
        .code,
        "REVISION_CONFLICT"
    );
}

#[test]
fn card_mutations_touch_only_ancestors_and_merge_semantic_state() {
    let db = setup();
    db.execute(
        "UPDATE users SET permissions=? WHERE username='sun'",
        [json!([
            "profile.update",
            "profile.setEnabled",
            "profile.setVisibility"
        ])
        .to_string()],
    )
    .unwrap();
    agent(&db, "work");
    let p = admin(&db, "Create", profile("first")).unwrap();
    let sibling = admin(&db, "Create", profile("second")).unwrap();
    let user_rev = rev(&db, "user", "sun");
    let agent_rev = rev(&db, "agent", "work");
    let patch = |revision: &Value, data: Value| {
        call(
            &db,
            "sun",
            "Update",
            json!(1),
            json!({
                "resource":"profile","filter":{"name":"first"},"revision":revision,"patch":data
            }),
        )
    };
    let skill = json!({"id":"risk","name":"风控","description":"","tags":[]});
    for invalid in [
        json!({"skills":[skill,skill],"enabled":true}),
        json!({"displayName":"   "}),
        json!({"display_name":"legacy"}),
        json!({"description":"","semanticOptIn":true}),
        json!({"route":"not-a-patch"}),
        json!({"availability":"unknown"}),
        json!({"unreachableHint":""}),
        json!({"visible":null}),
        json!({}),
    ] {
        assert_eq!(
            patch(&p["revision"], invalid).unwrap_err().code,
            "INVALID_PARAMS"
        );
    }
    assert_eq!(user_rev, rev(&db, "user", "sun"));
    let edited = patch(&p["revision"],json!({"enabled":true,"visible":false,
        "skills":[skill],"description":"","displayName":"", "availability":"away","unreachableHint":"busy"})).unwrap();
    assert_ne!(user_rev, rev(&db, "user", "sun"));
    assert_ne!(agent_rev, rev(&db, "agent", "work"));
    assert_eq!(sibling["revision"], rev(&db, "profile", "second"));
    assert_eq!(
        admin(
            &db,
            "Delete",
            json!({"resource":"user","filter":{"username":"sun"},
        "revision":user_rev,"cascade":true})
        )
        .unwrap_err()
        .code,
        "REVISION_CONFLICT"
    );
    let card = || {
        db.query_row(
        "SELECT enabled AND NOT visible AND semantic AND display='first' AND availability='away'
             AND hint='busy' FROM profiles WHERE name='first'",[],|r| r.get::<_,bool>(0)
    ).unwrap()
    };
    assert!(card());
    let cleared = patch(
        &edited["revision"],
        json!({"skills":[],"availability":null,"unreachableHint":null}),
    )
    .unwrap();
    patch(&cleared["revision"], json!({"description":"恢复职责"})).unwrap();
    assert!(db
        .query_row(
            "SELECT NOT semantic AND availability IS NULL AND hint IS NULL
        FROM profiles WHERE name='first'",
            [],
            |r| r.get::<_, bool>(0)
        )
        .unwrap());
}

#[test]
fn revoke_prevents_replay_and_regrant_does_not_reverse_a_refusal() {
    let db = setup();
    agent(&db, "work");
    let grant = |permissions: Value| {
        admin(
            &db,
            "Update",
            json!({
                "resource":"user","filter":{"username":"sun"},"revision":rev(&db,"user","sun"),
                "patch":{"permissions":permissions}
            }),
        )
    };
    let create = |id: i64, name: &str| call(&db, "sun", "Create", json!(id), profile(name));
    assert_eq!(
        grant(json!(["profile.create", "profile.create"]))
            .unwrap_err()
            .code,
        "INVALID_PARAMS"
    );
    assert_eq!(create(1, "a").unwrap_err().code, "FORBIDDEN");
    grant(json!(["profile.create", "user.update"])).unwrap();
    assert_eq!(create(1, "a").unwrap_err().code, "FORBIDDEN");
    let saved = create(2, "a").unwrap();
    assert!(!db
        .query_row("SELECT enabled FROM profiles WHERE name='a'", [], |r| r
            .get::<_, bool>(0))
        .unwrap());
    assert_eq!(call(&db,"sun","Update",json!(3),json!({
        "resource":"profile","filter":{"name":"a"},"revision":saved["revision"],"patch":{"enabled":true}
    })).unwrap_err().code,"FORBIDDEN");
    assert_eq!(
        call(
            &db,
            "sun",
            "Update",
            json!(4),
            json!({
                "resource":"user","filter":{"username":"sun"},"revision":rev(&db,"user","sun"),
                "patch":{"role":"admin","displayName":"override"}
            })
        )
        .unwrap_err()
        .code,
        "FORBIDDEN"
    );
    grant(json!([])).unwrap();
    assert_eq!(create(2, "a").unwrap_err().code, "FORBIDDEN");
    assert_eq!(create(3, "b").unwrap_err().code, "FORBIDDEN");
}

#[test]
fn deleting_the_only_agent_clears_the_default_and_never_recycles_names() {
    let db = setup();
    agent(&db, "work");
    admin(&db, "Create", profile("分析")).unwrap();
    let mut request =
        json!({"resource":"agent","filter":{"name":"work"},"revision":rev(&db,"agent","work")});
    assert_eq!(
        admin(&db, "Delete", request.clone()).unwrap_err().code,
        "HAS_CHILDREN"
    );
    request["cascade"] = json!(true);
    admin(&db, "Delete", request).unwrap();
    assert!(lookup(&db, "profile", "分析").unwrap().is_none());
    assert_eq!(
        binding::login(&ctx(&db), "sun", "sun-1", &json!({}), "pending", 999999)
            .unwrap_err()
            .code,
        "NO_DEFAULT"
    );
    agent(&db, "lab");
    let mut again = profile("分析");
    again["data"]["agent"] = json!("lab");
    assert_eq!(
        admin(&db, "Create", again).unwrap_err().code,
        "ALREADY_EXISTS"
    );
    admin(
        &db,
        "Delete",
        json!({"resource":"agent","filter":{"name":"lab"},"revision":rev(&db,"agent","lab")}),
    )
    .unwrap();
    let default: Option<String> = db
        .query_row(
            "SELECT default_agent FROM users WHERE username='sun'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(default, None);
}

#[test]
fn last_admin_and_session_revocation() {
    let db = setup();
    db.execute(
        "UPDATE users SET password=? WHERE username='admin'",
        [password_hash("current").unwrap()],
    )
    .unwrap();
    for patch in [json!({"role":"user"}), json!({"enabled":false})] {
        let mut p = json!({"resource":"user","filter":{"username":"admin"},
            "revision":"a0","patch":patch});
        if patch.get("enabled").is_some() {
            p["currentPassword"] = json!("current");
        }
        assert_eq!(admin(&db, "Update", p).unwrap_err().code, "INVALID_STATE");
    }
    assert_eq!(
        admin(
            &db,
            "Delete",
            json!({"resource":"user","filter":{"username":"admin"},
        "revision":"a0","cascade":true,"currentPassword":"current"})
        )
        .unwrap_err()
        .code,
        "INVALID_STATE"
    );
    agent(&db, "work");
    binding::login(&ctx(&db), "sun", "sun-1", &json!({}), "pending", 999999).unwrap();
    call(&db, "sun", "Create", json!(2), profile("deny")).unwrap_err();
    admin(
        &db,
        "Update",
        json!({"resource":"user","filter":{"username":"sun"},
        "revision":rev(&db,"user","sun"),"patch":{"enabled":false}}),
    )
    .unwrap();
    let purged: bool = db
        .query_row(
            "SELECT NOT EXISTS(SELECT 1 FROM management WHERE sid='sun')
            AND NOT EXISTS(SELECT 1 FROM create_receipts WHERE sid='sun')
            AND NOT EXISTS(SELECT 1 FROM binding_sessions WHERE generation='sun-1')",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert!(purged);
}

fn registration() -> Value {
    json!({"resource":"user", "data":{"username":"Lee","password":"original",
        "agent":{"name":"lee-main","profile":{"name":"Café","displayName":"李老师"}}}})
}

fn anonymous(db: &Connection, policy: &Policy, p: &Value) -> Result<Value> {
    let tx = db.unchecked_transaction()?;
    let result = register(&Ctx { policy, ..ctx(&tx) }, p)?;
    tx.commit()?;
    Ok(result)
}

fn configured(s: &str) -> Policy {
    Policy::resolve(Some(&serde_yaml::from_str(s).unwrap()), None).unwrap()
}

#[test]
fn anonymous_and_managed_create_share_constraints_but_not_initialization_rights() {
    let db = setup();
    let open = Policy::resolve(None, None).unwrap();
    let request = registration();
    let signup = |p: &Value| anonymous(&db, &open, p);
    assert_eq!(
        anonymous(&db, &configured("preset: regulated"), &request)
            .unwrap_err()
            .code,
        "FORBIDDEN"
    );
    for (path, value) in [
        ("/data/permissions", json!([])),
        ("/data/role", json!("admin")),
        ("/data/agent", json!({"name":"lee-main"})),
        ("/data/agent", json!([])),
        ("/data/agent/username", json!("lee")),
        ("/data/agent/profile/agent", json!("lee-main")),
        ("/data/agent/profile/enabled", json!(true)),
        ("/data/agent/profile/display_name", json!("Lee")),
    ] {
        let mut bad = request.clone();
        let (parent, field) = path.rsplit_once('/').unwrap();
        bad.pointer_mut(parent).unwrap()[field] = value;
        assert_eq!(signup(&bad).unwrap_err().code, "INVALID_PARAMS", "{path}");
    }
    let created = signup(&request).unwrap();
    assert_eq!(created["username"], "lee");
    assert_eq!(created.as_object().unwrap().len(), 3);
    assert_eq!(signup(&request).unwrap_err().code, "ALREADY_EXISTS");
    let stored: String = db
        .query_row(
            "SELECT u.permissions FROM users u JOIN agents a ON a.username=u.username
         JOIN profiles p ON p.agent=a.name WHERE u.username='lee' AND u.role='user' AND u.enabled
         AND a.name=u.default_agent AND p.enabled AND p.visible AND p.display='李老师'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(
        serde_json::from_str::<Vec<String>>(&stored).unwrap(),
        open.default_user_permissions
    );
    let mut collision = request.clone();
    collision["data"]["username"] = json!("next");
    collision["data"]["agent"]["name"] = json!("next-main");
    collision["data"]["agent"]["profile"]["name"] = json!("Cafe\u{301}");
    assert_eq!(signup(&collision).unwrap_err().code, "ALREADY_EXISTS");
    assert!(lookup(&db, "user", "next").unwrap().is_none());
    assert!(lookup(&db, "agent", "next-main").unwrap().is_none());
    collision["data"]["agent"]["profile"]["name"] = json!("next-card");
    let reduced = configured(
        "defaultUserPermissions: []\nadminPermissions: [user.create, agent.create, profile.create]",
    );
    assert_eq!(
        call_with(
            &db,
            &reduced,
            "admin",
            "Create",
            json!(1),
            collision.clone()
        )
        .unwrap_err()
        .code,
        "FORBIDDEN"
    );
    assert_eq!(
        call_with(&db, &open, "sun", "Create", json!(2), collision.clone())
            .unwrap_err()
            .code,
        "FORBIDDEN"
    );
    anonymous(&db, &reduced, &collision).unwrap();
}

#[test]
fn limit_applies_to_owner_and_admin_but_neither_retries_nor_extra_cards() {
    let db = setup();
    let open = Policy::resolve(None, None).unwrap();
    db.execute(
        "UPDATE users SET permissions=? WHERE username='sun'",
        [serde_json::to_string(&open.default_user_permissions).unwrap()],
    )
    .unwrap();
    let create = |who, id, name| {
        call_with(
            &db,
            &open,
            who,
            "Create",
            json!(id),
            json!({"resource":"agent","data":{"username":"sun","userRevision":"sun-1","name":name}}),
        )
    };
    let work = create("sun", 1, "work").unwrap();
    assert_eq!(create("sun", 1, "work").unwrap(), work);
    for sid in ["admin", "sun"] {
        assert_eq!(create(sid, 2, "extra").unwrap_err().code, "FORBIDDEN");
    }
    for name in ["one", "two"] {
        call_with(&db, &open, "sun", "Create", json!(name), profile(name)).unwrap();
    }
    assert_eq!(
        db.query_row(
            "SELECT count(*) FROM profiles WHERE NOT enabled AND NOT visible",
            [],
            |r| r.get::<_, i64>(0)
        )
        .unwrap(),
        2
    );
    let mut restricted = open.clone();
    restricted
        .admin_permissions
        .retain(|s| s != "profile.delete");
    restricted
        .default_user_permissions
        .retain(|s| s != "profile.delete");
    let delete = json!({"resource":"agent","filter":{"name":"work"},"revision":rev(&db,"agent","work"),"cascade":true});
    assert_eq!(
        call_with(
            &db,
            &restricted,
            "admin",
            "Delete",
            json!(3),
            delete.clone()
        )
        .unwrap_err()
        .code,
        "FORBIDDEN"
    );
    db.execute(
        "UPDATE users SET permissions=? WHERE username='sun'",
        [json!(["agent.delete", "user.delete"]).to_string()],
    )
    .unwrap();
    assert_eq!(
        call_with(&db, &open, "sun", "Delete", json!(4), delete.clone())
            .unwrap_err()
            .code,
        "FORBIDDEN"
    );
    assert_eq!(
        call_with(
            &db,
            &open,
            "sun",
            "Delete",
            json!(5),
            json!({"resource":"user",
        "filter":{"username":"sun"},"revision":"stale","currentPassword":"wrong","cascade":true})
        )
        .unwrap_err()
        .code,
        "FORBIDDEN"
    );
    db.execute(
        "UPDATE users SET permissions=? WHERE username='sun'",
        [serde_json::to_string(&open.default_user_permissions).unwrap()],
    )
    .unwrap();
    call_with(&db, &open, "sun", "Delete", json!(6), delete).unwrap();
    assert_eq!(
        create("sun", 1, "work").unwrap_err().code,
        "REVISION_CONFLICT"
    );
    assert_eq!(create("admin", 2, "extra").unwrap_err().code, "FORBIDDEN");
    create("admin", 3, "extra").unwrap();
    assert_eq!(
        db.query_row(
            "SELECT default_agent FROM users WHERE username='sun'",
            [],
            |r| r.get::<_, String>(0)
        )
        .unwrap(),
        "extra"
    );
}

#[test]
fn regulated_card_fields_are_independent_and_replay_rechecks_visibility() {
    let db = setup();
    let policy = configured("preset: regulated");
    agent(&db, "work");
    let grant = |actions: Value| {
        call_with(
            &db,
            &policy,
            "admin",
            "Update",
            json!(0),
            json!({"resource":"user","filter":{"username":"sun"},
            "revision":rev(&db,"user","sun"),"patch":{"permissions":actions}}),
        )
    };
    for action in [
        "user.delete",
        "user.disable",
        "user.resetPassword",
        "user.setDefaultAgent",
        "publicKey.revoke",
    ] {
        assert_eq!(
            grant(json!(["profile.create", action])).unwrap_err().code,
            "FORBIDDEN"
        );
    }
    grant(json!(["profile.create"])).unwrap();
    let mut p = profile("new");
    p["data"]["visible"] = json!(false);
    let create = |id| call_with(&db, &policy, "sun", "Create", json!(id), p.clone());
    assert_eq!(create(1).unwrap_err().code, "FORBIDDEN");
    grant(json!(["profile.create", "profile.setVisibility"])).unwrap();
    let made = create(2).unwrap();
    grant(json!(["profile.create", "profile.setEnabled"])).unwrap();
    assert_eq!(create(2).unwrap_err().code, "FORBIDDEN");
    let patch = |data| {
        call_with(
            &db,
            &policy,
            "sun",
            "Update",
            json!(0),
            json!({"resource":"profile",
        "filter":{"name":"new"},"revision":made["revision"],"patch":data}),
        )
    };
    assert_eq!(
        patch(json!({"description":"changed","enabled":true}))
            .unwrap_err()
            .code,
        "FORBIDDEN"
    );
    assert_eq!(
        patch(json!({"visible":false})).unwrap_err().code,
        "FORBIDDEN"
    );
    patch(json!({"enabled":true})).unwrap();
    assert!(db
        .query_row(
            "SELECT enabled AND NOT visible AND description='风控' FROM profiles WHERE name='new'",
            [],
            |r| r.get::<_, bool>(0)
        )
        .unwrap());
}

#[test]
fn only_sensitive_self_writes_require_the_current_password() {
    let db = setup();
    let open = Policy::resolve(None, None).unwrap();
    let user = anonymous(&db, &open, &registration()).unwrap();
    db.execute(
        "INSERT INTO management VALUES('lee',?,999999)",
        [user["userRevision"].as_str().unwrap()],
    )
    .unwrap();
    let change = |sid, p| call_with(&db, &open, sid, "Update", json!(0), p);
    let mut p = json!({"resource":"user","filter":{"username":"LEE"},"revision":user["revision"],"patch":{"password":"changed"}});
    assert_eq!(change("lee", p.clone()).unwrap_err().code, "INVALID_PARAMS");
    p["currentPassword"] = json!("wrong");
    assert_eq!(change("lee", p.clone()).unwrap_err().code, "FORBIDDEN");
    assert_eq!(
        change("admin", p.clone()).unwrap_err().code,
        "INVALID_PARAMS"
    );
    p["currentPassword"] = json!("original");
    p["patch"] = json!({"enabled":true});
    assert_eq!(change("lee", p.clone()).unwrap_err().code, "FORBIDDEN");
    p["patch"] = json!({"displayName":"changed"});
    assert_eq!(change("lee", p.clone()).unwrap_err().code, "INVALID_PARAMS");
    p["patch"] = json!({"password":"changed"});
    let result = change("lee", p).unwrap();
    assert_eq!(result["userRevision"], user["userRevision"]);
    assert!(db
        .query_row(
            "SELECT NOT EXISTS(SELECT 1 FROM management WHERE sid='lee')",
            [],
            |r| r.get::<_, bool>(0)
        )
        .unwrap());
    db.execute(
        "INSERT INTO management VALUES('lee',?,999999)",
        [user["userRevision"].as_str().unwrap()],
    )
    .unwrap();
    let mut request = json!({"resource":"user","filter":{"username":"lee"},"revision":result["revision"],"currentPassword":"changed"});
    assert_eq!(
        call_with(&db, &open, "lee", "Delete", json!(0), request.clone())
            .unwrap_err()
            .code,
        "HAS_CHILDREN"
    );
    request["cascade"] = json!(true);
    call_with(&db, &open, "lee", "Delete", json!(0), request).unwrap();
    assert!(lookup(&db, "user", "lee").unwrap().is_none());
    assert!(lookup(&db, "agent", "lee-main").unwrap().is_none());
    assert!(lookup(&db, "profile", "Café").unwrap().is_none());
}
