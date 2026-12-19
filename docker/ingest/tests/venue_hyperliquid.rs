#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
//! The Hyperliquid adapter against the recording of 2026-12-19 (BTC, 180 s: trades, bbo, l2Book raw and with nSigFigs
//! 4 and 3, a resubscribe of the raw book at 90 s, pings). The committed excerpt
//! (`tests/fixtures/hyperliquid/venue.jsonl`, the first 100 s, every sixth bbo) always runs;
//! `INGEST_FIXTURES=<dir with hyperliquid/frames.jsonl>` adds the whole recording. Event counts are compared with an
//! independent count of the raw frames (serde_json `Value`, significant digits counted on the price text).

use ingest::book::{Book, Config, Outcome, State};
use ingest::config::BookFacts;
use ingest::derive::pipeline::PipelineConfig;
use ingest::events::{BookSnapshot, Level, Marks};
use ingest::rows::Side;
use ingest::venues::hyperliquid::HYPERLIQUID;
use ingest::venues::testkit::{Recorded, Replay, spot_connection};
use ingest::venues::{Adapter, Connection, Stream, Streams};
use serde_json::Value;

fn connection() -> Connection {
    let mut c = spot_connection(
        "HYPERLIQUID",
        &[("BTC-USDC-PERP", "BTC"), ("ETH-USDC-PERP", "ETH")],
        Streams::of(&Stream::ALL),
    );
    c.book_facts = BookFacts {
        aggregated_sig_figs: vec![4, 3],
        ..BookFacts::default()
    };
    for m in &mut c.members {
        m.pipeline = PipelineConfig {
            liquidity: Some(1_000_000_000),
            ..PipelineConfig::default()
        };
    }
    c
}

type Frames = Vec<(i64, String)>;

fn read(path: &str) -> Frames {
    std::fs::read_to_string(path)
        .unwrap()
        .lines()
        .map(|line| {
            let v: Value = serde_json::from_str(line).unwrap();
            (
                v["recv_ns"].as_i64().unwrap(),
                v["text"].as_str().unwrap().to_string(),
            )
        })
        .collect()
}

fn recordings() -> Vec<(&'static str, Frames)> {
    let dir = env!("CARGO_MANIFEST_DIR");
    let mut all = vec![(
        "excerpt",
        read(&format!("{dir}/tests/fixtures/hyperliquid/venue.jsonl")),
    )];
    match std::env::var("INGEST_FIXTURES") {
        Ok(d) if std::path::Path::new(&format!("{d}/hyperliquid/frames.jsonl")).exists() => {
            all.push(("full", read(&format!("{d}/hyperliquid/frames.jsonl"))));
        }
        _ => eprintln!(
            "INGEST_FIXTURES not set or without hyperliquid/frames.jsonl: full recording skipped"
        ),
    }
    all
}

/// Significant digits of a price text, counted on the text: `"47030.0"` has 4.
fn digits(px: &str) -> usize {
    let d: String = px.chars().filter(char::is_ascii_digit).collect();
    d.trim_start_matches('0').trim_end_matches('0').len()
}

#[derive(Debug, Default, PartialEq)]
struct Counts {
    trades: usize,
    quotes: usize,
    raw_books: usize,
    sig4: usize,
    sig3: usize,
    acks: usize,
}

/// Counted from the raw JSON, without the adapter. The nSigFigs of an aggregated book (with `spread`) is the
/// smallest of 3, 4 that covers its price digits.
fn expected(frames: &Frames) -> Counts {
    let mut c = Counts::default();
    for (_, text) in frames {
        let v: Value = serde_json::from_str(text).unwrap();
        let data = &v["data"];
        match v["channel"].as_str() {
            Some("trades") => c.trades += data.as_array().unwrap().len(),
            Some("bbo") => {
                c.quotes +=
                    usize::from(data["bbo"].as_array().unwrap().iter().all(|l| !l.is_null()))
            }
            Some("l2Book") => {
                if data.get("spread").is_none() {
                    c.raw_books += 1;
                } else {
                    let most = data["levels"]
                        .as_array()
                        .unwrap()
                        .iter()
                        .flat_map(|s| s.as_array().unwrap())
                        .map(|l| digits(l["px"].as_str().unwrap()))
                        .max()
                        .unwrap();
                    if most <= 3 {
                        c.sig3 += 1;
                    } else {
                        assert!(most <= 4, "{text}");
                        c.sig4 += 1;
                    }
                }
            }
            Some("subscriptionResponse") => {
                let s = &data["subscription"];
                if data["method"] == "subscribe"
                    && (s["type"] != "l2Book" || s["nSigFigs"].is_null())
                {
                    c.acks += 1;
                }
            }
            _ => {}
        }
    }
    c
}

