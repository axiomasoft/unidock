use super::*;
use std::io::Write;
use unidock_pg::search::Library;

// This is the operator interface inside the trusted coordinator, never
// a host-supplied SQL endpoint. Peer identity binds the policy and actor.
pub async fn command(db: &mut PgConnection, policy: &Policy, args: &[String]) -> Result<Value> {
    #[cfg(feature = "ocr-trial")]
    if let [op, selection @ ..] = args
        && op == "ocr"
    {
        unidock_cli::ocr::command(
            db,
            policy,
            &files(),
            Settings::load()?.ocr_policy(),
            selection,
            |result| Ok(writeln!(std::io::stdout().lock(), "{result}")?),
        )
        .await?;
        return Ok(Value::Null);
    }
    if let [op, selection @ ..] = args
        && op == "rebuild"
    {
        return pg::rebuild::command(
            db,
            policy,
            &unidock_cli::reader_spec(&worker()?)?,
            selection,
        )
        .await;
    }
    if args == ["index"] {
        let staged = pg::search::stage(db, policy).await?;
        let permit = policy.library()?;
        let generation = Library {
            permit: &permit,
            policy,
        }
        .publish(db, staged)
        .await?;
        return Ok(json!({"generation":generation}));
    }
    let permit = policy.library()?;
    let lib = Library {
        permit: &permit,
        policy,
    };
    let (op, rest) = args.split_first().context(Error::BadSchema)?;
    let result = match (op.as_str(), rest) {
        ("analyze", [key, plan]) => {
            let handler = unidock_core::local::Technical;
            pg::local::register(db, &handler).await?;
            json!({"run":lib.analyze(db,key,&serde_json::from_str(plan)?,&handler,&[]).await?})
        }
        ("outcome", [id]) => lib.outcome(db, id, &[]).await?,
        ("lookup", [q, ..]) if rest.len() <= 2 => {
            lib.lookup(
                db,
                &serde_json::from_str(q)?,
                rest.get(1).map(String::as_str),
            )
            .await?
        }
        ("start", [q]) => json!({"scan":lib.start(db,&serde_json::from_str(q)?).await?}),
        ("next", [id, n]) => lib.next(db, id, n.parse()?).await?,
        ("report", [id, pos]) => lib.report(db, id, pos.parse()?).await?,
        ("tag", [rev, ns, label, shared, key, on]) => {
            lib.tag(
                db,
                rev,
                [ns.clone(), label.clone()],
                shared.parse()?,
                key,
                on.parse()?,
            )
            .await?;
            json!(true)
        }
        _ => anyhow::bail!(Error::BadSchema),
    };
    permit.check()?;
    let mut out = std::io::stdout().lock();
    writeln!(out, "{result}")?;
    Ok(Value::Null)
}
