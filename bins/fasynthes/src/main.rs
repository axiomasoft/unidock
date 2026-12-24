use anyhow::{Context, Result};
use std::env;
#[cfg(feature = "lab")]
mod lab;
mod service;
#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let op = env::args().nth(1).context("operation")?;
    #[cfg(feature = "lab")]
    if env::var_os("FS_LAB").is_some() {
        return lab::run().await;
    }
    match service::run(&op).await {
        Ok(result) => {
            if !result.is_null() {
                println!("{result}");
            }
            if result["status"] == "error" {
                std::process::exit(2)
            }
            Ok(())
        }
        Err(e) => anyhow::bail!("{}", service::reason(&e)),
    }
}
