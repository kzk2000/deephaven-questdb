//! Perps liquidity (table `perps_liquidity`): spread, USD depth within N bps of mid and slippage of
//! market orders, from the whole book. Port of `docker/cryptofeed/src/liquidity.py` and
//! `liquidity_callback` in `perps_feeds.py`; the golden values in `tests/golden/` come from that code.
//!
//! * At most one row per interval (1 s) per instrument, triggered by a book update, taken from the
//!   whole book in base coin. A crossed or empty book gives no row; a NULL slippage means the visible
//!   book cannot fill that notional.
//! * Hyperliquid serves 20 levels whatever the aggregation. [`AggBooks`] keeps the latest `nSigFigs`
//!   books and [`extend_side`] appends what lies beyond the raw book, so deep buckets are lower bounds;
//!   the reach columns stay the raw book's and the row's receipt is the newest input's.

use super::convert::SizeSpec;
use crate::book::BookView;
use crate::events::Stamp;
use crate::instrument::InstrumentId;
use crate::rows::{Liquidity, Nanos, Row, RowData};

pub const DEPTH_BPS: [u32; 8] = [1, 2, 3, 5, 10, 25, 50, 100];
pub const SLIPPAGE_NOTIONALS: [u32; 7] = [
    10_000, 50_000, 100_000, 250_000, 500_000, 1_000_000, 5_000_000,
];

/// The DOUBLE columns in table order (`LIQUIDITY_DOUBLE_COLUMNS` in `liquidity.py`).
pub const COLUMNS: [&str; 36] = [
    "mid",
    "best_bid",
    "best_ask",
    "spread_bps",
    "bid_reach_bps",
    "ask_reach_bps",
    "bid_usd_1bp",
    "bid_usd_2bp",
    "bid_usd_3bp",
    "bid_usd_5bp",
    "bid_usd_10bp",
    "bid_usd_25bp",
    "bid_usd_50bp",
    "bid_usd_100bp",
    "ask_usd_1bp",
    "ask_usd_2bp",
    "ask_usd_3bp",
    "ask_usd_5bp",
    "ask_usd_10bp",
    "ask_usd_25bp",
    "ask_usd_50bp",
    "ask_usd_100bp",
    "buy_slip_bps_10k",
    "buy_slip_bps_50k",
    "buy_slip_bps_100k",
    "buy_slip_bps_250k",
    "buy_slip_bps_500k",
    "buy_slip_bps_1m",
    "buy_slip_bps_5m",
    "sell_slip_bps_10k",
    "sell_slip_bps_50k",
    "sell_slip_bps_100k",
    "sell_slip_bps_250k",
    "sell_slip_bps_500k",
    "sell_slip_bps_1m",
    "sell_slip_bps_5m",
];

/// A price and its size in base coin.
pub type Pair = (f64, f64);

