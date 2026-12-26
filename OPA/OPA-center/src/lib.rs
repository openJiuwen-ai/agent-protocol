pub mod binding;
pub mod catalog;
pub mod config;
pub mod discovery {
    pub mod semantic;
}
mod http;
pub mod policy;
pub mod query;
mod rpc;
pub mod storage;
pub use http::{router, TlsServerName};
pub use storage::Center;

use argon2::{password_hash::SaltString, Argon2, PasswordHasher};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD as B64, Engine};
use hmac::{Hmac, Mac};
use serde_json::Value;
use sha2::{Digest, Sha256};
use unicode_normalization::UnicodeNormalization;

pub type Result<T> = std::result::Result<T, Error>;
#[derive(Debug)]
pub struct Error {
    pub code: &'static str,
    pub commit: bool,
}
impl Error {
    pub fn new(code: &'static str) -> Self {
        Self {
            code,
            commit: false,
        }
    }
    pub fn detail(&self) -> (i32, &'static str) {
        match self.code {
            "INVALID_PARAMS" => (-32602, "请检查参数名称、格式和取值"),
            "UNAUTHENTICATED" => (-32001, "账号密码无效或会话已失效"),
            "FORBIDDEN" => (-32003, "没有执行此操作的权限"),
            "NO_DEFAULT" => (-32004, "尚未设置默认 Agent"),
            "NOT_FOUND" => (-32004, "写入目标不存在"),
            "REVISION_CONFLICT" => (-32009, "资料已变化，请重新读取并核对"),
            "ALREADY_EXISTS" => (-32009, "名称已占用"),
            "HAS_CHILDREN" => (-32009, "请先处理下级对象"),
            "INVALID_STATE" => (-32009, "当前状态不允许此操作"),
            "IDEMPOTENCY_CONFLICT" => (-32010, "同一请求编号的内容不一致"),
            "BINDING_REPLACED" => (-32010, "原会话已无可续租的 Agent"),
            "LEASE_EXPIRED" => (-32010, "租约已过期，请重新发布地址"),
            "INVALID_SEQUENCE" => (-32010, "序号不连续或已过期"),
            "INVALID_CURSOR" => (-32012, "游标已失效"),
            "SEMANTIC_UNAVAILABLE" => (-32013, "语义检索暂不可用"),
            _ => (-32603, "组织中心暂时无法完成请求"),
        }
    }
}
impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.code)
    }
}
impl std::error::Error for Error {}
impl From<rusqlite::Error> for Error {
    fn from(e: rusqlite::Error) -> Self {
        eprintln!("center storage error: {:?}", e.sqlite_error_code());
        Self::new("INTERNAL_ERROR")
    }
}
impl From<serde_json::Error> for Error {
    fn from(_: serde_json::Error) -> Self {
        Self::new("INTERNAL_ERROR")
    }
}
pub fn invalid() -> Error {
    Error::new("INVALID_PARAMS")
}
pub fn fields(v: &Value, allowed: &[&str]) -> Result<()> {
    if v.as_object()
        .is_some_and(|obj| obj.keys().all(|k| allowed.contains(&k.as_str())))
    {
        Ok(())
    } else {
        Err(invalid())
    }
}
pub fn required<'a>(v: &'a Value, k: &str) -> Result<&'a Value> {
    v.get(k).ok_or_else(invalid)
}
pub fn string<'a>(v: &'a Value, k: &str) -> Result<&'a str> {
    required(v, k)?.as_str().ok_or_else(invalid)
}
pub fn nfc(s: &str) -> String {
    s.nfc().collect()
}
pub fn username(s: &str) -> Result<String> {
    if matches!(s, "" | "." | "..")
        || !s
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-'))
    {
        return Err(invalid());
    }
    Ok(s.to_ascii_lowercase())
}
pub fn agent_name(s: &str) -> Result<&str> {
    if s.len() > 63
        || !s.as_bytes().first().is_some_and(u8::is_ascii_lowercase)
        || !s
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
    {
        return Err(invalid());
    }
    Ok(s)
}
pub fn profile_name(s: &str) -> Result<String> {
    if s.is_empty() || s.trim() != s || s.chars().any(char::is_control) {
        return Err(invalid());
    }
    Ok(nfc(s))
}
pub fn new_id() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}
pub fn digest(s: &str) -> String {
    B64.encode(Sha256::digest(s.as_bytes()))
}
pub fn mac(key: &[u8], data: &[u8]) -> String {
    let mut h = Hmac::<Sha256>::new_from_slice(key).expect("HMAC accepts any key length");
    h.update(data);
    B64.encode(h.finalize().into_bytes())
}
pub fn password_hash(password: &str) -> Result<String> {
    if password.is_empty() {
        return Err(invalid());
    }
    Argon2::default()
        .hash_password(
            password.as_bytes(),
            &SaltString::generate(&mut rand::rngs::OsRng),
        )
        .map(|hash| hash.to_string())
        .map_err(|_| Error::new("INTERNAL_ERROR"))
}
pub fn now() -> i64 {
    (time::OffsetDateTime::now_utc().unix_timestamp_nanos() / 1_000_000) as i64
}
pub fn timestamp(ms: i64) -> String {
    time::OffsetDateTime::from_unix_timestamp_nanos(ms as i128 * 1_000_000)
        .expect("server timestamp")
        .format(&time::format_description::well_known::Rfc3339)
        .expect("RFC3339")
}
pub struct Ctx<'a> {
    pub db: &'a rusqlite::Connection,
    pub policy: &'a policy::Policy,
    pub now: i64,
    pub key: &'a [u8; 32],
    pub url: &'a str,
    pub model: Option<&'a discovery::semantic::Model>,
}
pub struct Auth {
    pub username: String,
    pub generation: String,
    pub admin: bool,
    pub management: bool,
    pub permissions: Vec<String>,
    pub sid: String,
}

#[cfg(test)]
static TEST_POLICY: std::sync::LazyLock<policy::Policy> =
    std::sync::LazyLock::new(policy::Policy::legacy);
