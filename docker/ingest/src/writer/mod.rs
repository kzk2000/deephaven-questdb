//! The only owner of the QWP sender: stamps rows, guards replays, batches, publishes to the spool.
//!
//! ```text
//! feeds --Feed::send--> bounded queue --> writer thread: stamp, guard, batch --> Wire (QWP sender) --> spool --> QuestDB
//! ```
//!
//! * **One thread, one sender.** The thread blocks on the queue while idle and drives the sender itself
//!   (`qwp_ws_progress=manual`), so an idle service costs no CPU.
//! * **Stamp**: `max(now, previous + 1)` over all four tables, in append order (`stamp.rs`).
//! * **Start order** (`Writer::start`): connect, spool confirmed, WAL applied, stamp seeded, guard seeded, then rows
//!   are accepted. Nothing is stamped before the stamp can start above everything stored.
//! * **Rejections**: a terminal one replaces only the sender, with backoff (1 s to 60 s); the feeds keep running and
//!   the rows wait in `pending`; when that fills, the queue fills and new rows are dropped and counted `discarded`.
//! * **Flush policy** (`config::FlushPolicy`): when the frame is published to the spool.
//!
//! `core.rs` holds the logic and is tested with a fake [`Wire`]; `qwp.rs` is the real connection.

mod config;
mod core;
mod encode;
mod guard;
mod metrics;
mod qwp;
mod reserve;
mod run;
mod stamp;
mod start;
mod wire;

pub use config::{Config, FlushPolicy};
/// The encoder, public only so `benches/hot_path.rs` can time it.
pub use encode::encode as encode_for_bench;
pub use guard::TradeGuard;
pub use metrics::{Channel, ChannelSnapshot, Metrics, Snapshot, State};
pub use qwp::{QwpConnector, classify};
pub use run::{Feed, StartError, Writer};
pub use stamp::Stamper;
pub use start::{STAMPED_TABLES, newest_stamp, seed_guard, seed_query, wait_wal_applied};
pub use wire::{Connector, Stamped, Wire, WireError, WireStatus};
