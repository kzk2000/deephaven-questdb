//! Kraken v2 frames as typed structs that borrow from the frame text. Numbers stay `RawValue` text: the
//! checksum needs them as sent (`0.00022420`), so they go through `Decimal::parse`, never through `f64`.
//! Arrays are walked with a visitor ([`each`]) that hands over one element at a time: no `Vec` per frame, and
//! book levels land directly in the caller's scratch vectors.

use crate::decimal::Decimal;
use crate::events::Level;
use crate::rows::Nanos;
use serde::Deserialize;
use serde::de::{DeserializeSeed, Deserializer, SeqAccess, Visitor};
use serde_json::value::RawValue;
use std::borrow::Cow;
use std::fmt;

/// What every frame has in common; `data` and `result` are parsed again by the channel's code.
#[derive(Deserialize)]
pub struct Envelope<'a> {
    #[serde(borrow)]
    pub channel: Option<&'a str>,
    #[serde(rename = "type", borrow)]
    pub kind: Option<&'a str>,
    #[serde(borrow)]
    pub method: Option<&'a str>,
    #[serde(borrow)]
    pub data: Option<&'a RawValue>,
    #[serde(borrow)]
    pub result: Option<&'a RawValue>,
    pub success: Option<bool>,
    #[serde(borrow)]
    pub error: Option<Cow<'a, str>>,
    /// Some refusals name the symbol at the top level.
    #[serde(borrow)]
    pub symbol: Option<&'a str>,
}

/// `result` of an acknowledgment.
#[derive(Deserialize)]
pub struct AckResult<'a> {
    #[serde(borrow)]
    pub channel: Option<&'a str>,
    #[serde(borrow)]
    pub symbol: Option<&'a str>,
}

#[derive(Deserialize)]
pub struct RawLevel<'a> {
    #[serde(borrow)]
    pub price: &'a RawValue,
    #[serde(borrow)]
    pub qty: &'a RawValue,
}

#[derive(Deserialize)]
pub struct RawTrade<'a> {
    #[serde(borrow)]
    pub symbol: &'a str,
    #[serde(borrow)]
    pub side: &'a str,
    #[serde(borrow)]
    pub price: &'a RawValue,
    #[serde(borrow)]
    pub qty: &'a RawValue,
    pub trade_id: Option<u64>,
    #[serde(borrow)]
    pub timestamp: Option<&'a str>,
}

#[derive(Deserialize)]
pub struct RawTicker<'a> {
    #[serde(borrow)]
    pub symbol: &'a str,
    #[serde(borrow)]
    pub bid: &'a RawValue,
    #[serde(borrow)]
    pub bid_qty: &'a RawValue,
    #[serde(borrow)]
    pub ask: &'a RawValue,
    #[serde(borrow)]
    pub ask_qty: &'a RawValue,
    #[serde(borrow)]
    pub timestamp: Option<&'a str>,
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

/// Levels of one side into `out`; a level that does not parse sets `bad` and is not pushed.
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
        while let Some(level) = seq.next_element::<RawLevel<'de>>()? {
            match (
                Decimal::parse(level.price.get()),
                Decimal::parse(level.qty.get()),
            ) {
                (Ok(price), Ok(size)) => self.out.push(Level::new(price, size)),
                _ => *self.bad = true,
            }
        }
        Ok(())
    }
}

/// A number in the frame as `f64` (the same value as `str::parse`), `None` if it is not a number.
pub fn number(raw: &RawValue) -> Option<f64> {
    Decimal::parse(raw.get()).ok().map(Decimal::to_f64)
}

/// `2026-12-19T19:36:41.704157Z` to nanoseconds since the epoch. Fractions of any length up to 9 digits.
pub fn rfc3339(text: &str) -> Option<Nanos> {
    let b = text.as_bytes();
    if b.len() < 20
        || b[4] != b'-'
        || b[7] != b'-'
        || !matches!(b[10], b'T' | b't' | b' ')
        || b[13] != b':'
        || b[16] != b':'
        || !matches!(b[b.len() - 1], b'Z' | b'z')
    {
        return None;
    }
    let num = |from: usize, to: usize| -> Option<i64> {
        let mut v = 0i64;
        for &c in &b[from..to] {
            if !c.is_ascii_digit() {
                return None;
            }
            v = v * 10 + i64::from(c - b'0');
        }
        Some(v)
    };
    let (y, m, d) = (num(0, 4)?, num(5, 7)?, num(8, 10)?);
    let (hh, mm, ss) = (num(11, 13)?, num(14, 16)?, num(17, 19)?);
    if !(1..=12).contains(&m) || !(1..=31).contains(&d) || hh > 23 || mm > 59 || ss > 60 {
        return None;
    }
    let mut frac = 0i64;
    let mut digits = 0;
    if b[19] == b'.' {
        for &c in &b[20..b.len() - 1] {
            if !c.is_ascii_digit() || digits == 9 {
                return None;
            }
            frac = frac * 10 + i64::from(c - b'0');
            digits += 1;
        }
        if digits == 0 {
            return None;
        }
    } else if b.len() != 20 {
        return None;
    }
    for _ in digits..9 {
        frac *= 10;
    }
    // days from civil (Howard Hinnant's algorithm)
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146_097 + doe - 719_468;
    Some(((days * 24 + hh) * 60 + mm) * 60_000_000_000 + ss * 1_000_000_000 + frac)
}