/// Applies the snapshots among `events` to the book: exactly the 20 levels of each, best first.
fn apply<I: ingest::book::rules::Integrity>(
    book: &mut Book<I>,
    id: ingest::instrument::InstrumentId,
    events: &[Recorded],
    name: &str,
) {
    for e in events {
        if let Recorded::Snapshot {
            instrument,
            bids,
            asks,
            marks,
            stamp,
        } = e
        {
            assert_eq!(*instrument, id);
            let snap = BookSnapshot {
                instrument: id,
                stamp: *stamp,
                bids,
                asks,
                marks: *marks,
            };
            assert!(
                matches!(book.apply_snapshot(&snap), Outcome::Applied { .. }),
                "{name}"
            );
            // exactly the 20 levels of the snapshot, best first, also right after the resubscribe
            let view = book.view().unwrap();
            let got: Vec<Level> = view.bids_best_first().copied().collect();
            let mut want = bids.clone();
            want.sort_by_key(|l| std::cmp::Reverse(l.price));
            assert_eq!(got, want, "{name}");
            assert_eq!((view.bid_count(), view.ask_count()), (20, 20));
        }
    }
}

#[test]
fn counts_equal_the_raw_frames_and_the_book_follows_the_snapshots() {
    for (name, frames) in recordings() {
        let c = connection();
        let id = c.members[0].id;
        let mut replay = Replay::open(&HYPERLIQUID, &c).unwrap();
        let mut book = Book::new(
            HYPERLIQUID.integrity(c.instruments.get(id).unwrap()),
            Config::default(),
        );
        let (mut seen, mut resubscribed) = (0, 0);
        for (recv, text) in &frames {
            if text.contains(r#""method":"unsubscribe""#) {
                // what the transport does after asking for the resubscribe: the pipeline is reset
                replay.resubscribe(id);
                book.reset();
                resubscribed += 1;
            }
            replay.text(text, *recv);
            apply(&mut book, id, &replay.rec.events[seen..], name);
            seen = replay.rec.events.len();
        }
        // a raw book whose aggregated books did not come (the last push of a cut recording) leaves at the next tick
        replay.tick(frames.last().unwrap().0 + 2_000_000_000);
        apply(&mut book, id, &replay.rec.events[seen..], name);
        let rec = &replay.rec;
        let want = expected(&frames);
        let count = |sig: u8| {
            rec.count(|e| matches!(e, Recorded::Aggregated { sig_figs, .. } if *sig_figs == sig))
        };
        let got = Counts {
            trades: rec.trades(),
            quotes: rec.quotes(),
            raw_books: rec.snapshots(),
            sig4: count(4),
            sig3: count(3),
            acks: rec.count(|e| matches!(e, Recorded::Subscribed(..))),
        };
        assert_eq!(got, want, "{name}");
        assert!(
            want.trades > 100 && want.quotes > 50 && want.sig3 > 0 && want.sig4 > 0,
            "{name}"
        );
        // no sequence, no checksum: nothing is invalid, nothing is refused, no frame is unreadable
        assert_eq!(rec.malformed(), 0, "{name}");
        assert_eq!(
            rec.count(|e| matches!(
                e,
                Recorded::Unparsable(_) | Recorded::Refused(..) | Recorded::Reconnect(_)
            )),
            0
        );
        assert_eq!(resubscribed, 1);
        assert_eq!(book.state(), State::Live);
        // a snapshot alone is not a sign of life for the transport: every book frame is followed by `alive`
        assert_eq!(
            rec.count(|e| matches!(e, Recorded::Alive)),
            want.raw_books + want.sig4 + want.sig3,
            "{name}"
        );
        eprintln!("hyperliquid {name}: {got:?}");
    }
}

