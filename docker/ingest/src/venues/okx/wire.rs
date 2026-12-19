//! OKX v5 frames as typed structs that borrow from the frame text. Prices and sizes stay `&str`: they go
//! through `Decimal::parse`, never through `f64`, so the venue text is kept. Arrays are walked with visitors:
//! no `Vec` per frame, book levels land directly in the caller's scratch vectors.

use crate::decimal::Decimal;
use crate::events::Level;
use serde::Deserialize;
use serde::de::{DeserializeSeed, Deserializer, IgnoredAny, SeqAccess, Visitor};
use serde_json::value::RawValue;
use std::borrow::Cow;
use std::fmt;

/// What every frame has in common; `data` is parsed again by the channel's code.
#[derive(Deserialize)]
pub struct Envelope<'a> {
    #[serde(borrow)]
    pub event: Option<&'a str>,
    #[serde(borrow)]
    pub arg: Option<Arg<'a>>,
    #[serde(borrow)]
    pub action: Option<&'a str>,
    #[serde(borrow)]
    pub data: Option<&'a RawValue>,
    #[serde(borrow)]
    pub code: Option<&'a str>,
    #[serde(borrow)]
    pub msg: Option<Cow<'a, str>>,
}

#[derive(Deserialize)]
pub struct Arg<'a> {
    #[serde(borrow)]
    pub channel: Option<&'a str>,
    #[serde(rename = "instId", borrow)]
    pub inst_id: Option<&'a str>,
}

/// One element of the `trades` data array. `count` (number of aggregated trades) is not needed.
#[derive(Deserialize)]
pub struct RawTrade<'a> {
    #[serde(rename = "tradeId", borrow)]
    pub trade_id: Option<&'a str>,
    #[serde(borrow)]
    pub px: &'a str,
    #[serde(borrow)]
    pub sz: &'a str,
    #[serde(borrow)]
    pub side: &'a str,
    #[serde(borrow)]
    pub ts: Option<&'a str>,
}

/// One element of the instrument list (`/api/v5/public/instruments`).
#[derive(Deserialize)]
pub struct RawInstrument<'a> {
    #[serde(rename = "instId", borrow)]
    pub inst_id: &'a str,
    #[serde(rename = "ctVal", borrow, default)]
    pub ct_val: &'a str,
    #[serde(rename = "ctMult", borrow, default)]
    pub ct_mult: &'a str,
}

#[derive(Deserialize)]
pub struct InstrumentList<'a> {
    #[serde(borrow)]
    pub code: &'a str,
    #[serde(borrow, default)]
    pub msg: &'a str,
    #[serde(borrow)]
    pub data: Vec<RawInstrument<'a>>,
}

/// One element of a `data` array.
pub trait Elem<'de> {
    fn elem<D: Deserializer<'de>>(&mut self, d: D) -> Result<(), D::Error>;
}

struct One<'a, E>(&'a mut E);

impl<'de, E: Elem<'de>> DeserializeSeed<'de> for One<'_, E> {
    type Value = ();
    fn deserialize<D: Deserializer<'de>>(self, d: D) -> Result<(), D::Error> {
        self.0.elem(d)
    }
}

struct Each<'a, E>(&'a mut E);

impl<'de, E: Elem<'de>> Visitor<'de> for Each<'_, E> {
    type Value = ();
    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("an array")
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<(), A::Error> {
        while seq.next_element_seed(One(&mut *self.0))?.is_some() {}
        Ok(())
    }
}

/// Calls `elem` for every element of the JSON array `raw`.
pub fn each<'de, E: Elem<'de>>(raw: &'de str, elem: &mut E) -> Result<(), serde_json::Error> {
    let mut de = serde_json::Deserializer::from_str(raw);
    (&mut de).deserialize_seq(Each(elem))?;
    de.end()
}

/// Levels of one side into `out`. A level is `[price, size, "0", orders]` (the third entry is deprecated and
/// always "0"); a level that does not parse sets `bad` and is not pushed.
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
        f.write_str("an array of levels")
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<(), A::Error> {
        while let Some(pair) = seq.next_element::<Pair<'de>>()? {
            match (Decimal::parse(pair.0), Decimal::parse(pair.1)) {
                (Ok(price), Ok(size)) => self.out.push(Level::new(price, size)),
                _ => *self.bad = true,
            }
        }
        Ok(())
    }
}

/// The first two texts of a level array; the rest is skipped.
struct Pair<'a>(&'a str, &'a str);

impl<'de> Deserialize<'de> for Pair<'de> {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct V;
        impl<'de> Visitor<'de> for V {
            type Value = Pair<'de>;
            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("[price, size, ...]")
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Pair<'de>, A::Error> {
                use serde::de::Error;
                let price = seq
                    .next_element::<&str>()?
                    .ok_or_else(|| A::Error::custom("level without price"))?;
                let size = seq
                    .next_element::<&str>()?
                    .ok_or_else(|| A::Error::custom("level without size"))?;
                while seq.next_element::<IgnoredAny>()?.is_some() {}
                Ok(Pair(price, size))
            }
        }
        d.deserialize_seq(V)
    }
}

/// A number in the frame as `f64` (the same value as `str::parse`), `None` if it is not a number.
pub fn number(text: &str) -> Option<f64> {
    Decimal::parse(text).ok().map(Decimal::to_f64)
}

/// Milliseconds since the epoch as text to nanoseconds.
pub fn millis_ns(text: Option<&str>) -> Option<i64> {
    text?.parse::<i64>().ok()?.checked_mul(1_000_000)
}
