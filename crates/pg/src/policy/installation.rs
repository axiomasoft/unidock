use crate::*;
use fasynthes_model::Error;

const HISTORY: &[(i32, &str)] = include!(concat!(env!("OUT_DIR"), "/history.rs"));

pub async fn migrations(db: &mut PgConnection) -> Result<()> {
    let installed: Vec<(i32, String)> =
        sqlx::query_as("SELECT version,sha FROM install.history ORDER BY version")
            .fetch_all(db)
            .await?;
    ensure!(
        installed
            .iter()
            .map(|(version, sha)| (*version, sha.as_str()))
            .eq(HISTORY.iter().copied()),
        Error::Migrations
    );
    Ok(())
}
