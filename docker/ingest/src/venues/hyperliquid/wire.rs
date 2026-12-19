//! Hyperliquid frames as typed structs borrowing from the frame text. Levels are `{"px","sz","n"}` objects and
//! go straight into the caller's scratch vectors; no `serde_json::Value`.

use crate::decimal::Decimal;
use crate::events::Level;
use serde::Deserialize;
use serde::de::{DeserializeSeed, Deserializer, IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde_json::value::RawValue;
use std::fmt;

/// `{"channel": .., "data": ..}`; `data` stays raw until the channel is known.
#[derive(Deserialize)]
pub struct Envelope<'a> {
    #[serde(borrow)]
    pub channel: Option<&'a str>,
    #[serde(borrow)]
    pub data: Option<&'a RawValue>,
}

/// `data` of a `subscriptionResponse`.
#[derive(Deserialize)]
pub struct Answer<'a> {
    #[serde(borrow)]
    pub method: Option<&'a str>,
    #[serde(borrow)]
    pub subscription: Option<Subscription<'a>>,
}

#[derive(Deserialize)]
pub struct Subscription<'a> {
    #[serde(rename = "type", borrow)]
    pub kind: Option<&'a str>,
    #[serde(borrow)]
    pub coin: Option<&'a str>,
    #[serde(rename = "nSigFigs")]
    pub n_sig_figs: Option<u8>,
}

#[derive(Deserialize)]
pub struct RawTrade<'a> {
    #[serde(borrow)]
    pub coin: &'a str,
    #[serde(borrow)]
    pub side: &'a str,
    #[serde(borrow)]
    pub px: &'a str,
    #[serde(borrow)]
    pub sz: &'a str,
    pub time: i64,
    pub tid: u64,
}

/// One side of a book: `[{"px":"..","sz":"..","n":1},..]`.
pub struct Levels<'s> {
    pub out: &'s mut Vec<Level>,
    pub bad: &'s mut bool,
}

#[derive(Deserialize)]
struct RawLevel<'a> {
    #[serde(borrow)]
    px: &'a str,
    #[serde(borrow)]
    sz: &'a str,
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
        f.write_str("an array of levels")
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<(), A::Error> {
        while let Some(level) = seq.next_element::<RawLevel<'de>>()? {
            match (Decimal::parse(level.px), Decimal::parse(level.sz)) {
                (Ok(price), Ok(size)) => self.out.push(Level::new(price, size)),
                _ => *self.bad = true,
            }
        }
        Ok(())
    }
}

/// `"levels": [bids, asks]`.
struct Sides<'s> {
    bids: &'s mut Vec<Level>,
    asks: &'s mut Vec<Level>,
    bad: &'s mut bool,
}

impl<'de> DeserializeSeed<'de> for Sides<'_> {
    type Value = ();
    fn deserialize<D: Deserializer<'de>>(self, d: D) -> Result<(), D::Error> {
        d.deserialize_seq(self)
    }
}

impl<'de> Visitor<'de> for Sides<'_> {
    type Value = ();
    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("[bids, asks]")
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<(), A::Error> {
        let missing = || serde::de::Error::custom("levels need two sides");
        seq.next_element_seed(Levels {
            out: self.bids,
            bad: self.bad,
        })?
        .ok_or_else(missing)?;
        seq.next_element_seed(Levels {
            out: self.asks,
            bad: self.bad,
        })?
        .ok_or_else(missing)?;
        while seq.next_element::<IgnoredAny>()?.is_some() {}
        Ok(())
    }
}

/// What a book message says besides its levels.
#[derive(Debug, Default, PartialEq)]
pub struct BookHead<'a> {
    pub coin: Option<&'a str>,
    pub time: Option<i64>,
    /// Only the price-aggregated books carry it (recording of 2026-12-19: 22 of 22 aggregated, 0 of 12 raw).
    pub has_spread: bool,
    /// A level did not parse.
    pub bad: bool,
}

struct BookData<'s> {
    bids: &'s mut Vec<Level>,
    asks: &'s mut Vec<Level>,
}

impl<'de> Visitor<'de> for BookData<'_> {
    type Value = BookHead<'de>;
    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("a book object")
    }
    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
        let mut head = BookHead::default();
        let mut bad = false;
        let mut levels = false;
        while let Some(key) = map.next_key::<&str>()? {
            match key {
                "coin" => head.coin = Some(map.next_value::<&str>()?),
                "time" => head.time = Some(map.next_value::<i64>()?),
                "spread" => {
                    head.has_spread = true;
                    map.next_value::<IgnoredAny>()?;
                }
                "levels" => {
                    map.next_value_seed(Sides {
                        bids: self.bids,
                        asks: self.asks,
                        bad: &mut bad,
                    })?;
                    levels = true;
                }
                _ => {
                    map.next_value::<IgnoredAny>()?;
                }
            }
        }
        if !levels {
            return Err(serde::de::Error::missing_field("levels"));
        }
        head.bad = bad;
        Ok(head)
    }
}

/// Parses the `data` of an `l2Book` frame into `bids` / `asks`.
pub fn book<'de>(
    data: &'de str,
    bids: &mut Vec<Level>,
    asks: &mut Vec<Level>,
) -> Result<BookHead<'de>, serde_json::Error> {
    let mut de = serde_json::Deserializer::from_str(data);
    let out = (&mut de).deserialize_map(BookData { bids, asks })?;
    de.end()?;
    Ok(out)
}

/// A `bbo` message: `{"coin":..,"time":..,"bbo":[{px,sz,n}|null, {..}|null]}`.
#[derive(Deserialize)]
pub struct RawBbo<'a> {
    #[serde(borrow)]
    pub coin: &'a str,
    pub time: i64,
    #[serde(borrow)]
    pub bbo: [Option<BboLevel<'a>>; 2],
}

#[derive(Deserialize)]
pub struct BboLevel<'a> {
    #[serde(borrow)]
    pub px: &'a str,
    #[serde(borrow)]
    pub sz: &'a str,
}
