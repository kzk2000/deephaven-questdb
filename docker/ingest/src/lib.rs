//! Market data ingest: exchange WebSockets -> normalised events -> rows -> QuestDB over QWP.
//!
//! Dependencies point one way: `venues` -> `events` -> `book` / `derive` -> `rows` -> `writer`.
//! Venue code knows nothing about QuestDB, and the writer knows nothing about venues.

pub mod app;
pub mod book;
pub mod config;
pub mod decimal;
pub mod derive;
pub mod events;
pub mod instrument;
pub mod rows;
pub mod schema;
pub mod sql;
pub mod stats;
pub mod time;
pub mod transport;
pub mod venues;
pub mod writer;
