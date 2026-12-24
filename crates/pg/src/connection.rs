use super::*;

pub fn version(number: i32, encoding: &str) -> Result<()> {
    ensure!(
        number / 10000 == 19 && encoding == "UTF8",
        "PostgreSQL 19 UTF8 required"
    );
    Ok(())
}
pub async fn connect(socket: &Path, database: &str, user: &str) -> Result<PgConnection> {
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
        .options([("statement_timeout", "5000"), ("lock_timeout", "3000")]);
    let mut db = PgConnection::connect_with(&opts).await?;
    let row = query(
        "SELECT current_setting('server_version_num')::int,current_setting('server_encoding'),
         inet_server_addr() IS NULL AND NOT pg_is_in_recovery()",
    )
    .fetch_one(&mut db)
    .await?;
    version(row.get(0), row.get(1))?;
    ensure!(row.get::<bool, _>(2), "local primary required");
    sqlx::raw_sql(
        "SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL READ COMMITTED;
         SET search_path=pg_catalog,fs,sink,pg_temp",
    )
    .execute(&mut db)
    .await?;
    Ok(db)
}
pub async fn ready(db: &mut PgConnection, barrier: (i64, String), spec: &Value) -> Result<()> {
    let ok: bool = query_scalar(
        "SELECT EXISTS(SELECT FROM gate WHERE ready AND epoch=$1 AND watermark=$2)
         AND EXISTS(SELECT FROM handler WHERE spec=$3 AND manifest=$4 AND status='enabled' AND kind='reader')",
    )
    .bind(barrier.0)
    .bind(barrier.1)
    .bind(digest(spec))
    .bind(spec)
    .fetch_one(db)
    .await?;
    ensure!(ok, "Denied");
    Ok(())
}
