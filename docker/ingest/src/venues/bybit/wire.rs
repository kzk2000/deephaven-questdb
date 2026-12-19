//! Bybit v5 frames as typed structs borrowing from the frame text. Book levels are `["price","size"]` string
//! pairs and go straight into the caller's scratch vectors.

use crate::decimal::Decimal;
use crate::events::Level;
use crate::rows::Nanos;
use serde::Deserialize;
use serde::de::{DeserializeSeed, Deserializer, IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde_json::value::RawValue;
use std::borrow::Cow;
use std::fmt;

/// Every frame: a data message (`topic`, `type`, `data`, `ts`, `cts`) or an answer to a request (`success`,
/// `ret_msg`, `req_id`, `op`).
#[derive(Deserialize)]
pub struct Frame<'a> {
    #[serde(borrow)]
    pub topic: Option<&'a str>,
    #[serde(borrow, rename = "type")]
    pub kind: Option<&'a str>,
    #[serde(borrow)]
    pub data: Option<&'a RawValue>,
    /// System time of the message, ms.
    pub ts: Option<i64>,
    /// Matching engine time, ms (order book only).
    pub cts: Option<i64>,
    pub success: Option<bool>,
    #[serde(borrow)]
    pub ret_msg: Option<Cow<'a, str>>,
    #[serde(borrow)]
    pub req_id: Option<Cow<'a, str>>,
    #[serde(borrow)]
    pub op: Option<&'a str>,
}

/// One trade of a `publicTrade` frame.
#[derive(Deserialize)]
pub struct RawTrade<'a> {
    /// Trade time, ms.
    #[serde(rename = "T")]
    pub time: Option<i64>,
    /// Side of the taker, `Buy` or `Sell`.
    #[serde(borrow, rename = "S")]
    pub side: &'a str,
    #[serde(borrow, rename = "v")]
    pub size: &'a str,
    #[serde(borrow, rename = "p")]
    pub price: &'a str,
    /// Trade id.
    #[serde(borrow, rename = "i")]
    pub id: &'a str,
}

/// Milliseconds since the epoch to nanoseconds.
pub fn millis(ms: i64) -> Option<Nanos> {
    ms.checked_mul(1_000_000)
}

pub struct Levels<'s> {
    pub out: &'s mut Vec<Level>,
    pub bad: &'s mut bool,
}

impl<'de> DeserializeSeed<'de> for Levels<'_> {
    type Value = ();
    fn deserialize<D: Deserializer<'de>>(self, d: D) -> Result<(), D::Error> {
        d.deserialize_seq(self)
    }
}

impl<'de> Visitor<'de> for Levels<'_> {
    type Value = ();
    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("an array of [price, size]")
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<(), A::Error> {
        while let Some([price, size]) = seq.next_element::<[&'de str; 2]>()? {
            match (Decimal::parse(price), Decimal::parse(size)) {
                (Ok(price), Ok(size)) => self.out.push(Level::new(price, size)),
                _ => *self.bad = true,
            }
        }
        Ok(())
    }
}

/// What an order book `data` object says besides its levels.
#[derive(Default)]
pub struct BookHead<'a> {
    pub symbol: Option<&'a str>,
    /// Update id (`u`); 1 = the venue restarted its service and sent a snapshot.
    pub update_id: Option<u64>,
    /// Cross sequence (`seq`).
    pub seq: Option<u64>,
    /// A level did not parse.
    pub bad: bool,
}

struct Book<'s> {
    bids: &'s mut Vec<Level>,
    asks: &'s mut Vec<Level>,
}

impl<'de> Visitor<'de> for Book<'_> {
    type Value = BookHead<'de>;
    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("an order book object")
    }
    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
        let mut head = BookHead::default();
        let mut bad = false;
        while let Some(key) = map.next_key::<&str>()? {
            match key {
                "s" => head.symbol = Some(map.next_value::<&str>()?),
                "u" => head.update_id = map.next_value()?,
                "seq" => head.seq = map.next_value()?,
                "b" => map.next_value_seed(Levels {
                    out: self.bids,
                    bad: &mut bad,
                })?,
                "a" => map.next_value_seed(Levels {
                    out: self.asks,
                    bad: &mut bad,
                })?,
                _ => {
                    map.next_value::<IgnoredAny>()?;
                }
            }
        }
        head.bad = bad;
        Ok(head)
    }
}

/// Parses the `data` of an order book frame into `bids` / `asks` (cleared by the caller).
pub fn book<'de>(
    data: &'de str,
    bids: &mut Vec<Level>,
    asks: &mut Vec<Level>,
) -> Result<BookHead<'de>, serde_json::Error> {
    let mut de = serde_json::Deserializer::from_str(data);
    let head = (&mut de).deserialize_map(Book { bids, asks })?;
    de.end()?;
    Ok(head)
}

/// Calls `each` for every trade of a `publicTrade` `data` array, without collecting them.
/// Stops at the first element that does not parse.
pub fn trades<'de, F: FnMut(RawTrade<'de>)>(
    data: &'de str,
    each: F,
) -> Result<(), serde_json::Error> {
    struct Each<F>(F);
    impl<'de, F: FnMut(RawTrade<'de>)> Visitor<'de> for Each<F> {
        type Value = ();
        fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
            f.write_str("an array of trades")
        }
        fn visit_seq<A: SeqAccess<'de>>(mut self, mut seq: A) -> Result<(), A::Error> {
            while let Some(t) = seq.next_element::<RawTrade<'de>>()? {
                (self.0)(t);
            }
            Ok(())
        }
    }
    let mut de = serde_json::Deserializer::from_str(data);
    (&mut de).deserialize_seq(Each(each))?;
    de.end()
}
