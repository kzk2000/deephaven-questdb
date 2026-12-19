//! Coinbase Exchange public WebSocket feed (no authentication), written from
//! <https://docs.cdp.coinbase.com/exchange/websocket-feed/channels> and the recording in `tests/fixtures/coinbase`.
//!
//! * `matches` -> trades. `side` of a match is the MAKER's side (docs: "the `side` field indicates the maker order
//!   side"; checked on the recording: every `ticker.side`, which is the taker's, is the opposite), the table stores
//!   the taker's. `last_match` (sent on every subscribe) is a trade too; the writer's replay guard drops it a second time.
//! * `ticker` -> bbo. It is sent on every match only, so the quote follows trades, as in the Python ingest.
//! * `level2_batch` -> books: one `snapshot` of the WHOLE book (tens of thousands of levels, the subscription ack
//!   calls the channel `level2_50` but 48 % of the recorded changes lie beyond the 50th level), then `l2update`
//!   changes with the new absolute size (0 deletes). No sequence or checksum is documented: [`NoCheck`].
//! * `heartbeat` -> `alive()`. During cancel-only maintenance there are no matches but l2updates and heartbeats go on.
//! * One subscribe message per product, so an invalid product is refused alone.

mod frame;

use super::{Adapter, Connection, Ctx, Natives, Stream, Streams, Venue};
use crate::instrument::{Instrument, InstrumentId};
use crate::rows::Nanos;

pub struct Coinbase;

impl Adapter for Coinbase {
    fn exchange(&self) -> &'static str {
        "COINBASE"
    }

    fn streams(&self) -> Streams {
        Streams::of(&Stream::ALL)
    }

    fn endpoint(&self, _: Stream, _: &Instrument) -> &'static str {
        "public"
    }

    fn connect(&self, connection: &Connection) -> Result<Box<dyn Venue>, String> {
        if let Some(key) = connection.options.keys().next() {
            return Err(format!("COINBASE: unknown option `{key}` (it has none)"));
        }
        Ok(Box::new(Session::new(connection)))
    }
}

pub(super) struct Session {
    natives: Natives,
    scratch: frame::Scratch,
}

impl Session {
    fn new(connection: &Connection) -> Self {
        Self {
            natives: Natives::new(&connection.members),
            scratch: frame::Scratch::default(),
        }
    }

    fn subscribe_text(&self, native: &str, channels: &[&str]) -> String {
        let list = channels
            .iter()
            .map(|c| format!("\"{c}\""))
            .collect::<Vec<_>>()
            .join(",");
        format!(r#"{{"type":"subscribe","product_ids":["{native}"],"channels":[{list}]}}"#)
    }
}

impl Venue for Session {
    fn opened(&mut self, ctx: &mut dyn Ctx) {
        for m in self.natives.members() {
            let mut channels = vec!["heartbeat"];
            if m.streams.has(Stream::Trades) {
                channels.push("matches");
            }
            if m.streams.has(Stream::Bbo) {
                channels.push("ticker");
            }
            if m.streams.has(Stream::Books) {
                channels.push("level2_batch");
            }
            ctx.send(self.subscribe_text(&m.native, &channels));
        }
    }

    fn text(&mut self, text: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        frame::handle(&self.natives, &mut self.scratch, text, receipt, ctx);
    }

    fn resubscribe(&mut self, instrument: InstrumentId, ctx: &mut dyn Ctx) {
        let Some(m) = self.natives.of(instrument) else {
            return;
        };
        let unsub = format!(
            r#"{{"type":"unsubscribe","product_ids":["{}"],"channels":["level2_batch"]}}"#,
            m.native
        );
        ctx.send(unsub);
        ctx.send(self.subscribe_text(&m.native, &["level2_batch"]));
    }
}
