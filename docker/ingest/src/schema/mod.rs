//! Tables, views and their settings: create what is missing, change only what differs.
//!
//! Every ALTER ends the push subscriptions on its table, so each `ensure_*` reads the current state first and alters only on
//! a difference ([`InitReport::altered`] lists what changed; a second run must list nothing).
//!
//! A `timestamp` that is not `TIMESTAMP_NS` is an error ([`SchemaError::Wrong`]) that ends the process with exit
//! code 3: no retry repairs it. Any other failure is retried by [`init_retrying`], so a start waits for QuestDB.

mod ddl;
mod ensure;
mod refresh;
mod settings;

pub use ddl::{LIQUIDITY_LONG_COLUMNS, STATS_EXTRA_COLUMNS, liquidity_double_columns};
pub use ensure::{InitReport, SchemaError, init, init_retrying};
pub use refresh::Schedule;
pub use settings::{Settings, Table};