/// Metrics of one book, `None` for an empty or crossed one. Both sides are best first, sizes in base coin
/// and `> 0` (use [`prepare_side`]). `raw_reach` is `(lowest bid, highest ask)` of the venue's own book
/// when the sides were extended with aggregated books.
pub fn compute(bids: &[Pair], asks: &[Pair], raw_reach: Option<(f64, f64)>) -> Option<Liquidity> {
    let (&(best_bid, _), &(best_ask, _)) = (bids.first()?, asks.first()?);
    if best_bid >= best_ask || best_bid <= 0.0 {
        return None;
    }
    let mid = (best_bid + best_ask) / 2.0;
    let bid_distance = |price: f64| (mid - price) / mid * 1e4;
    let ask_distance = |price: f64| (price - mid) / mid * 1e4;
    let (bid_last, ask_last) = (bids[bids.len() - 1].0, asks[asks.len() - 1].0);
    let (bid_reach, ask_reach) = match raw_reach {
        Some((low, high)) => (bid_distance(low), ask_distance(high)),
        None => (bid_distance(bid_last), ask_distance(ask_last)),
    };

    let mut metrics: Vec<(&'static str, Option<f64>)> = Vec::with_capacity(COLUMNS.len());
    let mut put = |value: Option<f64>| metrics.push((COLUMNS[metrics.len()], value));
    put(Some(mid));
    put(Some(best_bid));
    put(Some(best_ask));
    put(Some((best_ask - best_bid) / mid * 1e4));
    put(Some(bid_reach));
    put(Some(ask_reach));
    depth_usd(bids, &bid_distance, &mut put);
    depth_usd(asks, &ask_distance, &mut put);
    for notional in SLIPPAGE_NOTIONALS {
        put(walk(asks, f64::from(notional)).map(|fill| (fill - mid) / mid * 1e4));
    }
    for notional in SLIPPAGE_NOTIONALS {
        put(walk(bids, f64::from(notional)).map(|fill| (mid - fill) / mid * 1e4));
    }
    Some(Liquidity {
        bid_levels: bids.len() as i64,
        ask_levels: asks.len() as i64,
        metrics,
    })
}

/// Cumulative notional within each bps bucket (levels at a distance `<= n`).
fn depth_usd(side: &[Pair], distance: &impl Fn(f64) -> f64, put: &mut impl FnMut(Option<f64>)) {
    let mut buckets = DEPTH_BPS.iter().map(|&n| f64::from(n)).peekable();
    let mut cumulative = 0.0;
    let mut taken = 0;
    // distances ascend along the book, so one pass fills every bucket
    let mut out = [0.0f64; DEPTH_BPS.len()];
    let mut index = 0;
    while let Some(&limit) = buckets.peek() {
        while taken < side.len() && distance(side[taken].0) <= limit {
            cumulative += side[taken].0 * side[taken].1;
            taken += 1;
        }
        out[index] = cumulative;
        index += 1;
        buckets.next();
    }
    for value in out {
        put(Some(value));
    }
}

/// Average fill price of a market order for `notional` USD, `None` if the book is too thin.
fn walk(side: &[Pair], notional: f64) -> Option<f64> {
    let mut spent = 0.0;
    let mut quantity = 0.0;
    for &(price, size) in side {
        let level = price * size;
        if spent + level >= notional {
            quantity += (notional - spent) / price;
            return Some(notional / quantity);
        }
        spent += level;
        quantity += size;
    }
    None
}

/// Keeps live levels (size > 0) and sorts best first (`bid`: highest price first).
pub fn prepare_side(levels: &mut Vec<Pair>, bid: bool) {
    levels.retain(|&(_, size)| size > 0.0);
    if bid {
        levels.sort_unstable_by(|a, b| b.0.total_cmp(&a.0));
    } else {
        levels.sort_unstable_by(|a, b| a.0.total_cmp(&b.0));
    }
}

/// Price width of one aggregated level when a venue rounds to `sig_figs` significant figures.
pub fn bucket_step(price: f64, sig_figs: u8) -> f64 {
    10f64.powi(price.log10().floor() as i32 - i32::from(sig_figs) + 1)
}

/// Appends the part of an aggregated side that lies beyond the finer side's last level.
///
/// Aggregated levels are labelled with the edge of their bucket farthest from the mid (bids round down:
/// bucket `[p, p + step)`; asks round up: `(p - step, p]`). A bucket straddling the finer side's last
/// level contributes only what the finer side did not already count, at its label price (the far end of
/// its range, so depth within N bps is never overstated). The result is unsorted.
pub fn extend_side(side: &mut Vec<Pair>, aggregated: &[Pair], step: f64, bid: bool) {
    let original = side.len();
    if original == 0 || aggregated.is_empty() {
        return;
    }
    let edge = side.iter().map(|p| p.0).fold(
        if bid {
            f64::INFINITY
        } else {
            f64::NEG_INFINITY
        },
        |a, b| {
            if bid { a.min(b) } else { a.max(b) }
        },
    );
    let tol = step * 1e-9;
    for &(price, size) in aggregated {
        let inside = |p: f64| {
            if bid {
                p >= price - tol && p < price + step - tol
            } else {
                p > price - step + tol && p <= price + tol
            }
        };
        if (bid && price >= edge - tol) || (!bid && price <= edge + tol) {
            continue;
        }
        let covered: f64 = side[..original]
            .iter()
            .filter(|l| inside(l.0))
            .map(|l| l.1)
            .sum();
        let remainder = size - covered;
        if remainder > 0.0 {
            side.push((price, remainder));
        }
    }
}

struct Aggregated {
    sig_figs: u8,
    /// Arrival time of the book, for the age limit.
    arrived: Nanos,
    receipt: Nanos,
    bids: Vec<Pair>,
    asks: Vec<Pair>,
}

/// Latest aggregated books of one instrument (venue `nSigFigs` subscriptions). Entries older than the
/// maximum age are ignored, so a stalled subscription degrades to the raw book.
pub struct AggBooks {
    max_age: Nanos,
    books: Vec<Aggregated>,
}

impl AggBooks {
    pub fn new(max_age: Nanos) -> Self {
        Self {
            max_age,
            books: Vec::new(),
        }
    }

    /// Stores the book of the `sig_figs` subscription (native sizes), replacing the previous one.
    pub fn update(
        &mut self,
        sig_figs: u8,
        bids: &[Pair],
        asks: &[Pair],
        receipt: Nanos,
        now: Nanos,
    ) {
        let slot = match self.books.iter().position(|b| b.sig_figs == sig_figs) {
            Some(i) => &mut self.books[i],
            None => {
                self.books.push(Aggregated {
                    sig_figs,
                    arrived: now,
                    receipt,
                    bids: Vec::new(),
                    asks: Vec::new(),
                });
                let last = self.books.len() - 1;
                &mut self.books[last]
            }
        };
        slot.arrived = now;
        slot.receipt = receipt;
        slot.bids.clear();
        slot.bids.extend_from_slice(bids);
        slot.asks.clear();
        slot.asks.extend_from_slice(asks);
    }

    /// Extends both sides (native sizes) with every fresh book, finest first. Returns the newest
    /// receipt of the books used.
    pub fn extend(&self, bids: &mut Vec<Pair>, asks: &mut Vec<Pair>, now: Nanos) -> Option<Nanos> {
        let mut fresh: Vec<&Aggregated> = self
            .books
            .iter()
            .filter(|b| now - b.arrived <= self.max_age)
            .collect();
        fresh.sort_unstable_by_key(|b| std::cmp::Reverse(b.sig_figs));
        let mut newest = None;
        for book in fresh {
            newest = newest.max(Some(book.receipt));
            let best_bid = bids.iter().map(|p| p.0).fold(f64::NEG_INFINITY, f64::max);
            let best_ask = asks.iter().map(|p| p.0).fold(f64::INFINITY, f64::min);
            let step = bucket_step((best_bid + best_ask) / 2.0, book.sig_figs);
            extend_side(bids, &book.bids, step, true);
            extend_side(asks, &book.asks, step, false);
        }
        newest
    }
}

/// Throttled liquidity rows of one instrument.
pub struct LiquidityRows {
    instrument: InstrumentId,
    spec: SizeSpec,
    interval: Nanos,
    last_emit: Option<Nanos>,
    bids: Vec<Pair>,
    asks: Vec<Pair>,
}

impl LiquidityRows {
    pub fn new(instrument: InstrumentId, spec: SizeSpec, interval: Nanos) -> Self {
        Self {
            instrument,
            spec,
            interval,
            last_emit: None,
            bids: Vec::new(),
            asks: Vec::new(),
        }
    }

    /// The book was crossed and is uncrossed: the next row is not throttled.
    pub fn on_recovered(&mut self) {
        self.last_emit = None;
    }

    /// A book update at `stamp.receipt`; `now` is the same clock (used for the throttle and the age
    /// of aggregated books).
    pub fn on_book(
        &mut self,
        view: &BookView<'_>,
        stamp: Stamp,
        deep: Option<&AggBooks>,
    ) -> Option<Row> {
        let now = stamp.receipt;
        // a `now` before the last row (the clock was set back) is an open interval
        if self
            .last_emit
            .is_some_and(|last| now >= last && now - last < self.interval)
        {
            return None;
        }
        self.last_emit = Some(now);
        self.bids.clear();
        self.bids.extend(
            view.bids_best_first()
                .map(|l| (l.price.to_f64(), l.size.to_f64())),
        );
        self.asks.clear();
        self.asks.extend(
            view.asks_best_first()
                .map(|l| (l.price.to_f64(), l.size.to_f64())),
        );
        let mut receipt = stamp.receipt;
        let mut raw_reach = None;
        if let (Some(deep), Some(low), Some(high)) = (deep, self.bids.last(), self.asks.last()) {
            raw_reach = Some((low.0, high.0));
            if let Some(newest) = deep.extend(&mut self.bids, &mut self.asks, now) {
                receipt = receipt.max(newest);
            }
        }
        for side in [&mut self.bids, &mut self.asks] {
            for pair in side.iter_mut() {
                pair.1 = self.spec.to_base(pair.0, pair.1);
            }
        }
        prepare_side(&mut self.bids, true);
        prepare_side(&mut self.asks, false);
        let liquidity = compute(&self.bids, &self.asks, raw_reach)?;
        Some(Row {
            instrument: self.instrument,
            receipt,
            exchange_time: stamp.exchange,
            data: RowData::Liquidity(Box::new(liquidity)),
        })
    }
}
