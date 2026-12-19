//! Venue size units to base coin (port of `SizeSpec` in `docker/cryptofeed/src/perps.py`).

use crate::events::TradeEvent;
use crate::instrument::{ContractType, Instrument};
use crate::rows::{Nanos, Trade};
use compact_str::{CompactString, format_compact};

/// How to turn one instrument's native size into base coin.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct SizeSpec {
    /// Native size times `multiplier` is USD notional and the base size is that over the price.
    inverse: bool,
    /// Native units to base coin (linear) or to USD (inverse); 1 for spot.
    multiplier: f64,
}

impl SizeSpec {
    pub const BASE: Self = Self {
        inverse: false,
        multiplier: 1.0,
    };

    pub fn new(inverse: bool, multiplier: f64) -> Self {
        Self {
            inverse,
            multiplier,
        }
    }

    pub fn of(instrument: &Instrument) -> Self {
        Self {
            inverse: instrument.contract_type == ContractType::Inverse,
            multiplier: instrument.contract_size,
        }
    }

    #[inline]
    pub fn to_base(&self, price: f64, native: f64) -> f64 {
        let value = native * self.multiplier;
        if !self.inverse {
            value
        } else if price != 0.0 {
            value / price
        } else {
            0.0
        }
    }

    /// Dollar notional of a trade: inverse contracts are USD already.
    #[inline]
    pub fn notional_usd(&self, price: f64, native: f64) -> f64 {
        let value = native * self.multiplier;
        if self.inverse { value } else { value * price }
    }

    pub fn is_inverse(&self) -> bool {
        self.inverse
    }
}

/// Gives trades without a venue id a unique `rx-<receipt ns>-<n>` id, once, when they enter.
#[derive(Debug, Default)]
pub struct TradeIds {
    counter: u64,
}

impl TradeIds {
    pub fn trade(&mut self, spec: &SizeSpec, event: &TradeEvent<'_>) -> Trade {
        let trade_id = match event.trade_id {
            Some(id) if !id.is_empty() => CompactString::from(id),
            _ => {
                self.counter += 1;
                rx_id(event.stamp.receipt, self.counter)
            }
        };
        Trade {
            price: event.price,
            size: spec.to_base(event.price, event.size),
            side: event.side,
            trade_id,
            size_native: event.size,
            notional_usd: spec.notional_usd(event.price, event.size),
        }
    }
}

fn rx_id(receipt: Nanos, n: u64) -> CompactString {
    format_compact!("rx-{receipt}-{n}")
}
