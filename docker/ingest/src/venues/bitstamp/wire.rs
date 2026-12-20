//! Bitstamp frames as typed structs borrowing from the frame text. Book levels are `["price","amount"]` string
//! pairs and go straight into the caller's scratch vectors.

use crate::events::Level;
use crate::rows::Nanos;
use crate::venues::common::Levels;
use serde::Deserialize;
use serde::de::{Deserializer, IgnoredAny, MapAccess, Visitor};
use serde_json::value::RawValue;
use std::borrow::Cow;
use std::fmt;

#[derive(Deserialize)]
pub struct Envelope<'a> {
    #[serde(borrow)]
    pub event: Option<&'a str>,
    #[serde(borrow)]
    pub channel: Option<&'a str>,
    #[serde(borrow)]
    pub data: Option<&'a RawValue>,
}

#[derive(Deserialize)]
pub struct ErrorData<'a> {
    #[serde(borrow)]
    pub message: Option<Cow<'a, str>>,
}

#[derive(Deserialize)]
pub struct RawTrade<'a> {
    pub id: u64,
    #[serde(rename = "type")]
    pub kind: u8,
    #[serde(borrow)]
    pub price_str: &'a str,
    #[serde(borrow)]
    pub amount_str: &'a str,
    #[serde(borrow)]
    pub microtimestamp: Option<&'a str>,
}

/// `"1797709006599000"` (microseconds since the epoch) to nanoseconds.
pub fn micros(text: &str) -> Option<Nanos> {
    text.parse::<i64>().ok()?.checked_mul(1000)
}

struct BookData<'s> {
    bids: &'s mut Vec<Level>,
    asks: &'s mut Vec<Level>,
}

impl<'de> Visitor<'de> for BookData<'_> {
    /// The `microtimestamp` and whether a level did not parse.
    type Value = (Option<&'de str>, bool);
    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("a book object")
    }
    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
        let (mut micro, mut bad) = (None, false);
        while let Some(key) = map.next_key::<&str>()? {
            match key {
                "microtimestamp" => micro = Some(map.next_value::<&str>()?),
                "bids" => map.next_value_seed(Levels {
                    out: self.bids,
                    bad: &mut bad,
                })?,
                "asks" => map.next_value_seed(Levels {
                    out: self.asks,
                    bad: &mut bad,
                })?,
                _ => {
                    map.next_value::<IgnoredAny>()?;
                }
            }
        }
        Ok((micro, bad))
    }
}

/// Parses the `data` of an `order_book_` frame into `bids` / `asks`.
pub fn book<'de>(
    data: &'de str,
    bids: &mut Vec<Level>,
    asks: &mut Vec<Level>,
) -> Result<(Option<&'de str>, bool), serde_json::Error> {
    let mut de = serde_json::Deserializer::from_str(data);
    let out = (&mut de).deserialize_map(BookData { bids, asks })?;
    de.end()?;
    Ok(out)
}
