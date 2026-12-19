//! WebSocket connect: TCP with `TCP_NODELAY`, TLS (rustls, ring, webpki roots) for `wss://`, the handshake.

use std::sync::{Arc, OnceLock};
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncWrite};
use tokio::net::TcpStream;
use tokio_rustls::TlsConnector;
use tokio_rustls::rustls::pki_types::ServerName;
use tokio_rustls::rustls::{ClientConfig, RootCertStore};
use tokio_tungstenite::tungstenite::http::Uri;
use tokio_tungstenite::{WebSocketStream, client_async};

pub trait Io: AsyncRead + AsyncWrite + Unpin + Send {}
impl<T: AsyncRead + AsyncWrite + Unpin + Send> Io for T {}

pub type Ws = WebSocketStream<Box<dyn Io>>;

fn tls_config() -> Result<Arc<ClientConfig>, String> {
    static CONFIG: OnceLock<Result<Arc<ClientConfig>, String>> = OnceLock::new();
    CONFIG
        .get_or_init(|| {
            let roots = RootCertStore::from_iter(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
            // deprecated only for lacking post-quantum key exchange, which no exchange offers
            #[allow(deprecated)]
            let provider = Arc::new(rustls::crypto::ring::default_provider());
            let config = ClientConfig::builder_with_provider(provider)
                .with_safe_default_protocol_versions()
                .map_err(|e| format!("tls versions: {e}"))?
                .with_root_certificates(roots)
                .with_no_client_auth();
            Ok(Arc::new(config))
        })
        .clone()
}

/// Connects within `timeout` (TCP, TLS and the upgrade together).
pub async fn connect(url: &str, timeout: Duration) -> Result<Ws, String> {
    tokio::time::timeout(timeout, connect_inner(url))
        .await
        .map_err(|_| format!("connect to {url} timed out after {timeout:?}"))?
}

async fn connect_inner(url: &str) -> Result<Ws, String> {
    let uri: Uri = url.parse().map_err(|e| format!("bad url {url}: {e}"))?;
    let tls = match uri.scheme_str() {
        Some("wss") => true,
        Some("ws") => false,
        other => return Err(format!("url {url}: scheme {other:?} is not ws or wss")),
    };
    let host = uri.host().ok_or_else(|| format!("url {url}: no host"))?;
    let port = uri.port_u16().unwrap_or(if tls { 443 } else { 80 });
    let tcp = TcpStream::connect((host, port))
        .await
        .map_err(|e| format!("tcp {host}:{port}: {e}"))?;
    tcp.set_nodelay(true)
        .map_err(|e| format!("nodelay {host}:{port}: {e}"))?;
    let io: Box<dyn Io> = if tls {
        let name =
            ServerName::try_from(host.to_owned()).map_err(|e| format!("tls name {host}: {e}"))?;
        let stream = TlsConnector::from(tls_config()?)
            .connect(name, tcp)
            .await
            .map_err(|e| format!("tls {host}:{port}: {e}"))?;
        Box::new(stream)
    } else {
        Box::new(tcp)
    };
    let (ws, _) = client_async(url, io)
        .await
        .map_err(|e| format!("websocket {url}: {e}"))?;
    Ok(ws)
}
