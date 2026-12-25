//! Synthetic pixel fixtures 0,8 and x1000. No corpus labels or real models.
mod correction;
mod helpers;
mod routing;
#[path = "../support/mod.rs"]
mod support;

use anyhow::Result;

#[tokio::test]
async fn layered_correction() -> Result<()> {
    correction::layered_correction().await
}

#[tokio::test]
async fn missing_basis_and_history() -> Result<()> {
    correction::missing_basis_and_history().await
}

#[tokio::test]
async fn cpu_route_and_specialist() -> Result<()> {
    routing::cpu_route_and_specialist().await
}

#[tokio::test]
async fn stale_computation_and_new_analysis() -> Result<()> {
    routing::stale_computation_and_new_analysis().await
}
