pub mod anchor;
mod child;
pub mod extension_runner;
mod files;
pub mod host;
pub mod policy_client;
pub mod shredding;
pub use child::*;
pub use files::*;
use std::io::Read;
pub fn nonce() -> anyhow::Result<String> {
    let mut buf = [0; 16];
    std::fs::File::open("/dev/urandom")?.read_exact(&mut buf)?;
    Ok(hex::encode(buf))
}

#[cfg(feature = "portal")]
pub mod portal;
