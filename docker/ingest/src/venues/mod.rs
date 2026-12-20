//! The venue adapter contract: protocol only, no I/O, no clock, no QuestDB.
//!
//! ```text
//! transport task --opened / text+receipt / tick / ping / resubscribe / closed--> dyn Venue --events--> dyn Ctx
//!                <------------ send text, trade, quote, snapshot, delta, subscribed, refused ----------'
//! ```
//!
//! # How an adapter is written
//!
//! One folder `src/venues/<name>/` with one unit struct implementing [`Adapter`] (what the exchange *is*) and
//! one struct implementing [`Venue`] (the session of *one connection*), plus a fixture under
//! `tests/fixtures/<name>/` and one line in [`Registry::builtin`]. Nothing else changes.
//!
//! 1. `Adapter::exchange` is the stored upper-case name, `streams` what the venue offers, `endpoint` maps
//!    (stream, instrument) to an endpoint key of `config/exchanges/<name>.yaml` (`connection.endpoints`).
//! 2. `Adapter::connect` receives a [`Connection`] (url, members with stored and native names and the streams
//!    enabled for each, limits) and returns a `Box<dyn Venue>`; an invalid member is an `Err`.
//! 3. `Venue::opened` sends the subscribe messages with `ctx.send` (the transport paces them to
//!    `limits.messages_per_second`); `Venue::text` parses one frame and calls `ctx.trade/quote/snapshot/delta`.
//!    The receipt time is given: put it in every [`Stamp`], never read a clock.
//! 4. Native symbol -> [`InstrumentId`] with [`Natives`]. Parse into reused scratch `Vec<Level>`s.
//! 5. A level that does not parse: `ctx.unparsable(id)` (the book is invalid, nothing is published, the
//!    symbol is resubscribed). A frame that does not parse: `ctx.malformed(why)` (counted, logged rate limited).
//!    Never panic, never skip silently.
//! 6. Sequence or checksum rules are an [`Integrity`] returned by `Adapter::integrity`; the transport applies it
//!    inside the book and calls `Venue::resubscribe(id)` (after a backoff) when a book became invalid.
//! 7. Tell the transport about the venue's answers: `ctx.subscribed`, `ctx.refused` (only that symbol is
//!    disabled), `ctx.alive()` for frames that prove the feed is up but carry no data (heartbeats).
//! 8. Test: feed the recorded frames with [`testkit::Replay`], assert counts, sequence continuity and a few literal
//!    events (see `tests/venue_contract.rs` for a complete dummy venue).

pub mod binance_futures;
pub mod bitstamp;
pub mod bybit;
pub mod coinbase;
mod common;
pub mod deribit;
pub mod hyperliquid;
pub mod iso;
pub mod kraken;
pub mod okx;
pub mod testkit;

use crate::book::BookView;
use crate::book::rules::{Integrity, Verdict};
use crate::config::BookFacts;
use crate::derive::liquidity::Pair;
use crate::derive::pipeline::PipelineConfig;
use crate::events::{BookDelta, BookSnapshot, Marks, QuoteEvent, Stamp, TradeEvent};
use crate::instrument::{Instrument, InstrumentId, Instruments};
use crate::rows::Nanos;
use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

/// What a feed carries. Liquidity is derived from `Books`, it is not a stream.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum Stream {
    Trades,
    Bbo,
    Books,
}

impl Stream {
    pub const ALL: [Stream; 3] = [Self::Trades, Self::Bbo, Self::Books];

    pub fn name(self) -> &'static str {
        match self {
            Self::Trades => "trades",
            Self::Bbo => "bbo",
            Self::Books => "books",
        }
    }
}

/// A set of streams.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Streams(u8);

impl Streams {
    pub const NONE: Self = Self(0);

    pub fn of(streams: &[Stream]) -> Self {
        streams.iter().fold(Self::NONE, |s, &x| s.with(x))
    }

    pub fn with(self, stream: Stream) -> Self {
        Self(self.0 | 1 << stream as u8)
    }

    pub fn has(self, stream: Stream) -> bool {
        self.0 & (1 << stream as u8) != 0
    }

    pub fn is_empty(self) -> bool {
        self.0 == 0
    }

    pub fn iter(self) -> impl Iterator<Item = Stream> {
        Stream::ALL.into_iter().filter(move |s| self.has(*s))
    }
}

/// One instrument on one connection.
#[derive(Clone, Debug)]
pub struct Member {
    pub id: InstrumentId,
    /// Stored symbol, e.g. `BTC-USD`.
    pub symbol: String,
    /// The venue's name for it, from the symbol rule of the exchange file.
    pub native: String,
    /// The streams of this instrument that belong to this connection (the others route elsewhere).
    pub streams: Streams,
    /// What to derive from the events (depth, conflation, bbo, liquidity), after `Adapter::tune`.
    pub pipeline: PipelineConfig,
}

