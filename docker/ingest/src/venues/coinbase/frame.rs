//! Parsing of Coinbase frames: one borrowed serde pass per frame, levels into reused scratch vectors.

use crate::decimal::Decimal;
use crate::events::{BookDelta, BookSnapshot, Level, Marks, QuoteEvent, Stamp, TradeEvent};
use crate::rows::{Nanos, Side};
use crate::venues::{Ctx, Natives, Stream, iso};
use serde::Deserialize;
use std::borrow::Cow;
use std::fmt::Write;

/// Every field any frame type uses; absent ones are `None`, unknown ones are ignored.
#[derive(Deserialize)]
struct Frame<'a> {
    #[serde(rename = "type")]
    kind: &'a str,
    product_id: Option<&'a str>,
    time: Option<&'a str>,
    price: Option<&'a str>,
    size: Option<&'a str>,
    side: Option<&'a str>,
    trade_id: Option<u64>,
    best_bid: Option<&'a str>,
    best_bid_size: Option<&'a str>,
    best_ask: Option<&'a str>,
    best_ask_size: Option<&'a str>,
    bids: Option<Vec<[&'a str; 2]>>,
    asks: Option<Vec<[&'a str; 2]>>,
    changes: Option<Vec<[&'a str; 3]>>,
    channels: Option<Vec<Ack<'a>>>,
    #[serde(borrow)]
    message: Option<Cow<'a, str>>,
    #[serde(borrow)]
    reason: Option<Cow<'a, str>>,
}

#[derive(Deserialize)]
struct Ack<'a> {
    name: &'a str,
    product_ids: Vec<&'a str>,
}

#[derive(Default)]
pub(super) struct Scratch {
    bids: Vec<Level>,
    asks: Vec<Level>,
    id: String,
}

fn level(price: &str, size: &str) -> Option<Level> {
    Some(Level::new(
        Decimal::parse(price).ok()?,
        Decimal::parse(size).ok()?,
    ))
}

fn number(text: Option<&str>) -> Option<f64> {
    text?.parse().ok()
}

pub(super) fn handle(
    natives: &Natives,
    scratch: &mut Scratch,
    text: &str,
    receipt: Nanos,
    ctx: &mut dyn Ctx,
) {
    let frame: Frame<'_> = match serde_json::from_str(text) {
        Ok(f) => f,
        Err(e) => return ctx.malformed(&format!("json: {e}")),
    };
    let exchange = frame.time.and_then(iso::parse_ns);
    let stamp = Stamp { exchange, receipt };
    match frame.kind {
        "heartbeat" => ctx.alive(),
        "match" | "last_match" => trade(natives, scratch, &frame, stamp, ctx),
        "ticker" => quote(natives, &frame, stamp, ctx),
        "snapshot" => snapshot(natives, scratch, &frame, stamp, ctx),
        "l2update" => update(natives, scratch, &frame, stamp, ctx),
        "subscriptions" => {
            for ack in frame.channels.iter().flatten() {
                let stream = match ack.name {
                    "matches" => Stream::Trades,
                    "ticker" => Stream::Bbo,
                    // the ack names level2_batch `level2_50`; it is the whole book
                    "level2_50" | "level2_batch" | "level2" => Stream::Books,
                    _ => continue,
                };
                for product in &ack.product_ids {
                    if let Some(id) = natives.id(product) {
                        ctx.subscribed(id, stream);
                    }
                }
            }
        }
        "error" => {
            let message = frame.message.as_deref().unwrap_or("error");
            let reason = frame.reason.as_deref().unwrap_or("");
            let both = format!("{message}: {reason}");
            // the reason names the product when one is invalid
            let member = natives
                .members()
                .iter()
                .find(|m| names_product(reason, &m.native));
            ctx.refused(member.map(|m| m.id), &both);
        }
        _ => {}
    }
}

