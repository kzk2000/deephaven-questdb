//! An exact decimal for venue prices and sizes.
//!
//! # Representation: `i64` mantissa and `u8` scale (16 bytes, `Copy`)
//!
//! The value is `mantissa / 10^scale`, with the scale being the number of fraction digits of the text
//! it was parsed from. That is everything a book needs:
//!
//! * **Ordering and equality** are exact and by value (`1.50 == 1.5`). Equal scales, which is every
//!   comparison inside one book in practice, compare two integers. Mixed scales widen to `i128`.
//! * **The `f64`** is `mantissa / 10^scale`. While the mantissa is at most 2^53 and the scale at most
//!   22 both operands are exact doubles, and one IEEE division is correctly rounded, so the result is
//!   bit-identical to parsing the text (Clinger's fast path, which is also what Python's `float()` gives).
//!   Larger mantissas take the slow path through `str::parse::<f64>`, also correctly rounded.
//! * **The venue text** is rebuilt exactly, trailing zeros included (`0.00100000`), which Kraken and OKX
//!   checksums need. The scale is the only thing that keeps them.
//!
//! Why not the alternatives: `f64` loses the text and cannot be a map key; a fixed 1e-18 `i128` costs
//! 16 bytes before the scale and halves the density of a price ladder in cache; `u64` ticks would need
//! per-instrument tick sizes. Real ranges: prices 1e-10 .. 1e7 with at most 10 decimals, sizes up to
//! about 1e10 with 8 decimals (1e18 < 9.22e18 = `i64::MAX`). Anything outside (`> 18` digits of
//! mantissa or `> 18` decimals) is rejected with [`ParseError`], so the caller counts and drops one
//! message instead of storing a wrong number. [`MAX_SCALE`] is 18 so that scaling an `i64` by the
//! largest scale difference still fits an `i128`.
//!
//! Negative zero is not preserved (`-0.0` parses to `0`); no venue sends it.

use std::cmp::Ordering;
use std::fmt;
use std::hash::{Hash, Hasher};

/// Most fraction digits accepted.
pub const MAX_SCALE: u8 = 18;

const POW10_F64: [f64; 23] = [
    1e0, 1e1, 1e2, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9, 1e10, 1e11, 1e12, 1e13, 1e14, 1e15, 1e16,
    1e17, 1e18, 1e19, 1e20, 1e21, 1e22,
];

const POW10_I128: [i128; 19] = {
    let mut table = [1i128; 19];
    let mut i = 1;
    while i < 19 {
        table[i] = table[i - 1] * 10;
        i += 1;
    }
    table
};

/// Why a text is not a [`Decimal`].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ParseError {
    /// Empty, no digits, a stray character or a missing fraction / exponent digit.
    Syntax,
    /// More than 18 significant digits, or more than [`MAX_SCALE`] decimals.
    Range,
}

impl fmt::Display for ParseError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::Syntax => "not a decimal number",
            Self::Range => "decimal out of range",
        })
    }
}

impl std::error::Error for ParseError {}

/// Exact decimal, see the module documentation.
#[derive(Clone, Copy, Debug, Default)]
pub struct Decimal {
    mantissa: i64,
    scale: u8,
}

impl Decimal {
    pub const ZERO: Self = Self {
        mantissa: 0,
        scale: 0,
    };

    /// `mantissa / 10^scale`; `None` for a scale above [`MAX_SCALE`].
    pub fn new(mantissa: i64, scale: u8) -> Option<Self> {
        (scale <= MAX_SCALE).then_some(Self { mantissa, scale })
    }

    /// Parses `[-]digits[.digits][(e|E)[+-]digits]`. A `+` sign, a leading or trailing dot and
    /// whitespace are errors. An exponent is folded into the scale (`1e-7` is `0.0000001`).
    #[inline]
    pub fn parse(text: &str) -> Result<Self, ParseError> {
        Self::parse_bytes(text.as_bytes())
    }

    pub fn parse_bytes(text: &[u8]) -> Result<Self, ParseError> {
        let (negative, mut rest) = match text.split_first() {
            Some((b'-', tail)) => (true, tail),
            _ => (false, text),
        };
        let mut mantissa: u64 = 0;
        let mut integer_digits = 0usize;
        while let Some((&byte, tail)) = rest.split_first() {
            let digit = byte.wrapping_sub(b'0');
            if digit > 9 {
                break;
            }
            mantissa = accumulate(mantissa, digit)?;
            integer_digits += 1;
            rest = tail;
        }
        if integer_digits == 0 {
            return Err(ParseError::Syntax);
        }
        let mut scale = 0i32;
        if let Some((b'.', tail)) = rest.split_first() {
            rest = tail;
            while let Some((&byte, tail)) = rest.split_first() {
                let digit = byte.wrapping_sub(b'0');
                if digit > 9 {
                    break;
                }
                mantissa = accumulate(mantissa, digit)?;
                scale += 1;
                rest = tail;
            }
            if scale == 0 {
                return Err(ParseError::Syntax);
            }
        }
        if let Some((&(b'e' | b'E'), tail)) = rest.split_first() {
            scale -= parse_exponent(tail)?;
            rest = &[];
        }
        if !rest.is_empty() {
            return Err(ParseError::Syntax);
        }
        if scale < 0 {
            let factor = 10u64
                .checked_pow(scale.unsigned_abs())
                .ok_or(ParseError::Range)?;
            mantissa = mantissa.checked_mul(factor).ok_or(ParseError::Range)?;
            scale = 0;
        }
        if scale > i32::from(MAX_SCALE) || mantissa > i64::MAX as u64 {
            return Err(ParseError::Range);
        }
        let magnitude = mantissa as i64;
        Ok(Self {
            mantissa: if negative { -magnitude } else { magnitude },
            scale: scale as u8,
        })
    }

