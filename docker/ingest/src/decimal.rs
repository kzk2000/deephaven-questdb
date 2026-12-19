//! An exact decimal for venue prices and sizes.
//!
//! # Representation: one `i128`, mantissa and scale packed (16 bytes, `Copy`)
//!
//! The value is `mantissa / 10^scale`, with the scale being the number of fraction digits of the text
//! it was parsed from. The `i128` holds `mantissa << 6 | scale`. That is everything a book needs:
//!
//! * **Ordering and equality** are exact and by value (`1.50 == 1.5`). Equal scales, which is every
//!   comparison inside one book in practice, compare the two packed integers (the scale is in the low
//!   bits and equal, so the order is the mantissa's). Mixed scales widen one side by a power of ten.
//! * **The `f64`** is `mantissa / 10^scale`. While the mantissa is at most 2^53 and the scale at most
//!   22 both operands are exact doubles, and one IEEE division is correctly rounded, so the result is
//!   bit-identical to parsing the text (Clinger's fast path, which is also what Python's `float()` gives).
//!   Trailing zeros of a large mantissa (`12345678901.00000000`) are divided out first to reach that
//!   path. Anything else takes the slow path through `str::parse::<f64>`, also correctly rounded.
//! * **The venue text** is rebuilt exactly, trailing zeros included (`0.00100000`), which Kraken and OKX
//!   checksums need. The scale is the only thing that keeps them.
//!
//! Range: 36 digits of mantissa (121 bits) and 36 decimals. Real values need far less: prices 1e-10 to
//! 1e7, sizes up to about 1e12 with 8 decimals (1e20, which is over `i64`), and low-priced coins keep
//! growing. An `i64` mantissa would reject sizes like `12,345,678,901.00000000` (19 digits), and a
//! rejected level is a silently wrong book. Anything outside the range is a [`ParseError`]: the adapter
//! must then invalidate the book (`Book::reject_unparsable`), never skip the level.
//!
//! Why not the alternatives: `f64` loses the text and cannot be a map key; a fixed 1e-18 `i128` costs the
//! same 16 bytes but no text scale; `u64` ticks would need per-instrument tick sizes.
//!
//! Negative zero is not preserved (`-0.0` parses to `0`); no venue sends it.

use std::cmp::Ordering;
use std::fmt;
use std::hash::{Hash, Hasher};

/// Most fraction digits accepted.
pub const MAX_SCALE: u8 = 36;

/// Largest mantissa magnitude: 2^121 - 1, so that `mantissa << 6` fits an `i128`.
const MAX_MANTISSA: u128 = (1 << 121) - 1;

const SCALE_BITS: u32 = 6;
const SCALE_MASK: i128 = (1 << SCALE_BITS) - 1;

const POW10_F64: [f64; 23] = [
    1e0, 1e1, 1e2, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9, 1e10, 1e11, 1e12, 1e13, 1e14, 1e15, 1e16,
    1e17, 1e18, 1e19, 1e20, 1e21, 1e22,
];

