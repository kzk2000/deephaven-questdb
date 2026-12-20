//! The dummy venue of `tests/venue_contract.rs`, shared with the transport tests (protocol: JSON lines, see there).

use ingest::book::rules::{Integrity, PrevEqualsLast};
use ingest::decimal::Decimal;
use ingest::events::{BookDelta, BookSnapshot, Level, Marks, QuoteEvent, Stamp, TradeEvent};
use ingest::instrument::{Instrument, InstrumentId};
use ingest::rows::{Nanos, Side};
use ingest::venues::{Adapter, Connection, Ctx, Natives, Stream, Streams, Venue};
use serde_json::Value;

pub struct Dummy {
    /// Its book channel sends snapshots only.
    pub snapshots_only: bool,
}

pub static DUMMY: Dummy = Dummy {
    snapshots_only: false,
};

/// The same venue, declared as one whose book channel sends snapshots only.
pub static DUMMY_SNAPSHOTS: Dummy = Dummy {
    snapshots_only: true,
};
impl Adapter for Dummy {
    fn exchange(&self) -> &'static str {
        "DUMMY"
    }
    fn streams(&self) -> Streams {
        Streams::of(&Stream::ALL)
    }
    fn endpoint(&self, stream: Stream, _: &Instrument) -> &'static str {
        if stream == Stream::Trades {
            "market"
        } else {
            "public"
        }
    }
    fn snapshots_only(&self) -> bool {
        self.snapshots_only
    }
    fn integrity(&self, _: &Instrument) -> Box<dyn Integrity + Send> {
        Box::new(PrevEqualsLast::default())
    }
    fn connect(&self, c: &Connection) -> Result<Box<dyn Venue>, String> {
        Ok(Box::new(Session {
            natives: Natives::new(&c.members),
            bids: vec![],
            asks: vec![],
        }))
    }
}

struct Session {
    natives: Natives,
    // scratch, reused for every frame
    bids: Vec<Level>,
    asks: Vec<Level>,
}

fn level(pair: &Value) -> Option<Level> {
    let price = Decimal::parse(pair[0].as_str()?).ok()?;
    let size = Decimal::parse(pair[1].as_str()?).ok()?;
    Some(Level::new(price, size))
}

fn levels(v: &Value, out: &mut Vec<Level>) -> bool {
    out.clear();
    let Some(list) = v.as_array() else {
        return false;
    };
    for pair in list {
        match level(pair) {
            Some(l) => out.push(l),
            None => return false,
        }
    }
    true
}

impl Venue for Session {
    fn opened(&mut self, ctx: &mut dyn Ctx) {
        for m in self.natives.members() {
            ctx.send(format!(r#"{{"op":"sub","p":"{}"}}"#, m.native));
        }
    }

    fn text(&mut self, text: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        let Ok(v) = serde_json::from_str::<Value>(text) else {
            return ctx.malformed("not json");
        };
        let stamp = Stamp {
            exchange: None,
            receipt,
        };
        let kind = v["t"].as_str().unwrap_or("");
        if kind == "hb" {
            return ctx.alive();
        }
        let Some(id) = v["p"].as_str().and_then(|p| self.natives.id(p)) else {
            return ctx.malformed("unknown product");
        };
        match kind {
            "sub" => ctx.subscribed(id, Stream::Books),
            "err" => ctx.refused(Some(id), v["msg"].as_str().unwrap_or("?")),
            "trade" => {
                let (Some(price), Some(size)) = (v["px"].as_f64(), v["sz"].as_f64()) else {
                    return ctx.malformed("trade");
                };
                let side = if v["side"] == "buy" {
                    Side::Buy
                } else {
                    Side::Sell
                };
                ctx.trade(&TradeEvent {
                    instrument: id,
                    stamp,
                    price,
                    size,
                    side,
                    trade_id: v["id"].as_str(),
                });
            }
            "quote" => ctx.quote(&QuoteEvent {
                instrument: id,
                stamp,
                bid: v["bid"].as_f64().unwrap_or(0.0),
                bid_size: 1.0,
                ask: v["ask"].as_f64().unwrap_or(0.0),
                ask_size: 1.0,
            }),
            "book" => {
                if !(levels(&v["bids"], &mut self.bids) && levels(&v["asks"], &mut self.asks)) {
                    return ctx.unparsable(id);
                }
                let marks = Marks {
                    seq: v["seq"].as_u64(),
                    prev_seq: v["prev"].as_u64(),
                    checksum: None,
                };
                if v["snap"] == true {
                    ctx.snapshot(&BookSnapshot {
                        instrument: id,
                        stamp,
                        bids: &self.bids,
                        asks: &self.asks,
                        marks,
                    });
                } else {
                    ctx.delta(&BookDelta {
                        instrument: id,
                        stamp,
                        bids: &self.bids,
                        asks: &self.asks,
                        marks,
                    });
                }
            }
            _ => ctx.malformed("unknown type"),
        }
    }

    fn resubscribe(&mut self, id: InstrumentId, ctx: &mut dyn Ctx) {
        if let Some(m) = self.natives.of(id) {
            ctx.send(format!(r#"{{"op":"sub","p":"{}"}}"#, m.native));
        }
    }
}
