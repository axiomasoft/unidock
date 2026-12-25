use anyhow::{Result, ensure};
use fasynthes_model::*;
use serde_json::{Value, json};
use sqlx::{
    Connection, PgConnection, Row,
    postgres::{PgConnectOptions, PgSslMode},
    query, query_scalar,
};
use std::path::Path;

mod catalog;
mod connection;
#[cfg(feature = "lab")]
mod lab;
pub mod local;
mod policy;
pub mod search;
#[path = "storage/mod.rs"]
mod store;

pub(crate) use catalog::authority;
pub use catalog::host_refs::*;
pub use catalog::{delivery, queue, revocation};
pub use connection::{Timeouts, connect, ready, version};
#[cfg(feature = "lab")]
pub use lab::*;
pub use policy::bootstrap::initialize;
pub use policy::{extensions, installation, review, seed};
pub use store::{blocks, host_read, pages, usage as storage};
