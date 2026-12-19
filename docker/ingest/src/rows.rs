//! The rows handed from the feeds to the writer, one type per market data table.
//!
//! Sizes are in base coin. The writer adds `timestamp` (its stamp) and the instrument columns.

use crate::instrument::InstrumentId;
use compact_str::CompactString;

/// Nanoseconds since the Unix epoch.
pub type Nanos = i64;

#[derive(Clone, Debug, PartialEq)]
pub struct Row {
    pub instrument: InstrumentId,
    /// Host time at which the (newest) message behind this row was received.
    pub receipt: Nanos,
    /// Venue time, if the message carries one.
    pub exchange_time: Option<Nanos>,
    pub data: RowData,
}

#[derive(Clone, Debug, PartialEq)]
pub enum RowData {
    Trade(Trade),
    Quote(Quote),
    Book(Box<BookTop>),
    Liquidity(Box<Liquidity>),
}

/// Side of the taker.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Side {
    Buy,
    Sell,
}

/// Table `trades`.
#[derive(Clone, Debug, PartialEq)]
pub struct Trade {
    pub price: f64,
    pub size: f64,
    pub side: Side,
    /// Never empty: a venue without trade ids gets a unique `rx-...` id when the trade is received.
    pub trade_id: CompactString,
    /// Size as the venue reports it, in the instrument's `size_unit`.
    pub size_native: f64,
    pub notional_usd: f64,
}

/// Table `bbo`.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Quote {
    pub bid: f64,
    pub bid_size: f64,
    pub ask: f64,
    pub ask_size: f64,
}

/// Table `orderbooks`: the top levels, best first.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct BookTop {
    pub bids: SideLevels,
    pub asks: SideLevels,
}

/// `n` prices followed by their `n` sizes, the memory layout of the `DOUBLE[][]` column.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct SideLevels(Vec<f64>);

impl SideLevels {
    pub fn from_levels(levels: impl ExactSizeIterator<Item = (f64, f64)> + Clone) -> Self {
        let mut flat = Vec::with_capacity(levels.len() * 2);
        flat.extend(levels.clone().map(|(price, _)| price));
        flat.extend(levels.map(|(_, size)| size));
        Self(flat)
    }

    /// Number of levels.
    pub fn len(&self) -> usize {
        self.0.len() / 2
    }

    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    /// Prices, then sizes.
    pub fn as_flat(&self) -> &[f64] {
        &self.0
    }
}

/// Table `perps_liquidity`. The column names live next to the maths that fills them.
#[derive(Clone, Debug, PartialEq)]
pub struct Liquidity {
    pub bid_levels: i64,
    pub ask_levels: i64,
    /// `(column, value)` in table order; `None` is stored as NULL (book too thin).
    pub metrics: Vec<(&'static str, Option<f64>)>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn side_levels_store_prices_then_sizes() {
        let side = SideLevels::from_levels([(100.0, 1.0), (99.0, 2.0)].into_iter());
        assert_eq!(side.as_flat(), [100.0, 99.0, 1.0, 2.0]);
        assert_eq!(side.len(), 2);
    }
}
