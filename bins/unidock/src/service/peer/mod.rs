//! Peer identity, service paths, host client, and policy grant daemon.

mod client;
mod config;
mod daemon;

pub use client::client;
pub(in crate::service) use client::{
    direct_command, host_response_validator, revoke_remote_with_paths,
};
pub use config::{ServicePaths, identify, peers};
pub use daemon::policy;
