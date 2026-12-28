use anyhow::{ensure, Context, Result};
use serde::Deserialize;
use std::{
    fs,
    net::SocketAddr,
    path::{Path, PathBuf},
};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Config {
    pub listen: SocketAddr,
    pub public_url: String,
    pub database: PathBuf,
    pub discovery: Discovery,
    pub tls: Tls,
    pub bootstrap: Option<Bootstrap>,
    #[serde(default, deserialize_with = "present")]
    pub permission: Option<crate::policy::PermissionConfig>,
    #[serde(default, deserialize_with = "present")]
    pub permission_mode: Option<String>,
}
#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Discovery {
    #[serde(default = "model_default")]
    pub model_dir: PathBuf,
    pub cursor_key_file: PathBuf,
}
fn model_default() -> PathBuf {
    "models/zh-static-v1".into()
}
#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Tls {
    pub cert_file: PathBuf,
    pub key_file: PathBuf,
}
#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Bootstrap {
    pub username: String,
    pub password_file: PathBuf,
}

// Missing entries inherit policy. An explicit null is not a policy.
fn present<'de, T: Deserialize<'de>, D: serde::Deserializer<'de>>(
    de: D,
) -> Result<Option<T>, D::Error> {
    Option::<T>::deserialize(de)?
        .map(Some)
        .ok_or_else(|| serde::de::Error::custom("配置项不能为空"))
}

impl Config {
    pub fn read(file: &Path) -> Result<Self> {
        let mut cfg: Self = serde_yaml::from_slice(&fs::read(file).context("读取 center.yaml")?)
            .context("解析 center.yaml")?;
        let url = url::Url::parse(&cfg.public_url)?;
        ensure!(
            url.scheme() == "https"
                && cfg.public_url
                    == format!("{}/opa/v1/center", url.origin().ascii_serialization()),
            "publicUrl 需要规范的 HTTPS 地址和 /opa/v1/center 路径"
        );
        let dir = file.parent().context("配置路径无效")?;
        for p in [
            &mut cfg.database,
            &mut cfg.discovery.model_dir,
            &mut cfg.discovery.cursor_key_file,
            &mut cfg.tls.cert_file,
            &mut cfg.tls.key_file,
        ] {
            *p = dir.join(&*p);
        }
        if let Some(b) = &mut cfg.bootstrap {
            b.password_file = dir.join(&b.password_file);
        }
        Ok(cfg)
    }
}
