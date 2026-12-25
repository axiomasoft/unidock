mod evidence;
mod helpers;
mod inventory;
#[path = "../support/mod.rs"]
mod support;
mod windows;

use anyhow::Result;

#[tokio::test]
async fn crash_worker() -> Result<()> {
    inventory::crash_worker().await
}

#[tokio::test]
async fn complete_inventory() -> Result<()> {
    inventory::complete_inventory().await
}

#[tokio::test]
async fn local_windows() -> Result<()> {
    windows::local_windows().await
}

#[tokio::test]
async fn change_versions() -> Result<()> {
    windows::change_versions().await
}

#[tokio::test]
async fn pixel_evidence() -> Result<()> {
    evidence::pixel_evidence().await
}

#[tokio::test]
async fn hidden_anchor_and_long_token() -> Result<()> {
    evidence::hidden_anchor_and_long_token().await
}

#[tokio::test]
async fn rights_and_observations() -> Result<()> {
    evidence::rights_and_observations().await
}
