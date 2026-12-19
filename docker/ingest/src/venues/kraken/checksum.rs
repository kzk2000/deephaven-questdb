//! The book checksum of the `book` channel.
//!
//! <https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2.md>: CRC32 over the top 10 asks (low to
//! high) then the top 10 bids (high to low), whatever depth is subscribed. Each level contributes its price and
//! then its quantity as sent (trailing zeros kept), with the decimal point and leading zeros removed.

use crate::book::BookView;
use crate::decimal::DIGITS_LEN;

/// `scratch` is cleared first and reused, so the check allocates nothing.
pub fn kraken_checksum(view: &BookView<'_>, scratch: &mut Vec<u8>) -> u32 {
    scratch.clear();
    let mut buf = [0u8; DIGITS_LEN];
    for level in view
        .asks_best_first()
        .take(10)
        .chain(view.bids_best_first().take(10))
    {
        scratch.extend_from_slice(level.price.digits(&mut buf));
        scratch.extend_from_slice(level.size.digits(&mut buf));
    }
    crc32fast::hash(scratch)
}