/// Limits and timers of the exchange file, never hard-coded in an adapter.
#[derive(Clone, Debug)]
pub struct Limits {
    pub max_symbols_per_connection: usize,
    /// Subscribe rate; `None` = unlimited.
    pub messages_per_second: Option<f64>,
    /// Application ping, if the venue wants one: `Venue::ping` is called this often.
    pub ping_interval: Option<Duration>,
    /// Heartbeats the adapter asks the venue for (Deribit `public/set_heartbeat`).
    pub heartbeat_interval: Option<Duration>,
    /// No data for this long: reconnect. Pongs and acks are not data.
    pub silence_timeout: Duration,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            max_symbols_per_connection: 100,
            messages_per_second: None,
            ping_interval: None,
            heartbeat_interval: None,
            silence_timeout: Duration::from_secs(30),
        }
    }
}

/// Everything one connection needs.
#[derive(Clone, Debug)]
pub struct Connection {
    /// Stored exchange name.
    pub exchange: String,
    /// Key in `connection.endpoints`.
    pub endpoint: String,
    pub url: String,
    pub members: Vec<Member>,
    pub limits: Limits,
    /// `books:` of the exchange file (levels, aggregated sig figs, depths): facts the adapter must not hard-code.
    pub book_facts: BookFacts,
    pub instruments: Arc<Instruments>,
}

/// What an exchange is: static facts and the factory for connection sessions.
pub trait Adapter: Send + Sync {
    /// Stored name, upper case.
    fn exchange(&self) -> &'static str;

    /// The streams the venue offers.
    fn streams(&self) -> Streams;

    /// Key of `connection.endpoints` that serves this stream of this instrument (Binance market / public,
    /// Bybit linear / inverse). Instruments with the same key share connections.
    fn endpoint(&self, stream: Stream, instrument: &Instrument) -> &'static str;

    /// True when the venue's book channel sends full snapshots only, on its own schedule (Binance `depth20`,
    /// Hyperliquid `l2Book`, Bitstamp): there is no subscribe-then-snapshot exchange to wait for, so the transport
    /// does not ask again for a book that stays silent.
    fn snapshots_only(&self) -> bool {
        false
    }

    /// The integrity rule of one book (sequence or checksum). Default: none.
    fn integrity(&self, _instrument: &Instrument) -> Box<dyn Integrity + Send> {
        Box::new(crate::book::rules::NoCheck)
    }

    /// Venue specifics of the derivation (book depth kept, crossed rules, buffering before a REST snapshot).
    fn tune(&self, config: PipelineConfig, _facts: &BookFacts) -> PipelineConfig {
        config
    }

    /// Contract sizes from the body of `connection.instruments_url` (`ContractSize::FromInstruments`): native
    /// name and size. The app fetches the URL with retries; a symbol missing from the list is disabled alone.
    fn contract_sizes(&self, _body: &str) -> Result<Vec<(String, f64)>, String> {
        Err("this exchange has no instrument list".into())
    }

    /// The session of one connection. `Err` = invalid members, reported before any connect.
    fn connect(&self, connection: &Connection) -> Result<Box<dyn Venue>, String>;
}

/// The session of one connection. All calls come from the one task that owns it.
pub trait Venue: Send {
    /// The socket is open (also after a reconnect): send the subscribe messages.
    fn opened(&mut self, ctx: &mut dyn Ctx);

    /// One text frame; `receipt` was taken right after it was read.
    fn text(&mut self, text: &str, receipt: Nanos, ctx: &mut dyn Ctx);

    /// About once a second: venue timers (a token refresh, a periodic resubscribe).
    fn tick(&mut self, _now: Nanos, _ctx: &mut dyn Ctx) {}

    /// Every `limits.ping_interval`: send the application ping.
    fn ping(&mut self, _ctx: &mut dyn Ctx) {}

    /// Subscribe the book of this instrument again (the pipeline was reset): a new snapshot must follow.
    fn resubscribe(&mut self, _instrument: InstrumentId, _ctx: &mut dyn Ctx) {}

    /// A binary frame (none of the exchanges sends one today; the default counts it as malformed).
    fn binary(&mut self, _receipt: Nanos, ctx: &mut dyn Ctx) {
        ctx.malformed("unexpected binary frame");
    }

    /// The socket is gone; forget per-connection state.
    fn closed(&mut self) {}
}