    pub fn mantissa(self) -> i64 {
        self.mantissa
    }

    pub fn scale(self) -> u8 {
        self.scale
    }

    pub fn is_zero(self) -> bool {
        self.mantissa == 0
    }

    /// The nearest `f64`, identical to parsing the text.
    #[inline]
    pub fn to_f64(self) -> f64 {
        if self.mantissa.unsigned_abs() <= 1 << 53 && self.scale <= 22 {
            return self.mantissa as f64 / POW10_F64[usize::from(self.scale)];
        }
        let mut buf = [0u8; TEXT_LEN];
        std::str::from_utf8(self.render(&mut buf))
            .ok()
            .and_then(|text| text.parse().ok())
            .unwrap_or(f64::NAN)
    }

    /// The decimal digits of the mantissa without sign and leading zeros: the venue text with the
    /// point and leading zeros removed (Kraken's checksum input). `0` for zero.
    pub fn digits(self, buf: &mut [u8; DIGITS_LEN]) -> &[u8] {
        let mut value = self.mantissa.unsigned_abs();
        let mut at = DIGITS_LEN;
        loop {
            at -= 1;
            buf[at] = b'0' + (value % 10) as u8;
            value /= 10;
            if value == 0 {
                break;
            }
        }
        &buf[at..]
    }

    /// Appends the venue text (`0.00100000`, `45285.2`, `-3`).
    pub fn write_ascii(self, out: &mut Vec<u8>) {
        let mut buf = [0u8; TEXT_LEN];
        out.extend_from_slice(self.render(&mut buf));
    }

    /// Renders the text right-aligned in `buf` and returns the used tail.
    fn render(self, buf: &mut [u8; TEXT_LEN]) -> &[u8] {
        let mut value = self.mantissa.unsigned_abs();
        let mut at = TEXT_LEN;
        let mut written = 0u8;
        loop {
            if self.scale > 0 && written == self.scale {
                at -= 1;
                buf[at] = b'.';
            }
            at -= 1;
            buf[at] = b'0' + (value % 10) as u8;
            value /= 10;
            written += 1;
            if value == 0 && written > self.scale {
                break;
            }
        }
        if self.mantissa < 0 {
            at -= 1;
            buf[at] = b'-';
        }
        &buf[at..]
    }

    fn normalized(self) -> (i64, u8) {
        let (mut mantissa, mut scale) = (self.mantissa, self.scale);
        while scale > 0 && mantissa % 10 == 0 {
            mantissa /= 10;
            scale -= 1;
        }
        (mantissa, scale)
    }
}

/// Longest text: sign, 19 digits, point (or `-0.` and 18 fraction digits).
const TEXT_LEN: usize = 24;
pub const DIGITS_LEN: usize = 20;

#[inline(always)]
fn accumulate(mantissa: u64, digit: u8) -> Result<u64, ParseError> {
    mantissa
        .checked_mul(10)
        .and_then(|shifted| shifted.checked_add(u64::from(digit)))
        .ok_or(ParseError::Range)
}

/// Digits of an exponent with optional sign, must be non-empty and ends the text.
fn parse_exponent(text: &[u8]) -> Result<i32, ParseError> {
    let (negative, digits) = match text.split_first() {
        Some((b'-', tail)) => (true, tail),
        Some((b'+', tail)) => (false, tail),
        _ => (false, text),
    };
    if digits.is_empty() || digits.len() > 3 {
        return Err(ParseError::Syntax);
    }
    let mut value = 0i32;
    for &byte in digits {
        let digit = byte.wrapping_sub(b'0');
        if digit > 9 {
            return Err(ParseError::Syntax);
        }
        value = value * 10 + i32::from(digit);
    }
    Ok(if negative { -value } else { value })
}

impl PartialEq for Decimal {
    #[inline]
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other) == Ordering::Equal
    }
}

impl Eq for Decimal {}

