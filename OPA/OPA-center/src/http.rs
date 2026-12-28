use crate::{
    digest, fields,
    rpc::{Credential, Reply},
    Error, Center, Result,
};
use axum::{
    body::Bytes,
    extract::{DefaultBodyLimit, Request, State},
    http::{header, uri::Authority, HeaderMap, HeaderValue, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::post,
    Json, Router,
};
use serde::{
    de::{self, MapAccess, SeqAccess, Visitor},
    Deserialize, Deserializer,
};
use serde_json::{json, Value};
use std::{fmt, sync::Arc, time::Duration};

#[path = "ui/web.rs"]
mod web;
#[derive(Clone)]
pub struct TlsServerName(pub Option<String>);

pub fn router(reg: Arc<Center>) -> Router {
    Router::new()
        .route("/opa/v1/center", post(rpc))
        .merge(web::router())
        .layer(DefaultBodyLimit::max(1024 * 1024))
        .layer(middleware::from_fn_with_state(reg.clone(), guard))
        .with_state(reg)
}
async fn guard(State(reg): State<Arc<Center>>, req: Request, next: Next) -> Response {
    let origin = reg.url.strip_suffix("/opa/v1/center").unwrap();
    let mut hosts = req.headers().get_all(header::HOST).iter();
    let host = match hosts.next() {
        Some(h) => match h.to_str().ok().and_then(|s| s.parse::<Authority>().ok()) {
            Some(a) => Some(a),
            None => return StatusCode::BAD_REQUEST.into_response(),
        },
        None => None,
    };
    let uri = req.uri().authority();
    let Some(authority) = uri.or(host.as_ref()) else {
        return StatusCode::BAD_REQUEST.into_response();
    };
    let expected = url::Url::parse(&format!("https://{authority}")).ok();
    if hosts.next().is_some()
        || authority.as_str().contains('@')
        || host.as_ref().is_some_and(|h| h != authority)
        || expected
            .as_ref()
            .is_none_or(|u| u.origin().ascii_serialization() != origin)
        || req
            .extensions()
            .get::<TlsServerName>()
            .and_then(|v| v.0.as_ref())
            .is_some_and(|s| !s.eq_ignore_ascii_case(authority.host()))
    {
        return StatusCode::BAD_REQUEST.into_response();
    }
    if req.method() == axum::http::Method::POST
        && (req
            .headers()
            .get_all(header::ORIGIN)
            .iter()
            .any(|o| o.as_bytes() != origin.as_bytes())
            || req
                .headers()
                .get("sec-fetch-site")
                .is_some_and(|v| v == "cross-site"))
    {
        return StatusCode::FORBIDDEN.into_response();
    }
    let Ok(mut res) = tokio::time::timeout(Duration::from_secs(45), next.run(req)).await else {
        return StatusCode::REQUEST_TIMEOUT.into_response();
    };
    res.headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    res.headers_mut().insert(
        header::X_CONTENT_TYPE_OPTIONS,
        HeaderValue::from_static("nosniff"),
    );
    res
}

fn credentials(h: &HeaderMap) -> Result<Credential> {
    let bad = || Error::new("UNAUTHENTICATED");
    let mut cred = Credential::None;
    for entry in h.get_all(header::AUTHORIZATION) {
        let (kind, token) = entry
            .to_str()
            .ok()
            .and_then(|v| v.split_once(' '))
            .ok_or_else(bad)?;
        if !matches!(cred, Credential::None)
            || !kind.eq_ignore_ascii_case("Bearer")
            || token.is_empty()
        {
            return Err(bad());
        }
        cred = Credential::Bearer(digest(token));
    }
    for field in h.get_all(header::COOKIE) {
        for cookie in field.to_str().map_err(|_| bad())?.split(';') {
            if let Some(token) = cookie.trim().strip_prefix("opa_session=") {
                if !matches!(cred, Credential::None) || token.is_empty() {
                    return Err(bad());
                }
                cred = Credential::Management(digest(token));
            }
        }
    }
    Ok(cred)
}

fn clear_cookie(resp: &mut Response) {
    for expired in [
        "opa_session=; Path=/opa/v1/center; Secure; HttpOnly; SameSite=Strict; Max-Age=0",
        "opa_session=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0",
    ] {
        resp.headers_mut()
            .append(header::SET_COOKIE, HeaderValue::from_static(expired));
    }
}

async fn rpc(State(reg): State<Arc<Center>>, h: HeaderMap, bytes: Bytes) -> Response {
    if h.get_all(header::CONTENT_TYPE).iter().count() != 1
        || !h[header::CONTENT_TYPE]
            .to_str()
            .ok()
            .and_then(|s| s.split(';').next())
            .is_some_and(|s| s.trim().eq_ignore_ascii_case("application/json"))
    {
        return StatusCode::UNSUPPORTED_MEDIA_TYPE.into_response();
    }
    let Ok(Strict(body)) = serde_json::from_slice(&bytes) else {
        return StatusCode::BAD_REQUEST.into_response();
    };
    let id = body["id"].clone();
    if fields(&body, &["id", "jsonrpc", "method", "params"]).is_err()
        || body["jsonrpc"] != "2.0"
        || !matches!(
            body["method"].as_str(),
            Some(
                "CreateSession"
                    | "Query"
                    | "Create"
                    | "Update"
                    | "Delete"
                    | "CloseSession"
                    | "ReportHeartbeat"
            )
        )
        || !body["params"].is_object()
        || !(id
            .as_i64()
            .is_some_and(|i| i.unsigned_abs() <= 9_007_199_254_740_991)
            || id.as_str().is_some_and(|s| !s.trim().is_empty()))
    {
        return StatusCode::BAD_REQUEST.into_response();
    }
    let cred = credentials(&h);
    let login = body["method"] == "CreateSession";
    let using_cookie = !login && matches!(&cred, Ok(Credential::Management(_)));
    let hashes_password = login
        || (body["method"] == "Create" && body["params"]["resource"] == "user")
        || body["params"].get("currentPassword").is_some()
        || body["params"]["patch"].get("password").is_some();
    let login_slot = if hashes_password {
        reg.logins.clone().acquire_owned().await.ok()
    } else {
        None
    };
    let slot = reg.slots.clone().acquire_owned().await.ok();
    let result = tokio::task::spawn_blocking(move || {
        let _permits = (login_slot, slot);
        reg.execute(&body, cred?)
    })
    .await
    .unwrap_or_else(|_| Err(Error::new("INTERNAL_ERROR")));
    match result {
        Ok(Reply { value, cookie }) => {
            let mut resp = Json(json!({"jsonrpc":"2.0","id":id,"result":value})).into_response();
            if let Some(token) = cookie {
                let age = if token.is_empty() { "; Max-Age=0" } else { "" };
                resp.headers_mut().insert(header::SET_COOKIE,HeaderValue::from_str(&format!("opa_session={token}; Path=/opa/v1/center; Secure; HttpOnly; SameSite=Strict{age}")).unwrap());
            }
            resp
        }
        Err(err) => {
            let (code, message) = err.detail();
            let mut resp=Json(json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":message,"data":{"errorCode":err.code}}})).into_response();
            if using_cookie && err.code == "UNAUTHENTICATED" {
                clear_cookie(&mut resp);
            }
            resp
        }
    }
}

// Never let duplicate fields silently change the parameters covered by a signature.
struct Strict(Value);
impl<'de> Deserialize<'de> for Strict {
    fn deserialize<D: Deserializer<'de>>(de: D) -> std::result::Result<Self, D::Error> {
        struct Unique;
        impl<'de> Visitor<'de> for Unique {
            type Value = Strict;
            fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
                f.write_str("unique JSON object members")
            }
            fn visit_map<A: MapAccess<'de>>(
                self,
                mut map: A,
            ) -> std::result::Result<Strict, A::Error> {
                let mut obj = serde_json::Map::new();
                while let Some(k) = map.next_key::<String>()? {
                    if obj.contains_key(&k) {
                        return Err(de::Error::custom("duplicate key"));
                    }
                    obj.insert(k, map.next_value::<Strict>()?.0);
                }
                Ok(Strict(Value::Object(obj)))
            }
            fn visit_seq<A: SeqAccess<'de>>(
                self,
                mut seq: A,
            ) -> std::result::Result<Strict, A::Error> {
                let mut a = vec![];
                while let Some(Strict(v)) = seq.next_element()? {
                    a.push(v)
                }
                Ok(Strict(Value::Array(a)))
            }
            fn visit_str<E: de::Error>(self, s: &str) -> std::result::Result<Strict, E> {
                Ok(Strict(s.into()))
            }
            fn visit_unit<E: de::Error>(self) -> std::result::Result<Strict, E> {
                Ok(Strict(Value::Null))
            }
            fn visit_bool<E: de::Error>(self, v: bool) -> std::result::Result<Strict, E> {
                Ok(Strict(v.into()))
            }
            fn visit_i64<E: de::Error>(self, v: i64) -> std::result::Result<Strict, E> {
                Ok(Strict(v.into()))
            }
            fn visit_u64<E: de::Error>(self, v: u64) -> std::result::Result<Strict, E> {
                Ok(Strict(v.into()))
            }
            fn visit_f64<E: de::Error>(self, v: f64) -> std::result::Result<Strict, E> {
                Ok(Strict(v.into()))
            }
        }
        de.deserialize_any(Unique)
    }
}
