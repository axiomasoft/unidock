//! Operator tuning only. Permissions, provider grants and reader safety ceilings
//! cannot be overridden by a job or by this configuration.
use super::*;
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Settings {
    pub postgres: pg::Timeouts,
    pub local_capacity_bytes: Option<i64>,
    pub host_capacity_bytes: Option<i64>,
    pub reader_attempts: u8,
    pub queue_poll_ms: u64,
    pub error_backoff_ms: u64,
    pub block_codec: pg::blocks::BlockCodec,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            postgres: pg::Timeouts::default(),
            local_capacity_bytes: None,
            host_capacity_bytes: None,
            reader_attempts: 3,
            queue_poll_ms: 1000,
            error_backoff_ms: 250,
            block_codec: pg::blocks::BlockCodec::Zstd1,
        }
    }
}

impl Settings {
    pub fn load() -> Result<Self> {
        match env::var("FS_RUNTIME") {
            Err(env::VarError::NotPresent) => Ok(Self::default()),
            Ok(raw) => Self::parse(&raw),
            Err(_) => anyhow::bail!(Error::Configuration),
        }
    }

    fn parse(raw: &str) -> Result<Self> {
        let config: Self = serde_json::from_str(raw).context(Error::Configuration)?;
        config.postgres.validate()?;
        ensure!(
            config.local_capacity_bytes.is_none_or(|n| n > 0)
                && config.host_capacity_bytes.is_none_or(|n| n > 0)
                && (1..=5).contains(&config.reader_attempts)
                && (25..=10_000).contains(&config.queue_poll_ms)
                && (25..=10_000).contains(&config.error_backoff_ms),
            Error::Configuration
        );
        Ok(config)
    }

    pub fn pools(self) -> Result<[pg::storage::Pool; 2]> {
        let [local, host] = peer::peers()?;
        Ok([
            pg::storage::Pool {
                source: local.source,
                capacity: self.local_capacity_bytes,
            },
            pg::storage::Pool {
                source: host.source,
                capacity: self.host_capacity_bytes,
            },
        ])
    }

    pub async fn connection(&self, user: &str) -> Result<PgConnection> {
        self.postgres
            .connect(Path::new("/pg"), "fs", user)
            .await
            .context(Error::Database)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn partial_configuration_uses_safe_defaults() {
        let s =
            Settings::parse(r#"{"reader_attempts":1,"postgres":{"statement_ms":6000}}"#).unwrap();
        assert_eq!(s.reader_attempts, 1);
        assert_eq!(s.postgres.lock_ms, 3000);
        assert_eq!(s.postgres.statement_ms, 6000);
        assert_eq!(s.queue_poll_ms, 1000);
        assert_eq!(
            json!(Settings::parse("{}").unwrap()),
            json!(Settings::default())
        );
    }

    #[test]
    fn rejects_unknown_duplicate_and_unbounded_settings() {
        for raw in [
            "",
            "null",
            r#"{"local_capacity_bytes":-1}"#,
            r#"{"host_capacity_bytes":0}"#,
            r#"{"provider_grant":true}"#,
            r#"{"postgres":{"port":1234}}"#,
            r#"{"reader_attempts":1,"reader_attempts":2}"#,
            r#"{"reader_attempts":0}"#,
            r#"{"reader_attempts":6}"#,
            r#"{"queue_poll_ms":0}"#,
            r#"{"error_backoff_ms":10001}"#,
            r#"{"postgres":{"lock_ms":0}}"#,
            r#"{"postgres":{"statement_ms":2000}}"#,
            r#"{"postgres":{"statement_ms":60001}}"#,
        ] {
            assert!(Settings::parse(raw).is_err(), "{raw}");
        }
    }
}
