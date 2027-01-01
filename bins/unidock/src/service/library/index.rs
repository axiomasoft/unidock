//! Trusted operator commands. Never dispatch these from a host request.
use anyhow::{Result, ensure};
use serde_json::{Value, json};
use sqlx::PgConnection;
use unidock_io::policy_client::Policy;
use unidock_model::Error;
use unidock_pg::search::{Library, stage};

pub async fn command(db: &mut PgConnection, policy: &Policy, args: &[String]) -> Result<Value> {
    let generation = match args {
        [op] if op == "index" => {
            let staged = stage(db, policy).await?;
            Library {
                permit: &policy.library()?,
                policy,
            }
            .publish(db, staged)
            .await?
        }
        [op, expected] if op == "rollback-index" => {
            let expected: i64 = expected.parse().map_err(|_| Error::BadSchema)?;
            ensure!(expected > 0, Error::BadSchema);
            Library {
                permit: &policy.library()?,
                policy,
            }
            .rollback_index(db, expected)
            .await?
        }
        _ => anyhow::bail!(Error::BadSchema),
    };
    Ok(json!({"generation":generation}))
}