/// Whether `reason` names exactly this product: a whole token, so `BTC-USD` is not found in `BTC-USDT` or `WBTC-USD`.
fn names_product(reason: &str, native: &str) -> bool {
    !native.is_empty()
        && reason
            .split(|c: char| !(c.is_ascii_alphanumeric() || c == '-' || c == '_'))
            .any(|token| token == native)
}

fn trade(natives: &Natives, scratch: &mut Scratch, f: &Frame<'_>, stamp: Stamp, ctx: &mut dyn Ctx) {
    let Some(id) = f.product_id.and_then(|p| natives.id(p)) else {
        return ctx.malformed("trade: unknown product");
    };
    let (Some(price), Some(size)) = (number(f.price), number(f.size)) else {
        return ctx.malformed("trade: price or size");
    };
    // `side` is the maker's; the table stores the taker's
    let side = match f.side {
        Some("sell") => Side::Buy,
        Some("buy") => Side::Sell,
        _ => return ctx.malformed("trade: side"),
    };
    scratch.id.clear();
    let trade_id = f.trade_id.map(|n| {
        let _ = write!(scratch.id, "{n}");
        scratch.id.as_str()
    });
    ctx.trade(&TradeEvent {
        instrument: id,
        stamp,
        price,
        size,
        side,
        trade_id,
    });
}

fn quote(natives: &Natives, f: &Frame<'_>, stamp: Stamp, ctx: &mut dyn Ctx) {
    let Some(id) = f.product_id.and_then(|p| natives.id(p)) else {
        return ctx.malformed("ticker: unknown product");
    };
    let (Some(bid), Some(bid_size), Some(ask), Some(ask_size)) = (
        number(f.best_bid),
        number(f.best_bid_size),
        number(f.best_ask),
        number(f.best_ask_size),
    ) else {
        // a ticker before the first trade of a product can lack them: not an error of the venue
        return;
    };
    ctx.quote(&QuoteEvent {
        instrument: id,
        stamp,
        bid,
        bid_size,
        ask,
        ask_size,
    });
}

fn fill(out: &mut Vec<Level>, pairs: &[[&str; 2]]) -> bool {
    out.clear();
    for [p, s] in pairs {
        match level(p, s) {
            Some(l) => out.push(l),
            None => return false,
        }
    }
    true
}

fn snapshot(
    natives: &Natives,
    scratch: &mut Scratch,
    f: &Frame<'_>,
    stamp: Stamp,
    ctx: &mut dyn Ctx,
) {
    let Some(id) = f.product_id.and_then(|p| natives.id(p)) else {
        return ctx.malformed("snapshot: unknown product");
    };
    let (Some(bids), Some(asks)) = (&f.bids, &f.asks) else {
        return ctx.malformed("snapshot: no levels");
    };
    if !(fill(&mut scratch.bids, bids) && fill(&mut scratch.asks, asks)) {
        return ctx.unparsable(id);
    }
    ctx.snapshot(&BookSnapshot {
        instrument: id,
        stamp,
        bids: &scratch.bids,
        asks: &scratch.asks,
        marks: Marks::default(),
    });
}

fn update(
    natives: &Natives,
    scratch: &mut Scratch,
    f: &Frame<'_>,
    stamp: Stamp,
    ctx: &mut dyn Ctx,
) {
    let Some(id) = f.product_id.and_then(|p| natives.id(p)) else {
        return ctx.malformed("l2update: unknown product");
    };
    let Some(changes) = &f.changes else {
        return ctx.malformed("l2update: no changes");
    };
    scratch.bids.clear();
    scratch.asks.clear();
    for [side, price, size] in changes {
        let Some(l) = level(price, size) else {
            return ctx.unparsable(id);
        };
        match *side {
            "buy" => scratch.bids.push(l),
            "sell" => scratch.asks.push(l),
            // a level we cannot place: the book would stay wrong silently (the feed has no sequence)
            _ => return ctx.unparsable(id),
        }
    }
    ctx.delta(&BookDelta {
        instrument: id,
        stamp,
        bids: &scratch.bids,
        asks: &scratch.asks,
        marks: Marks::default(),
    });
}
