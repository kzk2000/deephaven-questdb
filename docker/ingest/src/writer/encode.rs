//! A stamped row as QWP columns. The column names are the tables' (`schema`).

use super::wire::Stamped;
use crate::instrument::Instrument;
use crate::rows::{BookTop, Liquidity, Nanos, Quote, RowData, Side, SideLevels, Trade};
use questdb::ingress::{Buffer, NdArrayView, TimestampNanos};

type Result<T = ()> = questdb::Result<T>;

fn ts(ns: Nanos) -> TimestampNanos {
    TimestampNanos::new(ns)
}

/// Append `row` to `buf`, ending it with its stamp.
pub fn encode(buf: &mut Buffer, instrument: &Instrument, row: &Stamped) -> Result {
    let r = &row.row;
    let (receipt, exchange) = (ts(r.receipt), r.exchange_time.map(ts));
    match &r.data {
        RowData::Trade(t) => trade(buf, instrument, t, receipt, exchange, row.stamp),
        RowData::Quote(q) => quote(buf, instrument, q, receipt, exchange, row.stamp),
        RowData::Book(b) => book(buf, instrument, b, receipt, exchange, row.stamp),
        RowData::Liquidity(l) => liquidity(buf, instrument, l, receipt, exchange, row.stamp),
    }
}

fn trade(
    buf: &mut Buffer,
    i: &Instrument,
    t: &Trade,
    receipt: TimestampNanos,
    exchange: Option<TimestampNanos>,
    stamp: Nanos,
) -> Result {
    buf.table("trades")?
        .symbol("exchange", &i.exchange)?
        .symbol("symbol", &i.symbol)?
        .symbol("side", if t.side == Side::Buy { "buy" } else { "sell" })?
        .symbol("size_unit", i.size_unit.as_str())?
        .symbol("contract_type", i.contract_type.as_str())?
        .column_f64("price", t.price)?
        .column_f64("size", t.size)?
        .column_str("trade_id", t.trade_id.as_str())?
        .column_f64("size_native", t.size_native)?
        .column_f64("contract_size", i.contract_size)?
        .column_f64("notional_usd", t.notional_usd)?
        .column_ts("receipt_timestamp", receipt)?
        .column_ts_opt("exchange_timestamp", exchange)?
        .at(ts(stamp))
}

fn quote(
    buf: &mut Buffer,
    i: &Instrument,
    q: &Quote,
    receipt: TimestampNanos,
    exchange: Option<TimestampNanos>,
    stamp: Nanos,
) -> Result {
    buf.table("bbo")?
        .symbol("exchange", &i.exchange)?
        .symbol("symbol", &i.symbol)?
        .column_f64("bid", q.bid)?
        .column_f64("bid_size", q.bid_size)?
        .column_f64("ask", q.ask)?
        .column_f64("ask_size", q.ask_size)?
        .column_ts("receipt_timestamp", receipt)?
        .column_ts_opt("exchange_timestamp", exchange)?
        .at(ts(stamp))
}

/// A `2 x n` array over `n` prices followed by `n` sizes: the `DOUBLE[][]` column, copied as one block.
struct Levels<'a>(&'a SideLevels);

impl NdArrayView<f64> for Levels<'_> {
    type Iter<'b>
        = std::slice::Iter<'b, f64>
    where
        Self: 'b;

    fn ndim(&self) -> usize {
        2
    }

    fn dim(&self, index: usize) -> Result<usize> {
        match index {
            0 => Ok(2),
            1 => Ok(self.0.len()),
            _ => Err(questdb::Error::new(
                questdb::ErrorCode::ArrayError,
                "orderbook levels have two dimensions",
            )),
        }
    }

    fn as_slice(&self) -> Option<&[f64]> {
        Some(self.0.as_flat())
    }

    fn iter(&self) -> Self::Iter<'_> {
        self.0.as_flat().iter()
    }
}

fn book(
    buf: &mut Buffer,
    i: &Instrument,
    b: &BookTop,
    receipt: TimestampNanos,
    exchange: Option<TimestampNanos>,
    stamp: Nanos,
) -> Result {
    buf.table("orderbooks")?
        .symbol("exchange", &i.exchange)?
        .symbol("symbol", &i.symbol)?
        .column_arr("bids", &Levels(&b.bids))?
        .column_arr("asks", &Levels(&b.asks))?
        .column_ts("receipt_timestamp", receipt)?
        .column_ts_opt("exchange_timestamp", exchange)?
        .at(ts(stamp))
}