const POW10_I128: [i128; 39] = {
    let mut table = [1i128; 39];
    let mut i = 1;
    while i < 39 {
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
    /// More than 36 significant digits, or more than [`MAX_SCALE`] decimals.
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
#[derive(Clone, Copy, Default)]
pub struct Decimal {
    /// `mantissa << 6 | scale`.
    packed: i128,
}

impl Decimal {
    pub const ZERO: Self = Self { packed: 0 };

    /// `mantissa / 10^scale`; `None` for a scale above [`MAX_SCALE`] or a mantissa above 36 digits.
    pub fn new(mantissa: i128, scale: u8) -> Option<Self> {
        (scale <= MAX_SCALE && mantissa.unsigned_abs() <= MAX_MANTISSA)
            .then(|| Self::pack(mantissa, scale))
    }

    #[inline(always)]
    fn pack(mantissa: i128, scale: u8) -> Self {
        Self {
            packed: (mantissa << SCALE_BITS) | i128::from(scale),
        }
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
        let mut mantissa = Accumulator::default();
        let mut integer_digits = 0usize;
        while let Some((&byte, tail)) = rest.split_first() {
            let digit = byte.wrapping_sub(b'0');
            if digit > 9 {
                break;
            }
            mantissa.push(digit)?;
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
                mantissa.push(digit)?;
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
            let factor = POW10_I128
                .get(scale.unsigned_abs() as usize)
                .ok_or(ParseError::Range)?;
            let widened = mantissa
                .wide()
                .checked_mul(*factor as u128)
                .ok_or(ParseError::Range)?;
            mantissa = Accumulator::from_wide(widened)?;
            scale = 0;
        }
        let wide = mantissa.wide();
        if scale > i32::from(MAX_SCALE) || wide > MAX_MANTISSA {
            return Err(ParseError::Range);
        }
        let magnitude = wide as i128;
        Ok(Self::pack(
            if negative { -magnitude } else { magnitude },
            scale as u8,
        ))
    }

    pub fn mantissa(self) -> i128 {
        self.packed >> SCALE_BITS
    }

    pub fn scale(self) -> u8 {
        (self.packed & SCALE_MASK) as u8
    }

    pub fn is_zero(self) -> bool {
        self.mantissa() == 0
    }

    /// The nearest `f64`, identical to parsing the text.
    #[inline]
    pub fn to_f64(self) -> f64 {
        let scale = self.scale();
        if let Ok(mut mantissa) = i64::try_from(self.mantissa()) {
            let mut scale = scale;
            // trailing zeros of a big mantissa (fixed 8 decimals) do not matter: reach the exact range
            while mantissa.unsigned_abs() > 1 << 53 && scale > 0 && mantissa % 10 == 0 {
                mantissa /= 10;
                scale -= 1;
            }
            if mantissa.unsigned_abs() <= 1 << 53 && scale <= 22 {
                return mantissa as f64 / POW10_F64[usize::from(scale)];
            }
        }
        self.to_f64_slow()
    }

    #[cold]
    fn to_f64_slow(self) -> f64 {
        let mut buf = [0u8; TEXT_LEN];
        std::str::from_utf8(self.render(&mut buf))
            .ok()
            .and_then(|text| text.parse().ok())
            .unwrap_or(f64::NAN)
    }

    /// The decimal digits of the mantissa without sign and leading zeros: the venue text with the
    /// point and leading zeros removed (Kraken's checksum input). `0` for zero.
    pub fn digits(self, buf: &mut [u8; DIGITS_LEN]) -> &[u8] {
        let mut at = DIGITS_LEN;
        put_digits(self.mantissa().unsigned_abs(), buf, &mut at, 1, None);
        &buf[at..]
    }

    /// Appends the venue text (`0.00100000`, `45285.2`, `-3`).
    pub fn write_ascii(self, out: &mut Vec<u8>) {
        let mut buf = [0u8; TEXT_LEN];
        out.extend_from_slice(self.render(&mut buf));
    }

    /// Renders the text right-aligned in `buf` and returns the used tail.
    fn render(self, buf: &mut [u8; TEXT_LEN]) -> &[u8] {
        let (mantissa, scale) = (self.mantissa(), self.scale());
        let mut at = TEXT_LEN;
        // at least scale + 1 digits, the point after the `scale` last ones
        let point = (scale > 0).then_some(usize::from(scale));
        put_digits(
            mantissa.unsigned_abs(),
            buf,
            &mut at,
            usize::from(scale) + 1,
            point,
        );
        if mantissa < 0 {
            at -= 1;
            buf[at] = b'-';
        }
        &buf[at..]
    }

    fn normalized(self) -> (i128, u8) {
        let (mut mantissa, mut scale) = (self.mantissa(), self.scale());
        while scale > 0 && mantissa % 10 == 0 {
            mantissa /= 10;
            scale -= 1;
        }
        (mantissa, scale)
    }

    #[cold]
    fn cmp_mixed(self, other: Self) -> Ordering {
        let (a, sa) = (self.mantissa(), self.scale());
        let (b, sb) = (other.mantissa(), other.scale());
        // widen the one with the smaller scale; an overflow means its magnitude exceeds the other's
        if sa < sb {
            match a.checked_mul(POW10_I128[usize::from(sb - sa)]) {
                Some(a) => a.cmp(&b),
                None if a > 0 => Ordering::Greater,
                None => Ordering::Less,
            }
        } else {
            match b.checked_mul(POW10_I128[usize::from(sa - sb)]) {
                Some(b) => a.cmp(&b),
                None if b > 0 => Ordering::Less,
                None => Ordering::Greater,
            }
        }
    }
}

/// Longest text: sign, 36 digits, point (or `-0.` and 36 fraction digits).
const TEXT_LEN: usize = 48;
pub const DIGITS_LEN: usize = 40;

/// Writes `value` right-aligned ending at `*at` (moved left), at least `min_digits` digits, with a point
/// after `point` digits when given. The 128-bit division is used only above `u64`.
fn put_digits(
    mut value: u128,
    buf: &mut [u8],
    at: &mut usize,
    min_digits: usize,
    point: Option<usize>,
) {
    let mut written = 0;
    let mut emit = |digit: u8, at: &mut usize, written: &mut usize| {
        if point == Some(*written) {
            *at -= 1;
            buf[*at] = b'.';
        }
        *at -= 1;
        buf[*at] = b'0' + digit;
        *written += 1;
    };
    while value > u128::from(u64::MAX) {
        emit((value % 10) as u8, at, &mut written);
        value /= 10;
    }
    let mut small = value as u64;
    loop {
        emit((small % 10) as u8, at, &mut written);
        small /= 10;
        if small == 0 && written >= min_digits {
            break;
        }
    }
}

/// Digit accumulation in a `u64` (the usual case) that widens to `u128` only when needed: 128-bit
/// multiplies and divisions cost several times more.
#[derive(Default)]
struct Accumulator {
    small: u64,
    /// Set once the value no longer fits `u64`.
    wide: Option<u128>,
}

impl Accumulator {
    #[inline(always)]
    fn push(&mut self, digit: u8) -> Result<(), ParseError> {
        if let Some(wide) = &mut self.wide {
            if *wide > MAX_MANTISSA / 10 {
                return Err(ParseError::Range);
            }
            *wide = *wide * 10 + u128::from(digit);
        } else if self.small <= (u64::MAX - 9) / 10 {
            self.small = self.small * 10 + u64::from(digit);
        } else {
            self.wide = Some(u128::from(self.small) * 10 + u128::from(digit));
        }
        Ok(())
    }

    fn wide(&self) -> u128 {
        self.wide.unwrap_or(u128::from(self.small))
    }

    fn from_wide(value: u128) -> Result<Self, ParseError> {
        if value > MAX_MANTISSA {
            return Err(ParseError::Range);
        }
        Ok(Self {
            small: 0,
            wide: Some(value),
        })
    }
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
        // same scale (the low bits): the packed order is the mantissa order
        if (self.packed ^ other.packed) & SCALE_MASK == 0 {
            return self.packed.cmp(&other.packed);
        }
        self.cmp_mixed(*other)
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

impl fmt::Debug for Decimal {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "Decimal({self})")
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
            "9999999999999999999999999999999999999",
            "0.0000000000000000000000000000000000001",
            "1e40",
            "1e-40",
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
    fn big_sizes_are_exact_and_take_the_fast_f64_path_when_trailing_zeros_allow() {
        let size = d("12345678901.00000000");
        assert_eq!(size.mantissa(), 1_234_567_890_100_000_000);
        assert_eq!(size.to_f64(), 12_345_678_901.0);
        assert_eq!(size.to_string(), "12345678901.00000000");
        assert!(d("12345678901.00000001") > size);
    }

    #[test]
    fn mixed_scale_comparison_survives_overflowing_widening() {
        let big = d("123456789012345678901234567890123456");
        let tiny = d("0.000000000000000000000000000000000001");
        assert!(big > tiny);
        assert!(tiny < big);
        assert!(d("-123456789012345678901234567890123456") < tiny);
        assert_eq!(big.cmp(&big), Ordering::Equal);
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
            let scale = (next() % 37) as u8;
            let wide = (i128::from(next()) << 64) | i128::from(next());
            let mantissa = (wide >> (next() % 128)) % 10i128.pow(36);
            let mantissa = if next() % 2 == 0 { -mantissa } else { mantissa };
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
