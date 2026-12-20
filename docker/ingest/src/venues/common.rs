//! Helpers that several adapters need and that behave the same in each: milliseconds to nanoseconds, the depth to
//! subscribe, the `[price, size]` level list and the element-by-element walk over a JSON array. Adapters whose
//! frames differ (another level shape, another time unit) keep their own variant.

use crate::decimal::Decimal;
use crate::events::Level;
use crate::rows::Nanos;
use serde::de::{DeserializeSeed, Deserializer, SeqAccess, Visitor};
use std::fmt;

/// Milliseconds since the epoch to nanoseconds.
pub fn millis(ms: i64) -> Option<Nanos> {
    ms.checked_mul(1_000_000)
}

/// A number in the frame as `f64` (the same value as `str::parse`), `None` if it is not a number.
pub fn number(text: &str) -> Option<f64> {
    Decimal::parse(text).ok().map(Decimal::to_f64)
}

/// Smallest accepted depth that covers `wanted`; the largest if none does.
pub fn subscribed_depth(accepted: &[u32], wanted: usize) -> u32 {
    let wanted = u32::try_from(wanted).unwrap_or(u32::MAX);
    accepted
        .iter()
        .copied()
        .filter(|&d| d >= wanted)
        .min()
        .or_else(|| accepted.iter().copied().max())
        .unwrap_or(wanted)
}

/// Levels of one side into `out`: an array of `[price, size]` text pairs. A level that does not parse sets `bad` and
/// is not pushed.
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn millis_to_nanos_and_overflow() {
        assert_eq!(millis(1_797_709_181_936), Some(1_797_709_181_936_000_000));
        assert_eq!(millis(i64::MAX), None);
    }

    #[test]
    fn subscribed_depth_is_the_smallest_that_covers_else_the_largest() {
        let accepted = [5, 10, 20];
        assert_eq!(subscribed_depth(&accepted, 1), 5);
        assert_eq!(subscribed_depth(&accepted, 10), 10);
        assert_eq!(subscribed_depth(&accepted, 11), 20);
        assert_eq!(subscribed_depth(&accepted, 500), 20);
        assert_eq!(subscribed_depth(&[], 7), 7);
    }
}