#[test]
fn first_events_are_as_recorded() {
    let c = connection();
    let mut replay = Replay::open(&HYPERLIQUID, &c).unwrap();
    let (_, frames) = recordings().remove(0);
    for (recv, text) in &frames {
        replay.text(text, *recv);
    }
    let ev = &replay.rec.events;
    // {"coin":"BTC","side":"A","px":"47018.0","sz":"0.0738","time":1797709355069,"tid":870087439172462}
    let Some(Recorded::Trade {
        instrument,
        stamp,
        price,
        size,
        side,
        trade_id,
    }) = ev.iter().find(|e| matches!(e, Recorded::Trade { .. }))
    else {
        panic!("no trade");
    };
    assert_eq!(*instrument, c.members[0].id);
    assert_eq!(stamp.exchange, Some(1_797_709_355_069_000_000));
    assert_eq!((*price, *size, *side), (47018.0, 0.0738, Side::Sell));
    assert_eq!(trade_id.as_deref(), Some("870087439172462"));
    // the first frame holds the 30 recent trades the subscribe answers with; the ids are all different
    let ids: std::collections::HashSet<_> = ev
        .iter()
        .filter_map(|e| match e {
            Recorded::Trade { trade_id, .. } => trade_id.clone(),
            _ => None,
        })
        .collect();
    assert_eq!(ids.len(), replay.rec.trades());
    // the first bbo of the excerpt (every sixth of the recording): time 1797709373206, 47030.0 x 15.0213 / 47031.0 x 2.1771
    let Some(Recorded::Quote(q)) = ev.iter().find(|e| matches!(e, Recorded::Quote(_))) else {
        panic!("no quote");
    };
    assert_eq!(
        (q.bid, q.bid_size, q.ask, q.ask_size),
        (47030.0, 15.0213, 47031.0, 2.1771)
    );
    assert_eq!(q.stamp.exchange, Some(1_797_709_373_206_000_000));
    // the first push: the raw book, then (this time) nSigFigs 4, then 3
    let Some(Recorded::Snapshot {
        bids,
        asks,
        marks,
        stamp,
        ..
    }) = ev.iter().find(|e| matches!(e, Recorded::Snapshot { .. }))
    else {
        panic!("no snapshot");
    };
    assert_eq!((bids.len(), asks.len()), (20, 20));
    assert_eq!(
        (bids[0].price.to_string(), bids[0].size.to_string()),
        ("47030.0".into(), "11.39797".into())
    );
    assert_eq!(
        (asks[0].price.to_string(), asks[0].size.to_string()),
        ("47031.0".into(), "2.57647".into())
    );
    assert_eq!(*marks, Marks::default());
    assert_eq!(stamp.exchange, Some(1_797_709_371_916_000_000));
    let agg = |sig: u8| {
        ev.iter()
            .find_map(|e| match e {
                Recorded::Aggregated {
                    sig_figs,
                    bids,
                    asks,
                    ..
                } if *sig_figs == sig => Some((bids.clone(), asks.clone())),
                _ => None,
            })
            .unwrap()
    };
    let (b4, a4) = agg(4);
    assert_eq!((b4.len(), a4.len()), (20, 20));
    assert_eq!(
        (b4[0], b4[1], a4[0]),
        (
            (47030.0, 11.39797),
            (47020.0, 28.90153),
            (47040.0, 19.38813)
        )
    );
    let (b3, a3) = agg(3);
    assert_eq!(
        (b3[0], a3[0], a3[1]),
        (
            (47000.0, 333.19414),
            (47100.0, 458.26241),
            (47200.0, 712.24724)
        )
    );
}

