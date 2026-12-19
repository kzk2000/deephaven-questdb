//! Events and books to rows, with today's (Python) semantics:
//!
//! * [`bbo`]: quotes, unchanged ones skipped, optional conflation;
//! * [`orderbook`]: top levels, conflation that never loses the last state, frozen feed rule;
//! * [`liquidity`]: `perps_liquidity` from the whole book, with Hyperliquid's aggregated books;
//! * [`convert`]: native size units to base coin, trade rows and `rx-` ids;
//! * [`conflate`]: the shared "write now or hold until due" rule and a deadline queue;
//! * [`pipeline`]: all of it for one instrument behind four calls.
//!
//! Nothing here reads a clock: every call takes the time (host nanoseconds, the stamp's receipt or a
//! timer's `now`), and held rows report when they are due.

pub mod bbo;
pub mod conflate;
pub mod convert;
pub mod liquidity;
pub mod orderbook;
pub mod pipeline;
