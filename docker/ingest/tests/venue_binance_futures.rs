#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
//! The Binance USD-M adapter against the recording of 2026-12-19 (BTCUSDT, 180 s: `aggTrade` on the market route,
//! `depth20@100ms` snapshots on the public route, a resubscribe of the book at 90 s). The committed excerpt
//! (`tests/fixtures/binance_futures/venue.jsonl`) always runs; `INGEST_FIXTURES=<dir with binance/frames.jsonl>`
//! adds the whole recording. Event counts are compared with an independent count of the raw frames.
//! `bookTicker` frames of the recording are not ingested (the exchange file has no bbo channel) and are filtered out.

use ingest::book::{Book, Config, Outcome, State};
use ingest::config::BookFacts;
use ingest::derive::pipeline::PipelineConfig;
use ingest::events::{BookSnapshot, Level};
use ingest::rows::Side;
use ingest::venues::binance_futures::{BINANCE_FUTURES, CHUNK};
use ingest::venues::testkit::{Recorded, Replay, spot_connection};
use ingest::venues::{Adapter, Connection, Stream, Streams};
use serde_json::Value;

fn connection(streams: &[Stream], symbols: &[(&str, &str)]) -> Connection {
    let mut c = spot_connection("BINANCE_FUTURES", symbols, Streams::of(streams));
    c.book_facts = BookFacts {
        depths: vec![5, 10, 20],
        ..BookFacts::default()
    };
    for m in &mut c.members {
        let config = PipelineConfig {
            orderbook: Some((20, 0)),
            ..PipelineConfig::default()
        };
        m.pipeline = BINANCE_FUTURES.tune(config, &c.book_facts);
    }
    c
}

const SYMBOLS: [(&str, &str); 2] = [("BTC-USDT-PERP", "BTCUSDT"), ("ETH-USDT-PERP", "ETHUSDT")];

fn market() -> Connection {
    connection(&[Stream::Trades], &SYMBOLS)
}

fn public() -> Connection {
    connection(&[Stream::Books], &SYMBOLS)
}

type Frames = Vec<(i64, i64, String)>; // recv_ns, conn, text

fn read(path: &str) -> Frames {
    std::fs::read_to_string(path)
        .unwrap()
        .lines()
        .map(|line| {
            let v: Value = serde_json::from_str(line).unwrap();
            (
                v["recv_ns"].as_i64().unwrap(),
                v["conn"].as_i64().unwrap(),
                v["text"].as_str().unwrap().to_string(),
            )
        })
        .filter(|(_, _, t)| !t.contains("@bookTicker"))
        .collect()
}

fn recordings() -> Vec<(&'static str, Frames)> {
    let dir = env!("CARGO_MANIFEST_DIR");
    let mut all = vec![(
        "excerpt",
        read(&format!("{dir}/tests/fixtures/binance_futures/venue.jsonl")),
    )];
    match std::env::var("INGEST_FIXTURES") {
        Ok(d) if std::path::Path::new(&format!("{d}/binance/frames.jsonl")).exists() => {
            all.push(("full", read(&format!("{d}/binance/frames.jsonl"))));
        }
        _ => eprintln!(
            "INGEST_FIXTURES not set or without binance/frames.jsonl: full recording skipped"
        ),
    }
    all
}

fn conn_frames(frames: &Frames, conn: i64) -> Vec<(i64, &str)> {
    frames
        .iter()
        .filter(|(_, c, _)| *c == conn)
        .map(|(r, _, t)| (*r, t.as_str()))
        .collect()
}

/// (trades, depth messages, answers) counted from the raw JSON, without the adapter.
fn expected(frames: &[(i64, &str)]) -> (usize, usize, usize) {
    let (mut t, mut b, mut s) = (0, 0, 0);
    for (_, text) in frames {
        let v: Value = serde_json::from_str(text).unwrap();
        match v["data"]["e"].as_str() {
            Some("aggTrade") => t += 1,
            Some("depthUpdate") => b += 1,
            _ => s += usize::from(v.get("id").is_some()),
        }
    }
    (t, b, s)
}