/// The three books of one push arrive in no fixed order; the prices say which is which.
#[test]
fn aggregated_books_are_told_apart_by_their_prices_in_either_order() {
    let (_, frames) = recordings().remove(0);
    let books: Vec<&(i64, String)> = frames
        .iter()
        .filter(|(_, t)| t.contains(r#""channel":"l2Book""#))
        .collect();
    let mut orders = std::collections::HashSet::new();
    for group in books.chunks(3).filter(|g| g.len() == 3) {
        let mut replay = Replay::open(&HYPERLIQUID, &connection()).unwrap();
        for (recv, text) in group {
            replay.text(text, *recv);
        }
        let sigs: Vec<u8> = replay
            .rec
            .events
            .iter()
            .filter_map(|e| match e {
                Recorded::Aggregated { sig_figs, .. } => Some(*sig_figs),
                _ => None,
            })
            .collect();
        let mut sorted = sigs.clone();
        sorted.sort_unstable();
        assert_eq!(sorted, [3, 4]);
        orders.insert(sigs);
    }
    assert!(!orders.is_empty());
    eprintln!("orders seen in the excerpt: {orders:?}");
}

#[test]
fn subscribe_ping_resubscribe_and_options() {
    let mut c = connection();
    let mut replay = Replay::open(&HYPERLIQUID, &c).unwrap();
    let sub = |kind: &str, coin: &str, n: Option<u8>| match n {
        None => format!(
            r#"{{"method":"subscribe","subscription":{{"type":"{kind}","coin":"{coin}"}}}}"#
        ),
        Some(n) => format!(
            r#"{{"method":"subscribe","subscription":{{"type":"{kind}","coin":"{coin}","nSigFigs":{n}}}}}"#
        ),
    };
    // literally what the recorder sent (fixtures/hyperliquid/subscribe.json)
    assert_eq!(
        replay.rec.sent()[..5],
        [
            r#"{"method":"subscribe","subscription":{"type":"trades","coin":"BTC"}}"#,
            r#"{"method":"subscribe","subscription":{"type":"bbo","coin":"BTC"}}"#,
            r#"{"method":"subscribe","subscription":{"type":"l2Book","coin":"BTC"}}"#,
            r#"{"method":"subscribe","subscription":{"type":"l2Book","coin":"BTC","nSigFigs":4}}"#,
            r#"{"method":"subscribe","subscription":{"type":"l2Book","coin":"BTC","nSigFigs":3}}"#,
        ]
    );
    assert_eq!(replay.rec.sent().len(), 10);
    assert_eq!(replay.rec.sent()[5], sub("trades", "ETH", None));
    replay.venue.ping(&mut replay.rec);
    assert_eq!(replay.rec.sent()[10], r#"{"method":"ping"}"#);
    replay.resubscribe(c.members[1].id);
    assert_eq!(
        replay.rec.sent()[11..],
        [
            r#"{"method":"unsubscribe","subscription":{"type":"l2Book","coin":"ETH"}}"#,
            r#"{"method":"subscribe","subscription":{"type":"l2Book","coin":"ETH"}}"#
        ]
    );
    // no liquidity: no aggregated books; sig figs come from the facts only
    c.members[0].pipeline.liquidity = None;
    c.members[1].streams = Streams::of(&[Stream::Trades]);
    assert_eq!(
        Replay::open(&HYPERLIQUID, &c).unwrap().rec.sent().len(),
        3 + 1
    );
    c.book_facts.aggregated_sig_figs = vec![5, 2];
    c.members[0].pipeline.liquidity = Some(1);
    let r = Replay::open(&HYPERLIQUID, &c).unwrap();
    assert_eq!(
        r.rec.sent()[3..5],
        [sub("l2Book", "BTC", Some(5)), sub("l2Book", "BTC", Some(2))]
    );
    // the venue closes the connection on an nSigFigs it does not take: refused before any connect
    c.book_facts.aggregated_sig_figs = vec![7];
    assert!(
        HYPERLIQUID
            .connect(&c)
            .err()
            .unwrap()
            .contains("not accepted")
    );
    let mut c = connection();
    c.options.insert("x".into(), 1.into());
    assert!(
        HYPERLIQUID
            .connect(&c)
            .err()
            .unwrap()
            .contains("unknown option")
    );
    assert_eq!(HYPERLIQUID.streams(), Streams::of(&Stream::ALL));
}

fn feed(frames: &[&str]) -> Vec<Recorded> {
    let mut replay = Replay::open(&HYPERLIQUID, &connection()).unwrap();
    let before = replay.rec.events.len();
    for f in frames {
        replay.text(f, 1);
    }
    // a held raw book leaves at the first tick after `HOLD_NS`
    replay.tick(1_000_000_000);
    replay.rec.events.split_off(before)
}

#[test]
fn answers_errors_and_pongs() {
    let id = connection().members[0].id;
    let ev = feed(&[
        r#"{"channel":"subscriptionResponse","data":{"method":"subscribe","subscription":{"type":"trades","coin":"BTC"}}}"#,
        r#"{"channel":"subscriptionResponse","data":{"method":"subscribe","subscription":{"type":"bbo","coin":"BTC"}}}"#,
        r#"{"channel":"subscriptionResponse","data":{"method":"subscribe","subscription":{"type":"l2Book","coin":"BTC","nSigFigs":null,"mantissa":null,"fast":false}}}"#,
        r#"{"channel":"subscriptionResponse","data":{"method":"subscribe","subscription":{"type":"l2Book","coin":"BTC","nSigFigs":4,"mantissa":null,"fast":false}}}"#,
        r#"{"channel":"subscriptionResponse","data":{"method":"unsubscribe","subscription":{"type":"l2Book","coin":"BTC","nSigFigs":null,"mantissa":null,"fast":false}}}"#,
        r#"{"channel":"pong"}"#,
        r#"{"channel":"error","data":"Already subscribed: {\"type\":\"trades\",\"coin\":\"BTC\"}"}"#,
        r#"{"channel":"error","data":"Error parsing JSON into valid websocket request: {}"}"#,
    ]);
    assert_eq!(ev[0], Recorded::Subscribed(id, Stream::Trades));
    assert_eq!(ev[1], Recorded::Subscribed(id, Stream::Bbo));
    assert_eq!(ev[2], Recorded::Subscribed(id, Stream::Books));
    // an answer of an aggregated book, the unsubscribe answer and the pong say nothing (and the pong is no sign of life)
    assert!(
        matches!(&ev[3], Recorded::Malformed(m) if m.contains("Already subscribed")),
        "{ev:?}"
    );
    assert_eq!(
        ev[4],
        Recorded::Refused(
            None,
            "Error parsing JSON into valid websocket request: {}".into()
        )
    );
    assert_eq!(ev.len(), 5);
}

#[test]
fn malformed_truncated_and_unparsable_frames_do_not_panic() {
    let trades = r#"{"channel":"trades","data":[{"coin":"BTC","side":"B","px":"100.5","sz":"0.5","time":1797709355069,"hash":"0x1","tid":7,"users":["a","b"]}]}"#;
    let bbo = r#"{"channel":"bbo","data":{"coin":"BTC","time":1797709372050,"bbo":[{"px":"99.5","sz":"1.0","n":1},{"px":"100.5","sz":"2.0","n":2}]}}"#;
    let book = r#"{"channel":"l2Book","data":{"coin":"BTC","time":1797709371916,"levels":[[{"px":"99.5","sz":"1.0","n":1}],[{"px":"100.5","sz":"2.0","n":2}]]}}"#;
    for full in [trades, bbo, book] {
        for cut in (0..full.len()).step_by(3) {
            let ev = feed(&[&full[..cut]]);
            assert!(
                ev.iter().all(|e| matches!(e, Recorded::Malformed(_))),
                "{cut}: {ev:?}"
            );
        }
    }
    for t in [
        "not json",
        "[]",
        "{}",
        r#"{"channel":"mystery","data":{}}"#,
        r#"{"channel":"trades","data":{}}"#,
        r#"{"channel":"trades","data":[{"coin":"BTC"}]}"#,
        &trades.replace("\"BTC\"", "\"XRP\""),
        &trades.replace("\"B\"", "\"X\""),
        &trades.replace("100.5", "abc"),
        &bbo.replace("\"BTC\"", "\"XRP\""),
        &bbo.replace("99.5", "x"),
        &book.replace("\"BTC\"", "\"XRP\""),
        &book
            .replace(r#","n":1}],[{"#, r#","n":1}]]}}"#)
            .replace(r#"{"px":"100.5","sz":"2.0","n":2}]]}}"#, ""),
        r#"{"channel":"l2Book","data":{"coin":"BTC","time":1}}"#,
        r#"{"channel":"l2Book","data":{"coin":"BTC","time":1,"levels":[[]]}}"#,
        r#"{"channel":"subscriptionResponse","data":{"method":"subscribe","subscription":{"type":"trades","coin":"XRP"}}}"#,
        r#"{"channel":"subscriptionResponse","data":{"method":"subscribe"}}"#,
    ] {
        let ev = feed(&[t]);
        assert!(
            ev.len() == 1 && matches!(ev[0], Recorded::Malformed(_)),
            "{t}: {ev:?}"
        );
    }
    // a level that is not a number invalidates the book
    let ev = feed(&[&book.replace("99.5", "1e99999")]);
    assert!(matches!(ev[..], [Recorded::Unparsable(_)]), "{ev:?}");
    // one side of the quote empty: nothing to quote, and no complaint
    assert!(feed(&[&bbo.replace(r#"{"px":"99.5","sz":"1.0","n":1}"#, "null")]).is_empty());
    // a trade frame with one bad trade among good ones keeps the good ones
    let two = trades.replace(
        "]}",
        &format!(
            ",{}]}}",
            r#"{"coin":"XRP","side":"B","px":"1","sz":"1","time":1,"tid":8}"#
        ),
    );
    let ev = feed(&[&two]);
    assert!(
        matches!(ev[..], [Recorded::Trade { .. }, Recorded::Malformed(_)]),
        "{ev:?}"
    );
    // a snapshot counts as alive at once (also an empty one); it is held for its aggregated books and leaves at the tick
    let ev = feed(&[&book.replace(r#"[{"px":"100.5","sz":"2.0","n":2}]"#, "[]")]);
    assert!(
        matches!(&ev[..], [Recorded::Alive, Recorded::Snapshot { asks, .. }] if asks.is_empty()),
        "{ev:?}"
    );
    // aggregated: a book that fits none of the configured figures, and one with an empty side, are not used
    let agg = book.replace(r#""time":1797709371916,"#, r#""time":1,"spread":"1.0","#);
    let ev = feed(&[&agg.replace("99.5", "99.123")]);
    assert!(
        matches!(&ev[..], [Recorded::Malformed(m), Recorded::Alive] if m.contains("fits none")),
        "{ev:?}"
    );
    let ev = feed(&[&agg.replace(r#"{"px":"100.5","sz":"2.0","n":2}"#, "")]);
    assert!(
        ev.iter().all(|e| !matches!(e, Recorded::Aggregated { .. })),
        "{ev:?}"
    );
    let ev = feed(&[&agg]);
    assert!(
        matches!(
            &ev[..],
            [Recorded::Aggregated { sig_figs: 4, .. }, Recorded::Alive]
        ),
        "{ev:?}"
    );
}

/// `DUMP_TRADES=<file>` writes every trade of the recording as a JSON line for the comparison with QuestDB.
#[test]
fn dump_trades_for_the_stored_row_comparison() {
    let Ok(path) = std::env::var("DUMP_TRADES") else {
        return;
    };
    let dir = std::env::var("INGEST_FIXTURES").unwrap();
    let c = connection();
    let mut replay = Replay::open(&HYPERLIQUID, &c).unwrap();
    for (recv, text) in &read(&format!("{dir}/hyperliquid/frames.jsonl")) {
        replay.text(text, *recv);
    }
    let mut ids = ingest::derive::convert::TradeIds::default();
    let mut out = String::new();
    for e in &replay.rec.events {
        if let Recorded::Trade {
            instrument,
            stamp,
            price,
            size,
            side,
            trade_id,
        } = e
        {
            let ev = ingest::events::TradeEvent {
                instrument: *instrument,
                stamp: *stamp,
                price: *price,
                size: *size,
                side: *side,
                trade_id: trade_id.as_deref(),
            };
            let t = ids.trade(&ingest::derive::convert::SizeSpec::BASE, &ev);
            out += &format!(
                "{}\n",
                serde_json::json!({"symbol": "BTC-USDC-PERP", "id": t.trade_id.as_str(), "price": t.price, "size": t.size,
                    "side": format!("{:?}", t.side), "size_native": t.size_native, "notional_usd": t.notional_usd,
                    "exchange_ns": stamp.exchange, "receipt_ns": stamp.receipt})
            );
        }
    }
    std::fs::write(path, out).unwrap();
}

/// A context that feeds the events of one instrument into its pipeline: what the transport does.
struct PipeCtx {
    pipe: ingest::derive::pipeline::Pipeline<Box<dyn ingest::book::rules::Integrity + Send>>,
    rows: Vec<ingest::rows::Row>,
    /// Diagnostic: this figure's books are applied one push late.
    lag: Option<u8>,
    delayed: Option<(
        Vec<ingest::derive::liquidity::Pair>,
        Vec<ingest::derive::liquidity::Pair>,
        i64,
    )>,
}

impl ingest::venues::Ctx for PipeCtx {
    fn send(&mut self, _: String) {}
    fn trade(&mut self, _: &ingest::events::TradeEvent<'_>) {}
    fn quote(&mut self, _: &ingest::events::QuoteEvent) {}
    fn snapshot(&mut self, e: &BookSnapshot<'_>) {
        self.pipe.snapshot(e, &mut self.rows);
    }
    fn delta(&mut self, _: &ingest::events::BookDelta<'_>) {}
    fn aggregated(
        &mut self,
        _: ingest::instrument::InstrumentId,
        sig_figs: u8,
        bids: &[ingest::derive::liquidity::Pair],
        asks: &[ingest::derive::liquidity::Pair],
        receipt: i64,
    ) {
        let stamp = ingest::events::Stamp {
            exchange: None,
            receipt,
        };
        if self.lag == Some(sig_figs) {
            if let Some((b, a, r)) = self
                .delayed
                .replace((bids.to_vec(), asks.to_vec(), receipt))
            {
                let old = ingest::events::Stamp {
                    exchange: None,
                    receipt: r,
                };
                self.pipe.aggregated(sig_figs, &b, &a, old);
            }
            return;
        }
        self.pipe.aggregated(sig_figs, bids, asks, stamp);
    }
    fn unparsable(&mut self, _: ingest::instrument::InstrumentId) {}
    fn malformed(&mut self, _: &str) {}
    fn subscribed(&mut self, _: ingest::instrument::InstrumentId, _: Stream) {}
    fn refused(&mut self, _: Option<ingest::instrument::InstrumentId>, _: &str) {}
    fn alive(&mut self) {}
    fn resubscribe(&mut self, _: ingest::instrument::InstrumentId) {}
    fn reconnect(&mut self, _: &str) {}
}

/// `DUMP_LIQUIDITY=<prefix>` writes the `perps_liquidity` rows computed from the recording twice, for the
/// comparison with the stored rows (`<prefix>.arrival.jsonl`: the frames in the order they arrived;
/// `<prefix>.push.jsonl`: within one push the raw book is applied after the two aggregated ones).
#[test]
fn dump_liquidity_for_the_stored_row_comparison() {
    let Ok(prefix) = std::env::var("DUMP_LIQUIDITY") else {
        return;
    };
    let dir = std::env::var("INGEST_FIXTURES").unwrap();
    let frames = read(&format!("{dir}/hyperliquid/frames.jsonl"));
    let c = connection();
    let id = c.members[0].id;
    let is_book = |t: &str| t.contains(r#""channel":"l2Book""#);
    let time_of = |t: &str| {
        let v: Value = serde_json::from_str(t).unwrap();
        v["data"]["time"].as_i64().unwrap()
    };
    for (mode, reorder, lag) in [
        ("arrival", false, None),
        ("push", true, None),
        ("lag3", true, Some(3)),
        ("lag4", true, Some(4)),
    ] {
        let mut order: Vec<usize> = (0..frames.len()).collect();
        if reorder {
            // aggregated books (with `spread`) before the raw book of the same push, receipt times stay
            let mut i = 0;
            while i < order.len() {
                if is_book(&frames[order[i]].1) {
                    let t = time_of(&frames[order[i]].1);
                    let mut j = i;
                    while j < order.len()
                        && is_book(&frames[order[j]].1)
                        && time_of(&frames[order[j]].1) == t
                    {
                        j += 1;
                    }
                    order[i..j].sort_by_key(|&k| !frames[k].1.contains("spread"));
                    i = j;
                } else {
                    i += 1;
                }
            }
        }
        let mut replay = Replay::open(&HYPERLIQUID, &c).unwrap();
        let _ = &mut replay;
        let mut ctx = PipeCtx {
            pipe: ingest::derive::pipeline::Pipeline::new(
                id,
                ingest::derive::convert::SizeSpec::BASE,
                HYPERLIQUID.integrity(c.instruments.get(id).unwrap()),
                &c.members[0].pipeline,
            ),
            rows: Vec::new(),
            lag,
            delayed: None,
        };
        let mut venue = HYPERLIQUID.connect(&c).unwrap();
        for &k in &order {
            let (recv, text) = &frames[k];
            // receipt of a push is the time the frame had in the recording, in either order
            venue.text(text, *recv, &mut ctx);
        }
        let mut out = String::new();
        for r in &ctx.rows {
            if let ingest::rows::RowData::Liquidity(l) = &r.data {
                let metrics: serde_json::Map<String, Value> = l
                    .metrics
                    .iter()
                    .map(|(n, v)| ((*n).to_string(), serde_json::json!(v)))
                    .collect();
                out += &format!(
                    "{}\n",
                    serde_json::json!({"exchange_ns": r.exchange_time, "receipt_ns": r.receipt,
                        "bid_levels": l.bid_levels, "ask_levels": l.ask_levels, "metrics": metrics})
                );
            }
        }
        std::fs::write(format!("{prefix}.{mode}.jsonl"), out).unwrap();
    }
}

/// With liquidity the raw book of a push leaves only when both aggregated books of that push are in, whichever
/// order they arrive in; the row of the pipeline then uses all three.
#[test]
fn the_raw_book_waits_for_the_aggregated_books_of_its_push() {
    let (_, frames) = recordings().remove(0);
    let first_push: Vec<&str> = frames
        .iter()
        .map(|(_, t)| t.as_str())
        .filter(|t| t.contains(r#""channel":"l2Book""#))
        .take(3)
        .collect();
    let kinds = |ev: &[Recorded]| -> Vec<&'static str> {
        ev.iter()
            .filter_map(|e| match e {
                Recorded::Snapshot { .. } => Some("raw"),
                Recorded::Aggregated { .. } => Some("agg"),
                _ => None,
            })
            .collect()
    };
    let play = |order: [usize; 3]| {
        let mut replay = Replay::open(&HYPERLIQUID, &connection()).unwrap();
        let before = replay.rec.events.len();
        let mut seen = Vec::new();
        for i in order {
            replay.text(first_push[i], 5);
            seen.push(kinds(&replay.rec.events[before..]).len());
        }
        (kinds(&replay.rec.events[before..]), seen)
    };
    // raw first: nothing but the aggregated books until the second of them, then the raw one
    let (k, _) = play([0, 1, 2]);
    assert_eq!(k, ["agg", "agg", "raw"]);
    // an aggregated one first, the raw book third, the last aggregated one releases it
    let (k, _) = play([1, 0, 2]);
    assert_eq!(k, ["agg", "agg", "raw"]);
    // both aggregated books first: the raw book goes out at once
    let (k, seen) = play([1, 2, 0]);
    assert_eq!(k, ["agg", "agg", "raw"]);
    assert_eq!(seen, [1, 2, 3]);
    // a raw book alone waits for the tick, once HOLD_NS has passed since its receipt
    let mut replay = Replay::open(&HYPERLIQUID, &connection()).unwrap();
    replay.text(first_push[0], 1_000_000_000);
    replay.tick(1_100_000_000);
    assert_eq!(replay.rec.snapshots(), 0);
    replay.tick(1_300_000_000);
    assert_eq!(replay.rec.snapshots(), 1);
    replay.tick(9_000_000_000);
    assert_eq!(replay.rec.snapshots(), 1, "released once");
    // the next push releases a book still held
    let mut replay = Replay::open(&HYPERLIQUID, &connection()).unwrap();
    replay.text(first_push[0], 5);
    replay.text(
        first_push[0]
            .replace("1797709371916", "1797709381916")
            .as_str(),
        6,
    );
    assert_eq!(replay.rec.snapshots(), 1);
    // resubscribe and a closed socket drop a held book: it must not bring the old state back
    let id = connection().members[0].id;
    let mut replay = Replay::open(&HYPERLIQUID, &connection()).unwrap();
    replay.text(first_push[0], 5);
    replay.resubscribe(id);
    replay.tick(9_000_000_000);
    assert_eq!(replay.rec.snapshots(), 0);
    replay.text(first_push[0], 5);
    replay.venue.closed();
    replay.tick(9_000_000_000);
    assert_eq!(replay.rec.snapshots(), 0);
    // without liquidity (no aggregated subscriptions) the raw book leaves at once
    let mut c = connection();
    for m in &mut c.members {
        m.pipeline.liquidity = None;
    }
    let mut replay = Replay::open(&HYPERLIQUID, &c).unwrap();
    replay.text(first_push[0], 5);
    assert_eq!(replay.rec.snapshots(), 1);
}
