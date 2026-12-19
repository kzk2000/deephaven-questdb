//! Tables, views and their settings: create what is missing, change only what differs.
//!
//! The DDL is the one `docker/cryptofeed/src/init_questdb_tables.py` runs, statement for statement. Every ALTER
//! ends the push subscriptions on its table, so each `ensure_*` reads the current state first and alters only on
//! a difference ([`InitReport::altered`] lists what changed; a second run must list nothing).
//!
//! A missing core table or a `timestamp` that is not `TIMESTAMP_NS` is an error here ([`SchemaError::Wrong`]):
//! the Python init only warned. [`init_retrying`] keeps trying so a start waits for QuestDB.

mod ddl;
mod ensure;
mod settings;

pub use ddl::{LIQUIDITY_LONG_COLUMNS, STATS_EXTRA_COLUMNS, liquidity_double_columns};
pub use ensure::{InitReport, SchemaError, init, init_retrying};
pub use settings::{Settings, Table};