fn liquidity(
    buf: &mut Buffer,
    i: &Instrument,
    l: &Liquidity,
    receipt: TimestampNanos,
    exchange: Option<TimestampNanos>,
    stamp: Nanos,
) -> Result {
    buf.table("perps_liquidity")?
        .symbol("exchange", &i.exchange)?
        .symbol("symbol", &i.symbol)?
        .symbol("contract_type", i.contract_type.as_str())?
        .column_i64("bid_levels", l.bid_levels)?
        .column_i64("ask_levels", l.ask_levels)?;
    for (name, value) in &l.metrics {
        buf.column_f64_opt(*name, *value)?;
    }
    buf.column_ts("receipt_timestamp", receipt)?
        .column_ts_opt("exchange_timestamp", exchange)?
        .at(ts(stamp))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::instrument::InstrumentId;
    use crate::instrument::{ContractType, SizeUnit};
    use crate::rows::Row;

    fn instrument() -> Instrument {
        Instrument {
            exchange: "OKX".into(),
            symbol: "BTC-USDT-PERP".into(),
            contract_type: ContractType::Linear,
            size_unit: SizeUnit::Contracts,
            contract_size: 0.01,
        }
    }

    fn stamped(data: RowData) -> Stamped {
        let mut ids = crate::instrument::Instruments::default();
        let id: InstrumentId = ids.add(instrument());
        Stamped {
            stamp: 1_000,
            row: Row {
                instrument: id,
                receipt: 900,
                exchange_time: Some(800),
                data,
            },
        }
    }

    #[test]
    fn every_row_kind_encodes() {
        let mut buf = Buffer::new_qwp_ws();
        let trade = RowData::Trade(Trade {
            price: 100.0,
            size: 0.5,
            side: Side::Sell,
            trade_id: "t1".into(),
            size_native: 50.0,
            notional_usd: 50.0,
        });
        let quote = RowData::Quote(Quote {
            bid: 1.0,
            bid_size: 2.0,
            ask: 1.5,
            ask_size: 3.0,
        });
        let book = RowData::Book(Box::new(BookTop {
            bids: SideLevels::from_levels([(100.0, 1.0), (99.0, 2.0)].into_iter()),
            asks: SideLevels::from_levels([(101.0, 1.0)].into_iter()),
        }));
        let liq = RowData::Liquidity(Box::new(Liquidity {
            bid_levels: 20,
            ask_levels: 20,
            metrics: vec![("mid", Some(100.5)), ("spread_bps", None)],
        }));
        for data in [trade, quote, book, liq] {
            encode(&mut buf, &instrument(), &stamped(data)).unwrap();
        }
        assert_eq!(buf.row_count(), 4);
        assert!(!buf.is_empty());
    }

    #[test]
    fn a_missing_exchange_time_is_left_out() {
        let mut with = stamped(RowData::Quote(Quote {
            bid: 1.0,
            bid_size: 1.0,
            ask: 2.0,
            ask_size: 1.0,
        }));
        let (mut a, mut b) = (Buffer::new_qwp_ws(), Buffer::new_qwp_ws());
        encode(&mut a, &instrument(), &with).unwrap();
        with.row.exchange_time = None;
        encode(&mut b, &instrument(), &with).unwrap();
        assert!(b.len() < a.len());
    }

    #[test]
    fn levels_are_a_two_row_block() {
        let side = SideLevels::from_levels([(3.0, 30.0), (2.0, 20.0)].into_iter());
        let v = Levels(&side);
        assert_eq!((v.ndim(), v.dim(0).unwrap(), v.dim(1).unwrap()), (2, 2, 2));
        assert!(v.dim(2).is_err());
        assert_eq!(v.as_slice().unwrap(), [3.0, 2.0, 30.0, 20.0]);
    }

    #[test]
    fn an_empty_side_still_encodes() {
        let mut buf = Buffer::new_qwp_ws();
        let book = RowData::Book(Box::default());
        encode(&mut buf, &instrument(), &stamped(book)).unwrap();
        assert_eq!(buf.row_count(), 1);
    }
}
