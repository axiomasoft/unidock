use super::*;
use unidock_model::Error;

pub fn version(number: i32, encoding: &str) -> Result<()> {
    ensure!(
        number / 10000 == 19 && encoding == "UTF8",
        "PostgreSQL 19 UTF8 required"
    );
    Ok(())
}
#[derive(Clone, Copy, serde::Deserialize, serde::Serialize)]
#[serde(default, deny_unknown_fields)]
pub struct Timeouts {
    pub statement_ms: u32,
    pub lock_ms: u32,
}

impl Default for Timeouts {
    fn default() -> Self {
        Self {
            statement_ms: 5000,
            lock_ms: 3000,
        }
    }
}

pub async fn connect(socket: &Path, database: &str, user: &str) -> Result<PgConnection> {
    Timeouts::default().connect(socket, database, user).await
}

impl Timeouts {
    pub fn validate(self) -> Result<()> {
        ensure!(
            (1..=60_000).contains(&self.statement_ms)
                && (1..self.statement_ms).contains(&self.lock_ms),
            Error::Configuration
        );
        Ok(())
    }

    pub async fn connect(self, socket: &Path, database: &str, user: &str) -> Result<PgConnection> {
        self.validate()?;
        ensure!(
            socket.is_absolute() && socket.join(".s.PGSQL.5432").exists(),
            "local socket required"
        );
        let opts = PgConnectOptions::new_without_pgpass()
            .socket(socket)
            .port(5432)
            .username(user)
            .database(database)
            .ssl_mode(PgSslMode::Disable)
            .options([
                ("statement_timeout", self.statement_ms.to_string()),
                ("lock_timeout", self.lock_ms.to_string()),
                (
                    "idle_in_transaction_session_timeout",
                    self.statement_ms.to_string(),
                ),
            ]);
        let mut db = PgConnection::connect_with(&opts).await?;
        let row = query(
            "SELECT current_setting('server_version_num')::int,current_setting('server_encoding'),
         inet_server_addr() IS NULL AND NOT pg_is_in_recovery()",
        )
        .fetch_one(&mut db)
        .await?;
        version(row.get(0), row.get(1))?;
        ensure!(row.get::<bool, _>(2), "local primary required");
        // Keep multi-word GUCs out of startup `options` (sqlx formats `-c k=v` without space escaping).
        sqlx::raw_sql(
            "SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL READ COMMITTED;
         SET search_path=pg_catalog,fs,sink,pg_temp",
        )
        .execute(&mut db)
        .await?;
        Ok(db)
    }
}

pub async fn ready(db: &mut PgConnection, barrier: (i64, String), spec: &Value) -> Result<()> {
    let ok: bool = query_scalar(
        "SELECT EXISTS(SELECT FROM lib_gate WHERE ready AND epoch=$1 AND watermark=$2)
         AND EXISTS(SELECT FROM lib_handler WHERE spec=$3 AND manifest=$4 AND status='enabled' AND kind='reader')",
    )
    .bind(barrier.0)
    .bind(barrier.1)
    .bind(digest(spec))
    .bind(spec)
    .fetch_one(db)
    .await?;
    ensure!(ok, Error::Denied);
    Ok(())
}
