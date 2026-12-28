use crate::Center;
use axum::{
    extract::State,
    http::{header, HeaderMap, HeaderValue, StatusCode},
    response::{Html, IntoResponse, Redirect, Response},
    routing::get,
    Router,
};
use serde_json::json;
use std::sync::Arc;

async fn portal(State(reg): State<Arc<Center>>, headers: HeaderMap) -> Response {
    let mut context = json!({"policy": &reg.policy});
    let state =
        tokio::task::spawn_blocking(move || reg.page_username(&super::credentials(&headers)?))
            .await;
    let expired = match state {
        Ok(Ok(username)) => {
            if let Some(name) = username {
                context["username"] = name.into();
            }
            false
        }
        Ok(Err(err)) if err.code == "UNAUTHENTICATED" => true,
        _ => return StatusCode::SERVICE_UNAVAILABLE.into_response(),
    };

    // Embed a non-executable JSON block. Never let data close the script tag.
    let data = context.to_string().replace('<', "\\u003c");
    let page = include_str!("index.html").replace("{{PAGE_CONTEXT}}", &data);
    let mut response = Html(page).into_response();
    response.headers_mut().insert(
        header::CONTENT_SECURITY_POLICY,
        HeaderValue::from_static(
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
        ),
    );
    if expired {
        super::clear_cookie(&mut response);
    }
    response
}

pub fn router() -> Router<Arc<Center>> {
    Router::new()
        .route(
            "/",
            get(|| async { Redirect::temporary("/opa/v1/center/") }),
        )
        .route("/opa/v1/center/", get(portal))
        .route(
            "/ui/app.js",
            get(|| async {
                (
                    [(header::CONTENT_TYPE, "text/javascript; charset=utf-8")],
                    include_str!("app.js"),
                )
            }),
        )
        .route(
            "/ui/app.css",
            get(|| async {
                (
                    [(header::CONTENT_TYPE, "text/css; charset=utf-8")],
                    include_str!("app.css"),
                )
            }),
        )
        .route(
            "/ui/skills.js",
            get(|| async {
                (
                    [(header::CONTENT_TYPE, "text/javascript; charset=utf-8")],
                    include_str!("skills.js"),
                )
            }),
        )
        .route(
            "/ui/skills.css",
            get(|| async {
                (
                    [(header::CONTENT_TYPE, "text/css; charset=utf-8")],
                    include_str!("skills.css"),
                )
            }),
        )
}
