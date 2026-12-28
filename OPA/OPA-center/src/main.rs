use anyhow::{bail, Context, Result};
use axum::Extension;
use hyper_util::{
    rt::{TokioExecutor, TokioIo, TokioTimer},
    server::conn::auto,
    service::TowerToHyperService,
};
use opa_center::{config::Config, router, Center, TlsServerName};
use std::{
    env, fs,
    io::BufReader,
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};
use tokio::{net::TcpListener, sync::Semaphore, time::timeout};
use tokio_rustls::{rustls::ServerConfig, TlsAcceptor};

fn tls(cfg: &Config) -> Result<TlsAcceptor> {
    let read = |p: &Path| {
        fs::File::open(p)
            .map(BufReader::new)
            .with_context(|| format!("读取 {}", p.display()))
    };
    let certs = rustls_pemfile::certs(&mut read(&cfg.tls.cert_file)?)
        .collect::<std::io::Result<Vec<_>>>()?;
    let key = rustls_pemfile::private_key(&mut read(&cfg.tls.key_file)?)?
        .context("tls.keyFile 缺少私钥")?;
    let mut config = ServerConfig::builder()
        .with_no_client_auth()
        .with_single_cert(certs, key)
        .context("TLS 证书与私钥")?;
    config.alpn_protocols = vec![b"h2".to_vec(), b"http/1.1".to_vec()];
    Ok(TlsAcceptor::from(Arc::new(config)))
}

#[tokio::main]
async fn main() -> Result<()> {
    let mut args = env::args().skip(1);
    let mut path = PathBuf::from("center.yaml");
    let mut upgrade = false;
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--help" | "-h" => {
                println!("opa-center [--config center.yaml] [--migrate]");
                return Ok(());
            }
            "--version" => {
                println!("opa-center {}", env!("CARGO_PKG_VERSION"));
                return Ok(());
            }
            "--config" => path = PathBuf::from(args.next().context("缺少配置文件路径")?),
            "--migrate" => upgrade = true,
            _ => bail!("未知参数 {arg}"),
        }
    }
    let cfg = Config::read(&path)?;
    let tls = tls(&cfg)?;
    let state = Center::open(&cfg, upgrade)?;
    if upgrade {
        println!("已完成旧库迁移");
        return Ok(());
    }
    let listener = TcpListener::bind(cfg.listen).await.context("绑定 listen")?;
    state.clone().maintain();
    let app = router(state);
    let slots = Arc::new(Semaphore::new(1024));
    eprintln!("OPA HTTPS listening on {}", listener.local_addr()?);
    loop {
        let permit = slots.clone().acquire_owned().await?;
        let (stream, _) = listener.accept().await?;
        let tls = tls.clone();
        let app = app.clone();
        tokio::spawn(async move {
            let _permit = permit;
            let Ok(Ok(stream)) = timeout(Duration::from_secs(10), tls.accept(stream)).await else {
                return;
            };
            let name = stream.get_ref().1.server_name().map(str::to_owned);
            let service = TowerToHyperService::new(app.layer(Extension(TlsServerName(name))));
            let mut builder = auto::Builder::new(TokioExecutor::new());
            builder
                .http1()
                .timer(TokioTimer::new())
                .header_read_timeout(Duration::from_secs(15));
            let _ = builder
                .serve_connection(TokioIo::new(stream), service)
                .await;
        });
    }
}
