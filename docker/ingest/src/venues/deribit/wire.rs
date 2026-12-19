//! Deribit JSON-RPC frames as typed structs that borrow from the frame text. Prices and amounts are JSON
//! numbers (`47077.5`, `1.6e4`): they stay `&RawValue` text and go through `Decimal::parse`, never through
//! `f64`, so the venue text is kept. Arrays are walked with visitors: no `Vec` per frame, book levels land
//! directly in the caller's scratch vectors.

use crate::decimal::Decimal;
use crate::events::Level;
use serde::Deserialize;
use serde::de::{DeserializeSeed, Deserializer, IgnoredAny, SeqAccess, Visitor};
use serde_json::value::RawValue;
use std::borrow::Cow;
use std::fmt;

/// What every frame has in common: a response (`id` and `result` or `error`) or a notification (`method`).
#[derive(Deserialize)]
pub struct Envelope<'a> {
    #[serde(borrow)]
    pub method: Option<&'a str>,
    pub id: Option<u64>,
    #[serde(borrow)]
    pub result: Option<&'a RawValue>,
    #[serde(borrow)]
    pub error: Option<RpcError<'a>>,
    #[serde(borrow)]
    pub params: Option<Params<'a>>,
}

#[derive(Deserialize)]
pub struct RpcError<'a> {
    pub code: Option<i64>,
    #[serde(borrow)]
    pub message: Option<Cow<'a, str>>,
}

/// `params` of a `subscription` or `heartbeat` notification.
#[derive(Deserialize)]
pub struct Params<'a> {
    #[serde(borrow)]
    pub channel: Option<&'a str>,
    #[serde(borrow)]
    pub data: Option<&'a RawValue>,
    /// `heartbeat` / `test_request` of a heartbeat notification.
    #[serde(rename = "type", borrow)]
    pub kind: Option<&'a str>,
}

/// One element of the `trades` data array.
#[derive(Deserialize)]
pub struct RawTrade<'a> {
    #[serde(borrow)]
    pub instrument_name: &'a str,
    #[serde(borrow)]
    pub trade_id: Option<&'a str>,
    #[serde(borrow)]
    pub price: &'a RawValue,
    #[serde(borrow)]
    pub amount: &'a RawValue,
    #[serde(borrow)]
    pub direction: &'a str,
    pub timestamp: Option<i64>,
}

/// An element of the `result` array of a subscribe answer, owned by nobody: borrowed texts.
pub fn channels(raw: &RawValue) -> Result<Vec<&str>, serde_json::Error> {
    serde_json::from_str(raw.get())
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

/// Levels of one side into `out`. A level is `[action, price, amount]` with the action `new`, `change` or
/// `delete`; a delete has amount 0 (forced to 0 here). A level that does not parse, or has another action, sets
/// `bad` and is not pushed.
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
        while let Some(l) = seq.next_element::<Triple<'de>>()? {
            let size = match l.0 {
                "new" | "change" => Decimal::parse(l.2.get()),
                "delete" => Decimal::parse("0"),
                _ => {
                    *self.bad = true;
                    continue;
                }
            };
            match (Decimal::parse(l.1.get()), size) {
                (Ok(price), Ok(size)) => self.out.push(Level::new(price, size)),
                _ => *self.bad = true,
            }
        }
        Ok(())
    }
}

struct Triple<'a>(&'a str, &'a RawValue, &'a RawValue);

impl<'de> Deserialize<'de> for Triple<'de> {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct V;
        impl<'de> Visitor<'de> for V {
            type Value = Triple<'de>;
            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("[action, price, amount]")
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Triple<'de>, A::Error> {
                use serde::de::Error;
                let action = seq
                    .next_element::<&str>()?
                    .ok_or_else(|| A::Error::custom("level without action"))?;
                let price = seq
                    .next_element::<&RawValue>()?
                    .ok_or_else(|| A::Error::custom("level without price"))?;
                let amount = seq
                    .next_element::<&RawValue>()?
                    .ok_or_else(|| A::Error::custom("level without amount"))?;
                while seq.next_element::<IgnoredAny>()?.is_some() {}
                Ok(Triple(action, price, amount))
            }
        }
        d.deserialize_seq(V)
    }
}

/// A number in the frame as `f64` (the same value as `str::parse`), `None` if it is not a number.
pub fn number(raw: &RawValue) -> Option<f64> {
    Decimal::parse(raw.get()).ok().map(Decimal::to_f64)
}

/// Milliseconds since the epoch to nanoseconds.
pub fn millis_ns(ms: Option<i64>) -> Option<i64> {
    ms?.checked_mul(1_000_000)
}
