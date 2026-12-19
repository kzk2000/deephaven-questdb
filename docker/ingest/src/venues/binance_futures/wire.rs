//! Binance USD-M frames as typed structs borrowing from the frame text. Book levels are `["price","qty"]` string
//! pairs and go straight into the caller's scratch vectors.

use crate::decimal::Decimal;
use crate::events::Level;
use crate::rows::Nanos;
use serde::Deserialize;
use serde::de::{DeserializeSeed, Deserializer, IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde_json::value::RawValue;
use std::borrow::Cow;
use std::fmt;

/// Every frame is either `{"stream":..,"data":{..}}` (combined stream) or an answer `{"result":null,"id":n}` /
/// `{"error":{..},"id":n}` to a request.
#[derive(Deserialize)]
pub struct Frame<'a> {
    #[serde(borrow)]
    pub stream: Option<&'a str>,
    #[serde(borrow)]
    pub data: Option<&'a RawValue>,
    pub id: Option<u64>,
    #[serde(borrow)]
    pub error: Option<ErrorBody<'a>>,
}

#[derive(Deserialize)]
pub struct ErrorBody<'a> {
    pub code: Option<i64>,
    #[serde(borrow)]
    pub msg: Option<Cow<'a, str>>,
}

/// The fields of an `aggTrade` payload that are used.
#[derive(Deserialize)]
pub struct AggTrade<'a> {
    /// Aggregate trade id.
    pub a: u64,
    #[serde(borrow)]
    pub s: &'a str,
    #[serde(borrow)]
    pub p: &'a str,
    #[serde(borrow)]
    pub q: &'a str,
    /// Trade time, ms.
    #[serde(rename = "T")]
    pub time: Option<i64>,
    /// The buyer is the maker.
    pub m: bool,
}

/// Milliseconds since the epoch to nanoseconds.
pub fn millis(ms: i64) -> Option<Nanos> {
    ms.checked_mul(1_000_000)
}

struct Levels<'s> {
    out: &'s mut Vec<Level>,
    bad: &'s mut bool,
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
        f.write_str("an array of [price, qty]")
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

/// What a `depthUpdate` payload says besides its levels.
#[derive(Default)]
pub struct DepthHead<'a> {
    pub symbol: Option<&'a str>,
    /// Transaction time, ms (`T`).
    pub transaction_time: Option<i64>,
    /// Event time, ms (`E`).
    pub event_time: Option<i64>,
    /// First / final / previous final update id (`U`, `u`, `pu`).
    pub first_id: Option<u64>,
    pub last_id: Option<u64>,
    pub prev_id: Option<u64>,
    /// A level did not parse.
    pub bad: bool,
}

struct Depth<'s> {
    bids: &'s mut Vec<Level>,
    asks: &'s mut Vec<Level>,
}

impl<'de> Visitor<'de> for Depth<'_> {
    type Value = DepthHead<'de>;
    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("a depthUpdate object")
    }
    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
        let mut head = DepthHead::default();
        let mut bad = false;
        while let Some(key) = map.next_key::<&str>()? {
            match key {
                "s" => head.symbol = Some(map.next_value::<&str>()?),
                "T" => head.transaction_time = map.next_value()?,
                "E" => head.event_time = map.next_value()?,
                "U" => head.first_id = map.next_value()?,
                "u" => head.last_id = map.next_value()?,
                "pu" => head.prev_id = map.next_value()?,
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

/// Parses the `data` of a depth frame into `bids` / `asks` (cleared by the caller).
pub fn depth<'de>(
    data: &'de str,
    bids: &mut Vec<Level>,
    asks: &mut Vec<Level>,
) -> Result<DepthHead<'de>, serde_json::Error> {
    let mut de = serde_json::Deserializer::from_str(data);
    let head = (&mut de).deserialize_map(Depth { bids, asks })?;
    de.end()?;
    Ok(head)
}