#[test]
fn trades_equal_the_raw_frames() {
    for (name, frames) in recordings() {
        let mut replay = Replay::open(&BINANCE_FUTURES, &market()).unwrap();
        let raw = conn_frames(&frames, 1);
        for (recv, text) in &raw {
            replay.text(text, *recv);
        }
        let (trades, books, answers) = expected(&raw);
        let rec = &replay.rec;
        assert_eq!((rec.trades(), books), (trades, 0), "{name}");
        assert_eq!(
            rec.count(|e| matches!(e, Recorded::Subscribed(_, Stream::Trades))),
            2 * answers,
            "{name}: one answer acknowledges both symbols"
        );
        assert_eq!(rec.malformed(), 0, "{name}");
        assert_eq!(rec.snapshots() + rec.deltas() + rec.quotes(), 0);
        // ids are the aggregate ids: strictly increasing in the recording
        let ids: Vec<u64> = rec
            .events
            .iter()
            .filter_map(|e| match e {
                Recorded::Trade { trade_id, .. } => trade_id.as_ref().map(|t| t.parse().unwrap()),
                _ => None,
            })
            .collect();
        assert!(ids.windows(2).all(|w| w[0] < w[1]), "{name}");
        eprintln!("binance trades {name}: {trades} trades");
    }
}

#[test]
fn books_equal_the_raw_frames_are_continuous_and_follow_the_snapshots() {
    for (name, frames) in recordings() {
        let c = public();
        let id = c.members[0].id;
        let mut replay = Replay::open(&BINANCE_FUTURES, &c).unwrap();
        let mut book = Book::new(
            BINANCE_FUTURES.integrity(c.instruments.get(id).unwrap()),
            Config::default(),
        );
        let raw = conn_frames(&frames, 2);
        let (mut seen, mut resubscribed) = (0, 0);
        let mut snapshots = Vec::new();
        for (recv, text) in raw.iter() {
            // the second answer is the one to the unsubscribe: what the transport does after asking for the
            // resubscribe is to reset the pipeline and call `resubscribe`
            if text.contains(r#""id":2}"#) && text.starts_with(r#"{"result""#) {
                replay.resubscribe(id);
                book.reset();
                resubscribed += 1;
            }
            replay.text(text, *recv);
            for e in &replay.rec.events[seen..] {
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
                    let view = book.view().unwrap();
                    let got: Vec<Level> = view.bids_best_first().copied().collect();
                    let mut want = bids.clone();
                    want.sort_by_key(|l| std::cmp::Reverse(l.price));
                    assert_eq!(got, want, "{name}");
                    assert_eq!((view.bid_count(), view.ask_count()), (20, 20));
                    snapshots.push(*marks);
                }
            }
            seen = replay.rec.events.len();
        }
        let rec = &replay.rec;
        let (_, books, answers) = expected(&raw);
        assert_eq!((rec.trades(), rec.snapshots()), (0, books), "{name}");
        // answers: subscribe, unsubscribe, subscribe; only the subscribes acknowledge a stream
        assert_eq!(answers, 3, "{name}");
        assert_eq!(
            rec.count(|e| matches!(e, Recorded::Subscribed(_, Stream::Books))),
            3,
            "{name}: the first answer covers two symbols, the answer to the unsubscribe none, the third one symbol again"
        );
        assert_eq!(rec.malformed(), 0, "{name}");
        assert_eq!(
            rec.count(|e| matches!(e, Recorded::Unparsable(_) | Recorded::Refused(..))),
            0
        );
        assert_eq!(resubscribed, 1);
        assert_eq!(book.state(), State::Live);
        // sequence continuity of what the adapter handed on: pu is the u of the message before
        let gaps = snapshots
            .windows(2)
            .filter(|w| w[1].prev_seq != w[0].seq)
            .count();
        // independent count over the raw JSON; the excerpt is cut in two places, the full recording has no gap
        let mut want_gaps = 0;
        let mut last = None;
        for (_, text) in &raw {
            let v: Value = serde_json::from_str(text).unwrap();
            if v["data"]["e"] == "depthUpdate" {
                let (u, pu) = (v["data"]["u"].as_u64(), v["data"]["pu"].as_u64());
                want_gaps += usize::from(last.is_some() && last != pu);
                last = u;
            }
        }
        assert_eq!(gaps, want_gaps, "{name}");
        assert_eq!(gaps, usize::from(name == "excerpt"), "{name}");
        assert!(
            snapshots
                .iter()
                .all(|m| m.seq.is_some() && m.prev_seq.is_some())
        );
        eprintln!("binance books {name}: {books} snapshots, {answers} answers, {gaps} gaps");
    }
}

