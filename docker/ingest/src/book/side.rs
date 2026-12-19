//! One side of a book: levels in a `Vec` sorted so that the **best level is last**.
//!
//! Updates concentrate near the best price, so inserting and deleting there moves only a few
//! elements, popping the best is free and a lookup gallops from the end. The benchmark in
//! `benches/book.rs` compares this with a `BTreeMap` (see the module docs of `book`).

use crate::decimal::Decimal;
use crate::events::Level;
use std::cmp::Ordering;

/// `BID`: ascending by price, the highest bid last. Otherwise descending, the lowest ask last.
#[derive(Clone, Debug, Default)]
pub struct Side<const BID: bool> {
    levels: Vec<Level>,
}

impl<const BID: bool> Side<BID> {
    #[inline(always)]
    fn order(a: &Decimal, b: &Decimal) -> Ordering {
        if BID { a.cmp(b) } else { b.cmp(a) }
    }

    /// Levels worst first, best last.
    pub fn as_slice(&self) -> &[Level] {
        &self.levels
    }

    pub fn best(&self) -> Option<&Level> {
        self.levels.last()
    }

    /// Index of `price`, or where it would go.
    #[inline]
    fn locate(&self, price: &Decimal) -> Result<usize, usize> {
        let levels = &self.levels;
        let n = levels.len();
        let mut bound = 1usize;
        while bound <= n && Self::order(&levels[n - bound].price, price) == Ordering::Greater {
            bound *= 2;
        }
        let low = n.saturating_sub(bound);
        let high = n - bound / 2;
        match levels[low..high].binary_search_by(|l| Self::order(&l.price, price)) {
            Ok(i) => Ok(low + i),
            Err(i) => Err(low + i),
        }
    }

    /// Insert, replace or (size zero) delete one level; true if the book changed.
    #[inline]
    pub fn apply(&mut self, level: Level) -> bool {
        match self.locate(&level.price) {
            Ok(at) => {
                if level.size.is_zero() {
                    self.levels.remove(at);
                    true
                } else {
                    let changed = self.levels[at].size != level.size;
                    self.levels[at] = level;
                    changed
                }
            }
            Err(at) => {
                if level.size.is_zero() {
                    return false;
                }
                self.levels.insert(at, level);
                true
            }
        }
    }

    /// Replaces the side with `levels` (any order, zero sizes skipped, the last of equal prices
    /// wins). True if the content changed.
    pub fn replace(&mut self, levels: &[Level], scratch: &mut Vec<Level>) -> bool {
        scratch.clear();
        scratch.extend(levels.iter().filter(|l| !l.size.is_zero()).copied());
        scratch.sort_by(|a, b| Self::order(&a.price, &b.price));
        // keep the last of each run of equal prices
        let mut write = 0;
        for read in 0..scratch.len() {
            if read + 1 < scratch.len()
                && Self::order(&scratch[read].price, &scratch[read + 1].price) == Ordering::Equal
            {
                continue;
            }
            scratch[write] = scratch[read];
            write += 1;
        }
        scratch.truncate(write);
        let changed = *scratch != self.levels;
        std::mem::swap(&mut self.levels, scratch);
        changed
    }

    /// Drops the worst levels beyond `depth`.
    pub fn truncate_worst(&mut self, depth: usize) {
        let excess = self.levels.len().saturating_sub(depth);
        if excess > 0 {
            self.levels.drain(..excess);
        }
    }
}
