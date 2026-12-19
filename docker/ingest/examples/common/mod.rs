//! Shared by the writer examples: a made-up instrument table and row makers. Names are test data only.
#![allow(dead_code)] // each example and the bench use a different part

use ingest::instrument::{ContractType, Instrument, InstrumentId, Instruments, SizeUnit};
use ingest::rows::{BookTop, Liquidity, Quote, Row, RowData, Side, SideLevels, Trade};
use ingest::time::Clock;

pub fn instruments(n: usize) -> (Instruments, Vec<InstrumentId>) {
    let mut all = Instruments::default();
    let ids = (0..n)
        .map(|i| {
            let perp = i % 2 == 1;
            all.add(Instrument {
                exchange: format!("TESTX{}", i % 4),
                symbol: if perp {
                    format!("SYM{i}-USDT-PERP")
                } else {
                    format!("SYM{i}-USD")
                },
                contract_type: if perp {
                    ContractType::Linear
                } else {
                    ContractType::Spot
                },
                size_unit: SizeUnit::Base,
                contract_size: 1.0,
            })
        })
        .collect();
    (all, ids)
}

/// Small deterministic generator (xorshift): no dependency, same sequence every run.
pub struct Rng(pub u64);

impl Rng {
    pub fn bits(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
    pub fn unit(&mut self) -> f64 {
        (self.bits() >> 11) as f64 / (1u64 << 53) as f64
    }
    pub fn below(&mut self, n: usize) -> usize {
        (self.bits() % n as u64) as usize
    }
}

/// The mix of the live service: books and quotes dominate, trades are rarer, liquidity rarest.
pub fn row(rng: &mut Rng, clock: &dyn Clock, ids: &[InstrumentId], trade_no: u64) -> Row {
    let instrument = ids[rng.below(ids.len())];
    let receipt = clock.now_ns();
    let mid = 100.0 + rng.unit();
    let data = match rng.below(100) {
        0..=39 => {
            let sizes: Vec<f64> = (0..40).map(|_| 1.0 + rng.unit()).collect();
            RowData::Book(Box::new(BookTop {
                bids: SideLevels::from_levels((0..20).map(|i| (mid - 0.01 * i as f64, sizes[i]))),
                asks: SideLevels::from_levels(
                    (0..20).map(|i| (mid + 0.01 * (1 + i) as f64, sizes[20 + i])),
                ),
            }))
        }
        40..=79 => RowData::Quote(Quote {
            bid: mid,
            bid_size: 1.0,
            ask: mid + 0.01,
            ask_size: 2.0,
        }),
        80..=94 => RowData::Trade(Trade {
            price: mid,
            size: 0.1,
            side: if rng.below(2) == 0 {
                Side::Buy
            } else {
                Side::Sell
            },
            trade_id: trade_no.to_string().into(),
            size_native: 0.1,
            notional_usd: mid * 0.1,
        }),
        _ => RowData::Liquidity(Box::new(Liquidity {
            bid_levels: 20,
            ask_levels: 20,
            metrics: vec![
                ("mid", Some(mid)),
                ("spread_bps", Some(1.0)),
                ("best_bid", Some(mid)),
                ("best_ask", None),
            ],
        })),
    };
    Row {
        instrument,
        receipt,
        exchange_time: Some(receipt - 1_000_000),
        data,
    }
}

/// `key=value` arguments.
pub fn arg(name: &str, default: &str) -> String {
    let prefix = format!("{name}=");
    std::env::args()
        .find_map(|a| a.strip_prefix(&prefix).map(String::from))
        .unwrap_or_else(|| default.to_string())
}
