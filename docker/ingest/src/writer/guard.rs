//! The replay guard: a trade whose id was already written is dropped.
//!
//! A venue resends trades on every subscribe (Coinbase repeats `last_match`) and a resend gets a new stamp, which
//! the table's DEDUP cannot see. The guard keeps the newest ids of each instrument; a busy venue therefore never
//! pushes out the last trade of a quiet symbol.

use crate::instrument::InstrumentId;
use compact_str::CompactString;
use std::collections::{HashSet, VecDeque};

#[derive(Default)]
struct IdSet {
    ids: HashSet<CompactString>,
    order: VecDeque<CompactString>,
}

pub struct TradeGuard {
    per_instrument: usize,
    sets: Vec<IdSet>,
}

/// Ids this service makes up for trades without a venue id: unique by construction, nothing to guard.
const RECEIVED_PREFIX: &str = "rx-";

impl TradeGuard {
    pub fn new(instruments: usize, per_instrument: usize) -> Self {
        Self {
            per_instrument: per_instrument.max(1),
            sets: (0..instruments).map(|_| IdSet::default()).collect(),
        }
    }

    pub fn seen(&self, instrument: InstrumentId, trade_id: &str) -> bool {
        self.sets
            .get(instrument.index())
            .is_some_and(|s| s.ids.contains(trade_id))
    }

    /// Remember an id once its row is accepted. The oldest id of the instrument leaves when the set is full.
    pub fn remember(&mut self, instrument: InstrumentId, trade_id: &str) {
        if trade_id.starts_with(RECEIVED_PREFIX) {
            return;
        }
        let cap = self.per_instrument;
        let Some(set) = self.sets.get_mut(instrument.index()) else {
            return;
        };
        let id = CompactString::new(trade_id);
        if !set.ids.insert(id.clone()) {
            return;
        }
        set.order.push_back(id);
        if set.order.len() > cap
            && let Some(old) = set.order.pop_front()
        {
            set.ids.remove(&old);
        }
    }

    /// Ids held for one instrument.
    pub fn len(&self, instrument: InstrumentId) -> usize {
        self.sets.get(instrument.index()).map_or(0, |s| s.ids.len())
    }

    pub fn is_empty(&self) -> bool {
        self.sets.iter().all(|s| s.ids.is_empty())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::instrument::{ContractType, Instrument, Instruments, SizeUnit};

    fn two() -> (Instruments, InstrumentId, InstrumentId) {
        let mut all = Instruments::default();
        let mk = |symbol: &str| Instrument {
            exchange: "COINBASE".into(),
            symbol: symbol.into(),
            contract_type: ContractType::Spot,
            size_unit: SizeUnit::Base,
            contract_size: 1.0,
        };
        let a = all.add(mk("BTC-USD"));
        let b = all.add(mk("ETH-USD"));
        (all, a, b)
    }

    #[test]
    fn a_remembered_id_is_seen_only_for_its_instrument() {
        let (all, a, b) = two();
        let mut g = TradeGuard::new(all.len(), 10);
        assert!(!g.seen(a, "1"));
        g.remember(a, "1");
        assert!(g.seen(a, "1"));
        assert!(!g.seen(b, "1"));
    }

    #[test]
    fn the_oldest_id_leaves_a_full_set() {
        let (all, a, _) = two();
        let mut g = TradeGuard::new(all.len(), 3);
        for id in ["1", "2", "3", "4"] {
            g.remember(a, id);
        }
        assert_eq!(g.len(a), 3);
        assert!(!g.seen(a, "1"));
        assert!(g.seen(a, "2") && g.seen(a, "4"));
    }

    #[test]
    fn a_busy_instrument_does_not_evict_a_quiet_one() {
        let (all, quiet, busy) = two();
        let mut g = TradeGuard::new(all.len(), 2);
        g.remember(quiet, "q1");
        for i in 0..100 {
            g.remember(busy, &i.to_string());
        }
        assert!(g.seen(quiet, "q1"));
        assert_eq!(g.len(busy), 2);
    }

    #[test]
    fn remembering_twice_does_not_grow_the_set() {
        let (all, a, _) = two();
        let mut g = TradeGuard::new(all.len(), 3);
        g.remember(a, "1");
        g.remember(a, "1");
        assert_eq!(g.len(a), 1);
    }

    #[test]
    fn made_up_ids_are_not_tracked() {
        let (all, a, _) = two();
        let mut g = TradeGuard::new(all.len(), 3);
        g.remember(a, "rx-1700000000000000000-1");
        assert!(g.is_empty());
    }

    #[test]
    fn five_hundred_instruments_each_keep_their_own_ids() {
        let mut all = Instruments::default();
        let ids: Vec<_> = (0..500)
            .map(|i| {
                all.add(Instrument {
                    exchange: format!("VENUE{}", i % 12),
                    symbol: format!("SYM{i}"),
                    contract_type: ContractType::Linear,
                    size_unit: SizeUnit::Base,
                    contract_size: 1.0,
                })
            })
            .collect();
        let mut g = TradeGuard::new(all.len(), 50);
        for id in &ids {
            for n in 0..60 {
                g.remember(*id, &n.to_string());
            }
        }
        assert!(
            ids.iter()
                .all(|id| g.len(*id) == 50 && g.seen(*id, "59") && !g.seen(*id, "0"))
        );
    }
}
