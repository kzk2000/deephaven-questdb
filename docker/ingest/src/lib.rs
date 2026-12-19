//! Market data ingest: exchange WebSockets -> normalised events -> rows -> QuestDB over QWP.
//!
//! Dependencies point one way: `venues` -> `events` -> `book` / `derive` -> `rows` -> `writer`.
//! Venue code knows nothing about QuestDB, and the writer knows nothing about venues.

pub mod config;
pub mod instrument;
pub mod rows;