/// The transport does not count a snapshot as live data, and the depth stream is nothing else: without the
/// `alive` a pair without trades would reconnect at every silence timeout.
#[test]
fn every_book_snapshot_counts_as_alive() {
    for (_, frames) in recordings() {
        let mut replay = Replay::open(&BINANCE_FUTURES, &public()).unwrap();
        for (recv, text) in conn_frames(&frames, 2) {
            replay.text(text, recv);
        }
        let ev = &replay.rec.events;
        let snapshots = ev
            .iter()
            .filter(|e| matches!(e, Recorded::Snapshot { .. }))
            .count();
        assert!(snapshots > 0);
        assert_eq!(
            ev.iter().filter(|e| matches!(e, Recorded::Alive)).count(),
            snapshots
        );
        // and right after each one
        for (i, e) in ev.iter().enumerate() {
            if matches!(e, Recorded::Snapshot { .. }) {
                assert_eq!(ev[i + 1], Recorded::Alive);
            }
        }
    }
}

#[test]
fn first_trade_and_book_are_as_recorded() {
    let (_, frames) = recordings().remove(0);
    let mut trades = Replay::open(&BINANCE_FUTURES, &market()).unwrap();
    for (recv, text) in conn_frames(&frames, 1) {
        trades.text(text, recv);
    }
    // {"E":1797709182086,"a":3640054190,"s":"BTCUSDT","p":"47057.00","q":"0.004","T":1797709181936,"m":true}
    let Some(Recorded::Trade {
        instrument,
        stamp,
        price,
        size,
        side,
        trade_id,
    }) = trades
        .rec
        .events
        .iter()
        .find(|e| matches!(e, Recorded::Trade { .. }))
    else {
        panic!("no trade");
    };
    assert_eq!(*instrument, market().members[0].id);
    assert_eq!(stamp.exchange, Some(1_797_709_181_936_000_000));
    assert_eq!((*price, *size), (47057.0, 0.004));
    assert_eq!(
        *side,
        Side::Sell,
        "m = the buyer is the maker, so the taker sold"
    );
    assert_eq!(trade_id.as_deref(), Some("3640054190"));
    // both sides occur, and `m: false` is a buy
    let sides: Vec<Side> = trades
        .rec
        .events
        .iter()
        .filter_map(|e| match e {
            Recorded::Trade { side, .. } => Some(*side),
            _ => None,
        })
        .collect();
    assert!(sides.contains(&Side::Buy) && sides.contains(&Side::Sell));

    let mut books = Replay::open(&BINANCE_FUTURES, &public()).unwrap();
    for (recv, text) in conn_frames(&frames, 2) {
        books.text(text, recv);
    }
    let Some(Recorded::Snapshot {
        bids,
        asks,
        marks,
        stamp,
        ..
    }) = books
        .rec
        .events
        .iter()
        .find(|e| matches!(e, Recorded::Snapshot { .. }))
    else {
        panic!("no snapshot");
    };
    assert_eq!((bids.len(), asks.len()), (20, 20));
    assert_eq!(
        (bids[0].price.to_string(), bids[0].size.to_string()),
        ("47057.00".into(), "1.328".into())
    );
    assert_eq!(
        (asks[0].price.to_string(), asks[0].size.to_string()),
        ("47057.10".into(), "6.607".into())
    );
    assert_eq!(bids[19].price.to_string(), "47054.40");
    // "T":1797709182426 (transaction time) is the exchange time, "E" is 3 ms later
    assert_eq!(stamp.exchange, Some(1_797_709_182_426_000_000));
    assert_eq!(
        (marks.seq, marks.prev_seq),
        (Some(12_492_655_523_028), Some(12_492_655_518_058))
    );
}

