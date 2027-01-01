mod support;
use anyhow::Result;
use support::Lab;

#[tokio::test]
async fn isolation_is_reported_by_a_real_sandbox_without_opening_originals() -> Result<()> {
    let lab = Lab::new(false).await?;
    let before = lab.counters();
    let status = lab.worker.isolation()?;
    let fallback = match status["cgroup"].as_str() {
        Some("v2") => false,
        Some("process_group_fallback") => true,
        _ => anyhow::bail!("missing cgroup mode"),
    };
    let unsupported = match status["landlock"].as_str() {
        Some("applied") => {
            assert!(status["landlock_abi"].as_u64().is_some_and(|abi| abi > 0));
            false
        }
        Some("unsupported") => {
            assert!(status["landlock_abi"].is_null());
            true
        }
        _ => anyhow::bail!("missing Landlock status"),
    };
    assert_eq!(status["degraded"], fallback || unsupported);
    assert_eq!(lab.counters(), before);
    Ok(())
}
