//! `2026-12-19T19:42:41.487950Z` (RFC 3339, UTC, any number of fraction digits) to nanoseconds since the epoch.

use crate::rows::Nanos;

/// `None` for anything that is not a UTC timestamp of that shape.
pub fn parse_ns(text: &str) -> Option<Nanos> {
    let b = text.as_bytes();
    if b.len() < 20
        || b[4] != b'-'
        || b[7] != b'-'
        || !matches!(b[10], b'T' | b' ')
        || b[13] != b':'
        || b[16] != b':'
    {
        return None;
    }
    let num = |from: usize, to: usize| -> Option<i64> {
        let digits = b.get(from..to)?;
        digits.iter().all(u8::is_ascii_digit).then(|| {
            digits
                .iter()
                .fold(0i64, |acc, d| acc * 10 + i64::from(d - b'0'))
        })
    };
    let (year, month, day) = (num(0, 4)?, num(5, 7)?, num(8, 10)?);
    let (hour, minute, second) = (num(11, 13)?, num(14, 16)?, num(17, 19)?);
    if !(1..=12).contains(&month)
        || !(1..=31).contains(&day)
        || hour > 23
        || minute > 59
        || second > 60
    {
        return None;
    }
    let mut at = 19;
    let mut nanos = 0i64;
    if b[at] == b'.' {
        let start = at + 1;
        at = start;
        while b.get(at).is_some_and(u8::is_ascii_digit) {
            at += 1;
        }
        let used = (at - start).min(9);
        if used == 0 {
            return None;
        }
        nanos = num(start, start + used)? * 10i64.pow(u32::try_from(9 - used).ok()?);
    }
    if &b[at..] != b"Z" {
        return None;
    }
    // days from civil (Howard Hinnant)
    let y = if month <= 2 { year - 1 } else { year };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let doy = (153 * (if month > 2 { month - 3 } else { month + 9 }) + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146_097 + doe - 719_468;
    Some(((days * 24 + hour) * 60 + minute) * 60 * 1_000_000_000 + second * 1_000_000_000 + nanos)
}

#[cfg(test)]
mod tests {
    use super::parse_ns;

    #[test]
    fn parses_known_instants() {
        assert_eq!(parse_ns("1970-01-01T00:00:00Z"), Some(0));
        assert_eq!(
            parse_ns("2000-03-01T00:00:00Z"),
            Some(951_868_800_000_000_000)
        );
        assert_eq!(
            parse_ns("2026-12-19T19:42:41.487950Z"),
            Some(1_797_709_361_487_950_000)
        );
        assert_eq!(
            parse_ns("1970-01-01T00:00:00.123456789123Z"),
            Some(123_456_789)
        );
    }

    #[test]
    fn rejects_other_shapes() {
        for bad in [
            "",
            "2026-12-19",
            "2026-12-19T19:42:41+01:00",
            "2026-13-19T19:42:41Z",
            "2026-12-19T19:42:41.Z",
        ] {
            assert_eq!(parse_ns(bad), None, "{bad}");
        }
    }
}