/// What the transport offers an adapter. Events are borrowed for the call: the transport turns them into rows.
pub trait Ctx {
    /// Queue a text frame; the transport paces and sends it.
    fn send(&mut self, text: String);

    fn trade(&mut self, event: &TradeEvent<'_>);
    fn quote(&mut self, event: &QuoteEvent);
    fn snapshot(&mut self, event: &BookSnapshot<'_>);
    fn delta(&mut self, event: &BookDelta<'_>);
    /// A Hyperliquid style aggregated book (`sig_figs`), native sizes: it extends the liquidity reach. `stamp.exchange`
    /// is the venue time of its push: the liquidity row of a raw book with the same time waits for it.
    fn aggregated(
        &mut self,
        instrument: InstrumentId,
        sig_figs: u8,
        bids: &[Pair],
        asks: &[Pair],
        stamp: Stamp,
    );

    /// A level of this instrument's message did not parse: the book is invalid and resubscribed.
    fn unparsable(&mut self, instrument: InstrumentId);
    /// A frame did not parse or was not understood. Counted, logged rate limited.
    fn malformed(&mut self, why: &str);

    /// The venue confirmed this stream of this instrument.
    fn subscribed(&mut self, instrument: InstrumentId, stream: Stream);
    /// The venue refused: `None` = the whole subscription. The symbol is flagged `refused` (shown in `ingest_stats`)
    /// and is not asked for again on this socket; the flag is cleared when its data arrives or the next
    /// subscribe is confirmed, and the next connection subscribes it again.
    fn refused(&mut self, instrument: Option<InstrumentId>, reason: &str);
    /// The frame proves the feed is up without carrying new data (a heartbeat, or every snapshot of a venue whose
    /// book is snapshots only): resets the watchdog and the reconnect backoff. A snapshot passed to `snapshot()`
    /// alone is not live data.
    fn alive(&mut self);
    /// Resubscribe this instrument's book (the venue said so); same path as an invalid book.
    fn resubscribe(&mut self, instrument: InstrumentId);
    /// Drop the connection and connect again.
    fn reconnect(&mut self, reason: &str);
}

/// `Box<dyn Integrity>` is an `Integrity`, so a `Pipeline` can be built from an adapter's choice.
impl Integrity for Box<dyn Integrity + Send> {
    fn on_snapshot(&mut self, marks: &Marks) {
        (**self).on_snapshot(marks);
    }
    fn check_delta(&mut self, marks: &Marks) -> Verdict {
        (**self).check_delta(marks)
    }
    fn verify(&mut self, view: &BookView<'_>, marks: &Marks) -> bool {
        (**self).verify(view, marks)
    }
    fn reset(&mut self) {
        (**self).reset();
    }
}

/// Native symbol -> instrument of one connection, for a frame's product field.
#[derive(Debug, Default)]
pub struct Natives(HashMap<Box<str>, usize>, Vec<Member>);

impl Natives {
    pub fn new(members: &[Member]) -> Self {
        let map = members
            .iter()
            .enumerate()
            .map(|(i, m)| (m.native.as_str().into(), i))
            .collect();
        Self(map, members.to_vec())
    }

    pub fn get(&self, native: &str) -> Option<&Member> {
        self.0.get(native).map(|&i| &self.1[i])
    }

    pub fn id(&self, native: &str) -> Option<InstrumentId> {
        self.get(native).map(|m| m.id)
    }

    pub fn members(&self) -> &[Member] {
        &self.1
    }

    /// The member of this instrument.
    pub fn of(&self, id: InstrumentId) -> Option<&Member> {
        self.1.iter().find(|m| m.id == id)
    }
}

/// Exchange name -> adapter. Production: [`Registry::builtin`]; tests add their own adapters.
#[derive(Default)]
pub struct Registry(Vec<&'static dyn Adapter>);

impl Registry {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn with(mut self, adapter: &'static dyn Adapter) -> Self {
        self.0.push(adapter);
        self
    }

    /// Every adapter of the service: one line per exchange.
    pub fn builtin() -> Self {
        Self::new()
            .with(&binance_futures::BINANCE_FUTURES)
            .with(&bitstamp::BITSTAMP)
            .with(&bybit::BYBIT)
            .with(&coinbase::Coinbase)
            .with(&deribit::DERIBIT)
            .with(&hyperliquid::HYPERLIQUID)
            .with(&kraken::KRAKEN)
            .with(&okx::OKX)
    }

    pub fn get(&self, exchange: &str) -> Option<&'static dyn Adapter> {
        self.0.iter().copied().find(|a| a.exchange() == exchange)
    }

    pub fn exchanges(&self) -> impl Iterator<Item = &'static str> + '_ {
        self.0.iter().map(|a| a.exchange())
    }
}
