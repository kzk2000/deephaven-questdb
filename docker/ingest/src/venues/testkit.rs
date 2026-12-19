//! Helpers to test an adapter without a network: a [`Connection`] builder, a recording [`Ctx`] and a replay of
//! frames. Public (not `cfg(test)`) so the integration tests of every adapter can use it.

use super::{Adapter, Connection, Ctx, Limits, Member, Stream, Streams, Venue};
use crate::derive::liquidity::Pair;
use crate::derive::pipeline::PipelineConfig;
use crate::events::{BookDelta, BookSnapshot, Level, Marks, QuoteEvent, Stamp, TradeEvent};
use crate::instrument::{ContractType, Instrument, InstrumentId, Instruments, SizeUnit};
use crate::rows::{Nanos, Side};
use std::sync::Arc;

/// A spot connection of `exchange` over `(stored, native)` symbols with these streams.
pub fn spot_connection(exchange: &str, symbols: &[(&str, &str)], streams: Streams) -> Connection {
    let mut instruments = Instruments::default();
    let members = symbols
        .iter()
        .map(|(symbol, native)| Member {
            id: instruments.add(Instrument {
                exchange: exchange.into(),
                symbol: (*symbol).into(),
                contract_type: ContractType::Spot,
                size_unit: SizeUnit::Base,
                contract_size: 1.0,
            }),
            symbol: (*symbol).into(),
            native: (*native).into(),
            streams,
            pipeline: PipelineConfig::default(),
        })
        .collect();
    Connection {
        exchange: exchange.into(),
        endpoint: "public".into(),
        url: "ws://test.invalid".into(),
        members,
        limits: Limits::default(),
        book_facts: Default::default(),
        options: Default::default(),
        instruments: Arc::new(instruments),
    }
}

/// What an adapter told its context, owned so a test can compare it.
#[derive(Clone, Debug, PartialEq)]
pub enum Recorded {
    Send(String),
    Trade {
        instrument: InstrumentId,
        stamp: Stamp,
        price: f64,
        size: f64,
        side: Side,
        trade_id: Option<String>,
    },
    Quote(QuoteEvent),
    Snapshot {
        instrument: InstrumentId,
        stamp: Stamp,
        bids: Vec<Level>,
        asks: Vec<Level>,
        marks: Marks,
    },
    Delta {
        instrument: InstrumentId,
        stamp: Stamp,
        bids: Vec<Level>,
        asks: Vec<Level>,
        marks: Marks,
    },
    Aggregated {
        instrument: InstrumentId,
        stamp: Stamp,
        sig_figs: u8,
        bids: Vec<Pair>,
        asks: Vec<Pair>,
    },
    Unparsable(InstrumentId),
    Malformed(String),
    Subscribed(InstrumentId, Stream),
    Refused(Option<InstrumentId>, String),
    Alive,
    Resubscribe(InstrumentId),
    Reconnect(String),
}

/// A [`Ctx`] that records everything.
#[derive(Debug, Default)]
pub struct Recorder {
    pub events: Vec<Recorded>,
}

impl Recorder {
    pub fn count(&self, pick: impl Fn(&Recorded) -> bool) -> usize {
        self.events.iter().filter(|e| pick(e)).count()
    }

    pub fn trades(&self) -> usize {
        self.count(|e| matches!(e, Recorded::Trade { .. }))
    }

    pub fn snapshots(&self) -> usize {
        self.count(|e| matches!(e, Recorded::Snapshot { .. }))
    }

    pub fn deltas(&self) -> usize {
        self.count(|e| matches!(e, Recorded::Delta { .. }))
    }

    pub fn quotes(&self) -> usize {
        self.count(|e| matches!(e, Recorded::Quote(_)))
    }

    pub fn malformed(&self) -> usize {
        self.count(|e| matches!(e, Recorded::Malformed(_)))
    }

    /// Text sent so far.
    pub fn sent(&self) -> Vec<&str> {
        self.events
            .iter()
            .filter_map(|e| match e {
                Recorded::Send(t) => Some(t.as_str()),
                _ => None,
            })
            .collect()
    }
}

impl Ctx for Recorder {
    fn send(&mut self, text: String) {
        self.events.push(Recorded::Send(text));
    }
    fn trade(&mut self, e: &TradeEvent<'_>) {
        self.events.push(Recorded::Trade {
            instrument: e.instrument,
            stamp: e.stamp,
            price: e.price,
            size: e.size,
            side: e.side,
            trade_id: e.trade_id.map(str::to_owned),
        });
    }
    fn quote(&mut self, e: &QuoteEvent) {
        self.events.push(Recorded::Quote(*e));
    }
    fn snapshot(&mut self, e: &BookSnapshot<'_>) {
        self.events.push(Recorded::Snapshot {
            instrument: e.instrument,
            stamp: e.stamp,
            bids: e.bids.to_vec(),
            asks: e.asks.to_vec(),
            marks: e.marks,
        });
    }
    fn delta(&mut self, e: &BookDelta<'_>) {
        self.events.push(Recorded::Delta {
            instrument: e.instrument,
            stamp: e.stamp,
            bids: e.bids.to_vec(),
            asks: e.asks.to_vec(),
            marks: e.marks,
        });
    }
    fn aggregated(
        &mut self,
        instrument: InstrumentId,
        sig_figs: u8,
        bids: &[Pair],
        asks: &[Pair],
        stamp: Stamp,
    ) {
        self.events.push(Recorded::Aggregated {
            instrument,
            stamp,
            sig_figs,
            bids: bids.to_vec(),
            asks: asks.to_vec(),
        });
    }
    fn unparsable(&mut self, instrument: InstrumentId) {
        self.events.push(Recorded::Unparsable(instrument));
    }
    fn malformed(&mut self, why: &str) {
        self.events.push(Recorded::Malformed(why.into()));
    }
    fn subscribed(&mut self, instrument: InstrumentId, stream: Stream) {
        self.events.push(Recorded::Subscribed(instrument, stream));
    }
    fn refused(&mut self, instrument: Option<InstrumentId>, reason: &str) {
        self.events
            .push(Recorded::Refused(instrument, reason.into()));
    }
    fn alive(&mut self) {
        self.events.push(Recorded::Alive);
    }
    fn resubscribe(&mut self, instrument: InstrumentId) {
        self.events.push(Recorded::Resubscribe(instrument));
    }
    fn reconnect(&mut self, reason: &str) {
        self.events.push(Recorded::Reconnect(reason.into()));
    }
}

/// A session driven by hand: what a transport does, minus the network.
pub struct Replay {
    pub venue: Box<dyn Venue>,
    pub rec: Recorder,
}

impl Replay {
    /// Connects the adapter and calls `opened`.
    pub fn open(adapter: &dyn Adapter, connection: &Connection) -> Result<Self, String> {
        let mut replay = Self {
            venue: adapter.connect(connection)?,
            rec: Recorder::default(),
        };
        replay.venue.opened(&mut replay.rec);
        Ok(replay)
    }

    pub fn text(&mut self, text: &str, receipt: Nanos) {
        self.venue.text(text, receipt, &mut self.rec);
    }

    pub fn tick(&mut self, now: Nanos) {
        self.venue.tick(now, &mut self.rec);
    }

    pub fn resubscribe(&mut self, instrument: InstrumentId) {
        self.venue.resubscribe(instrument, &mut self.rec);
    }
}