#[test]
fn subscribe_resubscribe_routes_and_options() {
    let json = |t: &str| serde_json::from_str::<Value>(t).unwrap();
    let mut m = Replay::open(&BINANCE_FUTURES, &market()).unwrap();
    let sent: Vec<Value> = m.rec.sent().into_iter().map(json).collect();
    assert_eq!(
        sent,
        [
            serde_json::json!({"method":"SUBSCRIBE","params":["btcusdt@aggTrade","ethusdt@aggTrade"],"id":1})
        ]
    );
    let c = public();
    let mut p = Replay::open(&BINANCE_FUTURES, &c).unwrap();
    let sent: Vec<Value> = p.rec.sent().into_iter().map(json).collect();
    assert_eq!(
        sent,
        [
            serde_json::json!({"method":"SUBSCRIBE","params":["btcusdt@depth20@100ms","ethusdt@depth20@100ms"],"id":1})
        ]
    );
    p.resubscribe(c.members[1].id);
    let sent: Vec<Value> = p.rec.sent().into_iter().skip(1).map(json).collect();
    assert_eq!(
        sent,
        [
            serde_json::json!({"method":"UNSUBSCRIBE","params":["ethusdt@depth20@100ms"],"id":2}),
            serde_json::json!({"method":"SUBSCRIBE","params":["ethusdt@depth20@100ms"],"id":3}),
        ]
    );
    m.text(r#"{"result":null,"id":1}"#, 1);
    // endpoints: trades on the market route, books on the public route
    let i = &c.instruments.get(c.members[0].id).unwrap().clone();
    assert_eq!(BINANCE_FUTURES.endpoint(Stream::Trades, i), "market");
    assert_eq!(BINANCE_FUTURES.endpoint(Stream::Books, i), "public");
    assert_eq!(
        BINANCE_FUTURES.streams(),
        Streams::of(&[Stream::Trades, Stream::Books])
    );
    // a smaller accepted depth is followed: the stream name carries the depth of the exchange file
    let mut small = public();
    small.book_facts.depths = vec![5, 10, 20];
    for m in &mut small.members {
        m.pipeline = BINANCE_FUTURES.tune(
            PipelineConfig {
                orderbook: Some((8, 0)),
                ..PipelineConfig::default()
            },
            &small.book_facts,
        );
    }
    let r = Replay::open(&BINANCE_FUTURES, &small).unwrap();
    assert!(r.rec.sent()[0].contains("btcusdt@depth10@100ms"));
    // no bbo, no options, a depth the file does not list
    let mut c = public();
    c.members[0].streams = Streams::of(&[Stream::Bbo]);
    assert!(BINANCE_FUTURES.connect(&c).err().unwrap().contains("bbo"));
    let mut c = public();
    c.options.insert("x".into(), 1.into());
    assert!(
        BINANCE_FUTURES
            .connect(&c)
            .err()
            .unwrap()
            .contains("unknown option")
    );
    let mut c = public();
    c.book_facts.depths = vec![5, 10];
    assert!(
        BINANCE_FUTURES
            .connect(&c)
            .err()
            .unwrap()
            .contains("depth 20")
    );
}

#[test]
fn many_symbols_are_split_into_requests() {
    let names: Vec<(String, String)> = (0..CHUNK + 5)
        .map(|i| (format!("C{i}-USDT-PERP"), format!("C{i}USDT")))
        .collect();
    let symbols: Vec<(&str, &str)> = names
        .iter()
        .map(|(a, b)| (a.as_str(), b.as_str()))
        .collect();
    let c = connection(&[Stream::Trades], &symbols);
    let r = Replay::open(&BINANCE_FUTURES, &c).unwrap();
    let sizes: Vec<usize> = r
        .rec
        .sent()
        .iter()
        .map(|t| {
            serde_json::from_str::<Value>(t).unwrap()["params"]
                .as_array()
                .unwrap()
                .len()
        })
        .collect();
    assert_eq!(sizes, [CHUNK, 5]);
}

#[test]
fn answers_refusals_and_unknown_ids() {
    let c = market();
    let (btc, eth) = (c.members[0].id, c.members[1].id);
    let mut r = Replay::open(&BINANCE_FUTURES, &c).unwrap();
    let n = r.rec.events.len();
    r.text(r#"{"result":null,"id":1}"#, 1);
    r.text(r#"{"result":null,"id":77}"#, 2); // an answer to something we do not wait for
    assert_eq!(
        r.rec.events[n..],
        [
            Recorded::Subscribed(btc, Stream::Trades),
            Recorded::Subscribed(eth, Stream::Trades)
        ]
    );
    // a refused request with two streams is asked again one stream per request
    let mut r = Replay::open(&BINANCE_FUTURES, &c).unwrap();
    r.text(r#"{"error":{"code":2,"msg":"Invalid request"},"id":1}"#, 1);
    let sent = r.rec.sent();
    assert_eq!(sent.len(), 3);
    assert!(sent[1].contains(r#""params":["btcusdt@aggTrade"]"#) && sent[1].contains(r#""id":2"#));
    assert!(sent[2].contains(r#""params":["ethusdt@aggTrade"]"#) && sent[2].contains(r#""id":3"#));
    // the single request of the wrong symbol is refused, the other is acknowledged
    r.text(r#"{"error":{"code":2,"msg":"Invalid symbol"},"id":2}"#, 2);
    r.text(r#"{"result":null,"id":3}"#, 3);
    let tail = &r.rec.events[r.rec.events.len() - 2..];
    assert_eq!(
        tail[0],
        Recorded::Refused(Some(btc), "Invalid symbol (code 2)".into())
    );
    assert_eq!(tail[1], Recorded::Subscribed(eth, Stream::Trades));
}

fn feed(connection: &Connection, frames: &[&str]) -> Vec<Recorded> {
    let mut replay = Replay::open(&BINANCE_FUTURES, connection).unwrap();
    let before = replay.rec.events.len();
    for f in frames {
        replay.text(f, 1);
    }
    replay.rec.events.split_off(before)
}

const TRADE: &str = r#"{"stream":"btcusdt@aggTrade","data":{"e":"aggTrade","E":1797709182086,"a":7,"s":"BTCUSDT","p":"47057.00","q":"0.004","nq":"0.004","f":1,"l":2,"T":1797709181936,"m":false,"st":1}}"#;
const DEPTH: &str = r#"{"stream":"btcusdt@depth20@100ms","data":{"e":"depthUpdate","E":1797709182429,"T":1797709182426,"s":"BTCUSDT","ps":"BTCUSDT","U":100,"u":105,"pu":99,"b":[["99.5","1.000"],["99.4","2"]],"a":[["100.5","2"]]}}"#;

#[test]
fn stale_and_skipped_updates() {
    let c = public();
    let next = DEPTH.replace(r#""U":100,"u":105,"pu":99"#, r#""U":106,"u":110,"pu":105"#);
    let skipped = DEPTH.replace(r#""U":100,"u":105,"pu":99"#, r#""U":120,"u":130,"pu":111"#);
    let ev = feed(&c, &[DEPTH, &next, DEPTH, &skipped, &next]);
    let kinds: Vec<&str> = ev
        .iter()
        .map(|e| match e {
            Recorded::Snapshot { .. } => "snapshot",
            Recorded::Alive => "alive",
            Recorded::Malformed(_) => "malformed",
            _ => "other",
        })
        .collect();
    // 1st, 2nd normal; the repeat of u 105 is stale; a jump in pu is only a gap (the snapshot is complete);
    // then u 110 is older than 130: stale
    assert_eq!(
        kinds,
        [
            "snapshot",
            "alive",
            "snapshot",
            "alive",
            "malformed",
            "snapshot",
            "alive",
            "malformed"
        ]
    );
}

#[test]
fn a_resubscribe_forgets_the_last_id() {
    let c = public();
    let mut r = Replay::open(&BINANCE_FUTURES, &c).unwrap();
    r.text(DEPTH, 1);
    r.resubscribe(c.members[0].id);
    r.text(&DEPTH.replace(r#""u":105"#, r#""u":50"#), 2);
    assert_eq!(r.rec.snapshots(), 2);
    assert_eq!(r.rec.malformed(), 0);
}

#[test]
fn malformed_truncated_and_unparsable_frames_do_not_panic() {
    for (conn, full) in [(market(), TRADE), (public(), DEPTH)] {
        for cut in (0..full.len()).step_by(7) {
            let ev = feed(&conn, &[&full[..cut]]);
            assert!(
                ev.iter().all(|e| matches!(e, Recorded::Malformed(_))),
                "{cut}: {ev:?}"
            );
        }
    }
    let m = market();
    for t in [
        "not json",
        "[]",
        "{}",
        r#"{"stream":"btcusdt@aggTrade"}"#,
        r#"{"stream":"btcusdt@bookTicker","data":{"s":"BTCUSDT"}}"#,
        &TRADE.replace("BTCUSDT\",\"p", "XRPUSDT\",\"p"),
        &TRADE.replace("\"47057.00\"", "\"abc\""),
        &TRADE.replace("\"m\":false", "\"m\":\"x\""),
        &TRADE.replace("\"a\":7,", ""),
    ] {
        let ev = feed(&m, &[t]);
        assert!(
            ev.len() == 1 && matches!(ev[0], Recorded::Malformed(_)),
            "{t}: {ev:?}"
        );
    }
    let p = public();
    for t in [
        &DEPTH.replace("\"s\":\"BTCUSDT\",", ""),
        &DEPTH.replace("\"s\":\"BTCUSDT\"", "\"s\":\"XRPUSDT\""),
        &DEPTH.replace(r#"["99.5","1.000"]"#, r#"["99.5"]"#),
    ] {
        let ev = feed(&p, &[t]);
        assert!(
            ev.len() == 1 && matches!(ev[0], Recorded::Malformed(_)),
            "{t}: {ev:?}"
        );
    }
    // a level that is not a number invalidates the book, nothing is published and it is not alive
    let ev = feed(&p, &[&DEPTH.replace("99.5", "1e99999")]);
    assert!(matches!(ev[..], [Recorded::Unparsable(_)]), "{ev:?}");
    // an empty side is a valid snapshot
    let ev = feed(&p, &[&DEPTH.replace(r#"[["100.5","2"]]"#, "[]")]);
    assert!(
        matches!(&ev[..], [Recorded::Snapshot { asks, .. }, Recorded::Alive] if asks.is_empty()),
        "{ev:?}"
    );
    // a trade sells when the buyer is the maker
    let ev = feed(&m, &[TRADE, &TRADE.replace("false", "true")]);
    assert!(matches!(
        ev[0],
        Recorded::Trade {
            side: Side::Buy,
            ..
        }
    ));
    assert!(matches!(
        ev[1],
        Recorded::Trade {
            side: Side::Sell,
            ..
        }
    ));
}

/// `DUMP_TRADES=<file>` writes every trade of the recording as a JSON line for the comparison with QuestDB.
#[test]
fn dump_trades_for_the_stored_row_comparison() {
    let Ok(path) = std::env::var("DUMP_TRADES") else {
        return;
    };
    let dir = std::env::var("INGEST_FIXTURES").unwrap();
    let frames = read(&format!("{dir}/binance/frames.jsonl"));
    let c = market();
    let mut replay = Replay::open(&BINANCE_FUTURES, &c).unwrap();
    for (recv, text) in conn_frames(&frames, 1) {
        replay.text(text, recv);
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
                serde_json::json!({"symbol": "BTC-USDT-PERP", "id": t.trade_id.as_str(), "price": t.price, "size": t.size,
                    "side": format!("{:?}", t.side), "size_native": t.size_native, "notional_usd": t.notional_usd,
                    "exchange_ns": stamp.exchange, "receipt_ns": stamp.receipt})
            );
        }
    }
    std::fs::write(path, out).unwrap();
}

/// The shipped exchange file and feeds.yaml: one connection per route, trades on market, books on public.
#[test]
fn the_shipped_configuration_plans_one_connection_per_route() {
    use ingest::app::build;
    use ingest::config::{LoadOptions, load};
    use ingest::venues::Registry;
    let root = std::env::var("INGEST_REPO_ROOT")
        .unwrap_or_else(|_| concat!(env!("CARGO_MANIFEST_DIR"), "/../..").into());
    let registry = Registry::builtin();
    let mut plan = load(
        &std::path::Path::new(&root).join("config"),
        None,
        &LoadOptions::default(),
    )
    .expect("shipped config");
    plan.exchanges.retain(|e| e.name == "BINANCE_FUTURES");
    let built = build(&plan, &registry, &mut |_, _| Err("offline".into())).expect("build");
    let mut routes: Vec<(String, String, bool, bool)> = built
        .connections
        .iter()
        .map(|c| {
            let c = &c.connection;
            let has = |s| c.members.iter().all(|m| m.streams.has(s));
            (
                c.endpoint.clone(),
                c.url.clone(),
                has(Stream::Trades),
                has(Stream::Books),
            )
        })
        .collect();
    routes.sort();
    assert_eq!(
        routes,
        [
            (
                "market".into(),
                "wss://fstream.binance.com/market/stream".into(),
                true,
                false
            ),
            (
                "public".into(),
                "wss://fstream.binance.com/public/stream".into(),
                false,
                true
            ),
        ]
    );
    assert!(built.disabled.is_empty());
    for c in &built.connections {
        for m in &c.connection.members {
            assert_eq!(m.pipeline.book.max_depth, Some(20));
        }
    }
}
