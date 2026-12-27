//! Atomic revocation coordinator: updates authority via protected RPC, appends `/journal/denials`
//! under `LOCK_EX`, and reconciles PostgreSQL `lib_gate` before releasing the barrier lock.
use super::*;

pub async fn revoke_atomic(settings: Settings, args: &[String]) -> Result<Value> {
    let paths = ServicePaths::default();
    let [path] = args else {
        anyhow::bail!(Error::BadSchema);
    };
    let denial = Denial(path.clone());
    denial.fields()?;
    let mut db = settings.connection("coordinator").await?;
    install::migrations(&mut db).await?;
    let space: String = query_scalar("SELECT space::text FROM lib_gate WHERE policy_sha=$1")
        .bind(digest(&state::config()?))
        .fetch_one(&mut db)
        .await?;
    ensure!(
        space == fs::read_to_string(paths.journal_space()).context(Error::Journal)?,
        Error::Journal
    );
    let (epoch, _) = unidock_cli::revoke_and_reconcile(
        &mut db,
        &paths.authority_dir,
        &paths.journal_dir,
        &denial,
        |d| peer::revoke_remote_with_paths(&paths, d),
    )
    .await?;
    check(&mut db).await?;
    Ok(json!({"epoch": epoch, "reconciled": true, "denial": path}))
}
