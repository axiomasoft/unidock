//! Atomic revocation coordinator: updates authority via protected RPC, appends `/journal/denials`
//! under `LOCK_EX`, and reconciles PostgreSQL `lib_gate` before releasing the barrier lock.
use super::*;

fn abort_args(args: &[String]) -> Result<(&str, &str)> {
    let (snap, reason) = match args {
        [snap] => (snap, "operator_abort"),
        [snap, reason] => (snap, reason.as_str()),
        _ => anyhow::bail!(Error::BadSchema),
    };
    ensure!(id(snap) && id(reason), Error::BadSchema);
    Ok((snap, reason))
}

pub async fn abort_snapshot(settings: Settings, args: &[String]) -> Result<Value> {
    let (snap, reason) = abort_args(args)?;
    let mut db = settings.connection("coordinator").await?;
    let gate = state::check_gate(&mut db).await?;
    let aborted =
        pg::blocks::abort_building_snapshot(&mut db, gate.barrier.0, snap, reason).await?;
    Ok(json!({"aborted": aborted}))
}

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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn operator_abort_accepts_only_snapshot_and_optional_reason_code() -> Result<()> {
        assert_eq!(abort_args(&["s".into()])?, ("s", "operator_abort"));
        assert_eq!(
            abort_args(&["s".into(), "retired".into()])?,
            ("s", "retired")
        );
        for args in [
            vec![],
            vec!["".into()],
            vec!["s".into(), "free text".into()],
            vec!["s".into(), "x".repeat(161)],
            vec!["s".into(), "a".into(), "b".into()],
        ] {
            assert_eq!(
                Error::from_anyhow(&abort_args(&args).unwrap_err()),
                Some(Error::BadSchema)
            );
        }
        Ok(())
    }
}
