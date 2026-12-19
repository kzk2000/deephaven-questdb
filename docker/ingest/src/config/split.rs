//! Splitting an exchange's symbols over connections.

use std::num::NonZeroUsize;

/// Split `items` into the fewest chunks of at most `max` items, as even as possible: the sizes
/// differ by at most one, larger chunks first, order kept. Empty input gives no chunk.
pub fn split_symbols<T>(items: &[T], max: NonZeroUsize) -> Vec<&[T]> {
    let n = items.len();
    if n == 0 {
        return Vec::new();
    }
    let chunks = n.div_ceil(max.get());
    let (base, extra) = (n / chunks, n % chunks);
    let mut out = Vec::with_capacity(chunks);
    let mut at = 0;
    for i in 0..chunks {
        let len = base + usize::from(i < extra);
        out.push(&items[at..at + len]);
        at += len;
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sizes(n: usize, max: usize) -> Vec<usize> {
        let v: Vec<usize> = (0..n).collect();
        split_symbols(&v, NonZeroUsize::new(max).unwrap())
            .iter()
            .map(|c| c.len())
            .collect()
    }

    #[test]
    fn splits_evenly() {
        assert_eq!(sizes(0, 100), Vec::<usize>::new());
        assert_eq!(sizes(1, 100), vec![1]);
        assert_eq!(sizes(100, 100), vec![100]);
        assert_eq!(sizes(101, 100), vec![51, 50]);
        assert_eq!(sizes(250, 100), vec![84, 83, 83]);
        assert_eq!(sizes(7, 1), vec![1; 7]);
    }

    #[test]
    fn keeps_order_and_covers_everything() {
        for n in 0..300 {
            for max in [1, 2, 3, 50, 100, 299] {
                let v: Vec<usize> = (0..n).collect();
                let chunks = split_symbols(&v, NonZeroUsize::new(max).unwrap());
                let flat: Vec<usize> = chunks.iter().flat_map(|c| c.iter().copied()).collect();
                assert_eq!(flat, v);
                assert!(chunks.iter().all(|c| !c.is_empty() && c.len() <= max));
                let (lo, hi) = (
                    chunks.iter().map(|c| c.len()).min().unwrap_or(0),
                    chunks.iter().map(|c| c.len()).max().unwrap_or(0),
                );
                assert!(hi - lo <= 1);
                assert_eq!(chunks.len(), n.div_ceil(max));
            }
        }
    }
}
