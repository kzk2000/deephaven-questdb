//! A fake exchange speaking the dummy venue's protocol, with the failure modes the transport must survive.

use futures_util::{SinkExt, StreamExt};
use serde_json::Value;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering::SeqCst};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::net::TcpListener;
use tokio_tungstenite::accept_async;
use tokio_tungstenite::tungstenite::Message;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Mode {
    /// Acks, a snapshot, then deltas, trades and heartbeats.
    Normal,
    /// Closes the TCP connection at once.
    Refuse,
    /// Handshake, then nothing.
    Silent,
    /// Acks and repeated snapshots, never a delta, a trade or a heartbeat.
    SnapshotOnly,
    /// Like `Disconnect`, and every subscribe repeats the last three trades.
    ResendLast,
    /// Normal, but one delta of the first product skips ahead in sequence.
    SequenceGap,
    /// Normal, then closes the socket after 15 rounds.
    Disconnect,
    /// Acks every subscribe and sends trades and heartbeats, but never a book.
    NoSnapshot,
    /// Like `NoSnapshot` for the first subscribe of a product; a later one is answered with a snapshot.
    LateSnapshot,
    /// Answers every subscribe with an error, then sends heartbeats only.
    RefuseSubscribe,
}

#[derive(Default)]
pub struct Shared {
    pub accepts: AtomicUsize,
    /// `(when, product)` of every subscribe received.
    pub subs: Mutex<Vec<(Instant, String)>>,
    gap_done: AtomicUsize,
    trade_no: AtomicU64,
    last_trades: Mutex<Vec<String>>,
}

impl Shared {
    pub fn subs_of(&self, product: &str) -> usize {
        self.subs
            .lock()
            .map_or(0, |s| s.iter().filter(|(_, p)| p == product).count())
    }
}

pub struct Fake {
    pub url: String,
    pub mode: Arc<Mutex<Mode>>,
    pub shared: Arc<Shared>,
}

impl Fake {
    pub async fn start(mode: Mode) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let url = format!("ws://{}", listener.local_addr().expect("addr"));
        let mode = Arc::new(Mutex::new(mode));
        let shared = Arc::new(Shared::default());
        let (m, s) = (Arc::clone(&mode), Arc::clone(&shared));
        tokio::spawn(async move {
            while let Ok((stream, _)) = listener.accept().await {
                s.accepts.fetch_add(1, SeqCst);
                let mode = *m.lock().expect("mode");
                if mode != Mode::Refuse {
                    tokio::spawn(serve(stream, mode, Arc::clone(&s)));
                }
            }
        });
        Self { url, mode, shared }
    }

    pub fn set(&self, mode: Mode) {
        *self.mode.lock().expect("mode") = mode;
    }
}

fn trade(id: &str, side: &str) -> String {
    format!(r#"{{"t":"trade","p":"{{P}}","px":100.5,"sz":0.25,"side":"{side}","id":"{id}"}}"#)
}

async fn serve(stream: tokio::net::TcpStream, mode: Mode, shared: Arc<Shared>) {
    let Ok(ws) = accept_async(stream).await else {
        return;
    };
    let (mut tx, mut rx) = ws.split();
    let mut products: Vec<(String, u64)> = Vec::new();
    let mut round = 0u32;
    let mut tick = tokio::time::interval(Duration::from_millis(20));
    loop {
        tokio::select! {
            msg = rx.next() => {
                let Some(Ok(msg)) = msg else { return };
                let Message::Text(text) = msg else { continue };
                let Ok(v) = serde_json::from_str::<Value>(text.as_str()) else { continue };
                if mode == Mode::Silent { continue }
                let Some(p) = v["p"].as_str() else { continue };
                if let Ok(mut subs) = shared.subs.lock() { subs.push((Instant::now(), p.to_owned())) }
                if let Some(e) = products.iter_mut().find(|e| e.0 == p) { e.1 = 1 } else { products.push((p.to_owned(), 1)) }
                if mode == Mode::RefuseSubscribe {
                    let err = format!(r#"{{"t":"err","p":"{p}","msg":"not allowed"}}"#);
                    if tx.send(Message::text(err)).await.is_err() { return }
                    continue;
                }
                let first = shared.subs_of(p) <= 1;
                let ack = format!(r#"{{"t":"sub","p":"{p}"}}"#);
                let snap = format!(r#"{{"t":"book","p":"{p}","snap":true,"seq":1,"bids":[["99","1"]],"asks":[["101","1"]]}}"#);
                if tx.send(Message::text(ack)).await.is_err() { return }
                let withheld = mode == Mode::NoSnapshot || (mode == Mode::LateSnapshot && first);
                if !withheld && tx.send(Message::text(snap)).await.is_err() { return }
                if mode == Mode::ResendLast {
                    let last = shared.last_trades.lock().map(|l| l.clone()).unwrap_or_default();
                    for id in last {
                        if tx.send(Message::text(trade(&id, "buy").replace("{P}", p))).await.is_err() { return }
                    }
                }
            }
            _ = tick.tick(), if mode != Mode::Silent => {
                round += 1;
                if matches!(mode, Mode::Disconnect | Mode::ResendLast) && round > 15 { let _ = tx.close().await; return }
                if mode == Mode::SnapshotOnly {
                    for (p, _) in &products {
                        let snap = format!(r#"{{"t":"book","p":"{p}","snap":true,"seq":1,"bids":[["99","1"]],"asks":[["101","1"]]}}"#);
                        if tx.send(Message::text(snap)).await.is_err() { return }
                    }
                    continue;
                }
                if tx.send(Message::text(r#"{"t":"hb"}"#)).await.is_err() { return }
                for (i, (p, seq)) in products.iter_mut().enumerate() {
                    if mode == Mode::RefuseSubscribe { continue }
                    let n = shared.trade_no.fetch_add(1, SeqCst);
                    let id = format!("t{n}");
                    if let Ok(mut l) = shared.last_trades.lock() { l.push(id.clone()); let k = l.len().saturating_sub(3); l.drain(..k); }
                    let side = if n.is_multiple_of(2) { "buy" } else { "sell" };
                    let mut prev = *seq;
                    *seq += 1;
                    if mode == Mode::SequenceGap && i == 0 && round == 5 && shared.gap_done.fetch_add(1, SeqCst) == 0 {
                        prev += 7;
                        *seq += 7;
                    }
                    let delta = format!(
                        r#"{{"t":"book","p":"{p}","seq":{seq},"prev":{prev},"bids":[["99","{}"]],"asks":[]}}"#,
                        1 + round % 5
                    );
                    if tx.send(Message::text(trade(&id, side).replace("{P}", p))).await.is_err() { return }
                    if matches!(mode, Mode::NoSnapshot | Mode::LateSnapshot | Mode::RefuseSubscribe) { continue }
                    if tx.send(Message::text(delta)).await.is_err() { return }
                }
            }
        }
    }
}
