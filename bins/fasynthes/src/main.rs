use anyhow::{Context, Result};
use std::env;
mod service;
#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let op = env::args().nth(1).context("operation")?;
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
