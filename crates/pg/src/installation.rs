use super::*;

pub async fn migrations(db: &mut PgConnection) -> Result<()> {
    let history: Vec<(i32, String)> =
        sqlx::query_as("SELECT version,sha FROM install.history ORDER BY version")
            .fetch_all(db)
            .await?;
    const SCRIPTS: &[&str] = include!(concat!(env!("OUT_DIR"), "/scripts.rs"));
    ensure!(
        history.len() == SCRIPTS.len()
            && SCRIPTS
                .iter()
                .enumerate()
                .all(|(i, s)| history[i] == (i as i32 + 1, hash(s))),
        "migration mismatch"
    );
    Ok(())
}

// Compatibility for callers of the original installation API.
pub use crate::host_refs::binding;
pub use crate::queue::{interrupted, next, recover};
