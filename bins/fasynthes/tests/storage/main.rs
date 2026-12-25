//! E04. Run only on a fresh tests/cluster.sh cluster, never on a service database.
mod codec;
mod layers;
mod measure;
#[path = "../support/mod.rs"]
mod support;

use anyhow::Result;

#[tokio::test]
#[ignore = "fresh cluster, release only"]
async fn storage() -> Result<()> {
    measure::run_storage().await
}