impl PartialOrd for Decimal {
    #[inline]
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for Decimal {
    #[inline]
    fn cmp(&self, other: &Self) -> Ordering {
        if self.scale == other.scale {
            return self.mantissa.cmp(&other.mantissa);
        }
        let (a, b) = if self.scale < other.scale {
            (
                i128::from(self.mantissa) * POW10_I128[usize::from(other.scale - self.scale)],
                i128::from(other.mantissa),
            )
        } else {
            (
                i128::from(self.mantissa),
                i128::from(other.mantissa) * POW10_I128[usize::from(self.scale - other.scale)],
            )
        };
        a.cmp(&b)
    }
}

impl Hash for Decimal {
    fn hash<H: Hasher>(&self, state: &mut H) {
        self.normalized().hash(state);
    }
}

impl fmt::Display for Decimal {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let mut buf = [0u8; TEXT_LEN];
        f.write_str(std::str::from_utf8(self.render(&mut buf)).unwrap_or(""))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn d(text: &str) -> Decimal {
        Decimal::parse(text).unwrap_or_else(|e| panic!("{text}: {e}"))
    }

    #[test]
    fn text_round_trips_with_trailing_zeros() {
        for text in [
            "0",
            "1",
            "-1",
            "0.5",
            "45285.2",
            "0.00100000",
            "100.00",
            "-0.001",
            "0.000000000000000001",
            "9223372036854775807",
            "12345678901.12345678",
            "0.0",
        ] {
            assert_eq!(d(text).to_string(), text, "{text}");
        }
    }

    #[test]
    fn f64_matches_text_parse_bit_for_bit() {
        for text in [
            "0.1",
            "0.2",
            "0.3",
            "45285.2",
            "0.00100000",
            "1e-7",
            "123456789.123456789",
            "0.00001234",
            "9007199254740993",
            "9223372036854775807",
            "1.7976931348623157",
            "0.000000000000000001",
            "9999999999.99999999",
        ] {
            let expected: f64 = text.parse().unwrap();
            assert_eq!(d(text).to_f64().to_bits(), expected.to_bits(), "{text}");
        }
    }

    #[test]
    fn ordering_is_by_value_across_scales() {
        assert_eq!(d("1.50"), d("1.5"));
        assert!(d("1.05") < d("1.5"));
        assert!(d("-2") < d("-1.99"));
        assert!(d("0.0000001") < d("0.001"));
        assert_eq!(d("1.50").cmp(&d("1.5")), Ordering::Equal);
    }

    #[test]
    fn equal_values_hash_equal() {
        use std::collections::hash_map::DefaultHasher;
        let hash = |x: Decimal| {
            let mut h = DefaultHasher::new();
            x.hash(&mut h);
            h.finish()
        };
        assert_eq!(hash(d("1.50")), hash(d("1.5")));
        assert_eq!(hash(d("100")), hash(d("100.000")));
    }

    #[test]
    fn exponent_folds_into_scale() {
        assert_eq!(d("1e-7").to_string(), "0.0000001");
        assert_eq!(d("1.5E3").to_string(), "1500");
        assert_eq!(d("2.5e+1").to_string(), "25");
    }

    #[test]
    fn rejects_bad_text() {
        for text in [
            "", "-", ".5", "5.", "+1", "1 ", "1,5", "abc", "1e", "1e+", "--1", "1.2.3",
        ] {
            assert_eq!(Decimal::parse(text), Err(ParseError::Syntax), "{text:?}");
        }
        for text in [
            "9223372036854775808",
            "1.0000000000000000001",
            "1e30",
            "1e-30",
        ] {
            assert_eq!(Decimal::parse(text), Err(ParseError::Range), "{text:?}");
        }
    }

    #[test]
    fn digits_drop_point_and_leading_zeros() {
        let mut buf = [0u8; DIGITS_LEN];
        assert_eq!(d("0.00100000").digits(&mut buf), b"100000");
        assert_eq!(d("45285.2").digits(&mut buf), b"452852");
        assert_eq!(d("0").digits(&mut buf), b"0");
        assert_eq!(d("0.00").digits(&mut buf), b"0");
    }

    #[test]
    fn is_sixteen_bytes() {
        assert_eq!(std::mem::size_of::<Decimal>(), 16);
    }

    #[test]
    fn random_values_round_trip_and_match_f64() {
        let mut state = 0x9E37_79B9_7F4A_7C15u64;
        let mut next = || {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            state
        };
        for _ in 0..20_000 {
            let scale = (next() % 19) as u8;
            let mantissa = (next() >> (next() % 60)) as i64 >> 1;
            let value = Decimal::new(mantissa, scale).unwrap();
            let text = value.to_string();
            let back = d(&text);
            assert_eq!(back.mantissa(), mantissa);
            assert_eq!(back.scale(), scale);
            assert_eq!(
                value.to_f64().to_bits(),
                text.parse::<f64>().unwrap().to_bits(),
                "{text}"
            );
        }
    }
}
