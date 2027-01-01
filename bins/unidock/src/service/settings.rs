//! Operator tuning only. Permissions, provider grants and reader safety ceilings
//! cannot be overridden by a job or by this configuration.
use super::*;
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub(super) enum CascadeSchemeSetting {
    #[default]
    CpuOnly,
    CpuHybridAgent,
    GpuHybrid,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct SynthesisSettings {
    pub cascade_scheme: CascadeSchemeSetting,
    pub pdf_ocr_enabled: bool,
    pub deepseek_ocr_enabled: bool,
    pub vlm_gpu_enabled: bool,
    pub paddleocr_vl_enabled: bool,
    pub agent_escalation_enabled: bool,
    pub physical_deletion_enabled: bool,
    pub ocr_dpi: u16,
    pub ocr_max_pages: u16,
    pub max_input_bytes: u64,
    pub disabled_engines: Vec<String>,
}

impl Default for SynthesisSettings {
    fn default() -> Self {
        Self {
            cascade_scheme: CascadeSchemeSetting::CpuOnly,
            pdf_ocr_enabled: false,
            deepseek_ocr_enabled: false,
            vlm_gpu_enabled: false,
            paddleocr_vl_enabled: false,
            agent_escalation_enabled: false,
            physical_deletion_enabled: false,
            ocr_dpi: 300,
            ocr_max_pages: 300,
            max_input_bytes: MAX,
            disabled_engines: vec!["deepseek_ocr_2".to_owned()],
        }
    }
}

impl SynthesisSettings {
    pub fn validate(&self) -> Result<()> {
        ensure!(
            (150..=600).contains(&self.ocr_dpi)
                && self.ocr_max_pages <= 2000
                && (1024..=MAX).contains(&self.max_input_bytes)
                && self.disabled_engines.iter().all(|name| id(name)),
            Error::Configuration
        );
        let ds_disabled = self
            .disabled_engines
            .iter()
            .any(|name| name == "deepseek_ocr_2");
        ensure!(
            !(self.deepseek_ocr_enabled && ds_disabled),
            Error::Configuration
        );
        let any_gpu =
            self.deepseek_ocr_enabled || self.vlm_gpu_enabled || self.paddleocr_vl_enabled;
        match self.cascade_scheme {
            CascadeSchemeSetting::CpuOnly => {
                ensure!(
                    !any_gpu && !self.agent_escalation_enabled,
                    Error::Configuration
                );
            }
            CascadeSchemeSetting::CpuHybridAgent => {
                ensure!(!any_gpu, Error::Configuration);
            }
            CascadeSchemeSetting::GpuHybrid => {}
        }
        Ok(())
    }
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Settings {
    pub postgres: pg::Timeouts,
    pub local_capacity_bytes: Option<i64>,
    pub host_capacity_bytes: Option<i64>,
    pub reader_attempts: u8,
    pub originals_scan_on_request: bool,
    pub queue_poll_ms: u64,
    pub error_backoff_ms: u64,
    pub block_codec: pg::blocks::BlockCodec,
    pub synthesis: SynthesisSettings,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            postgres: pg::Timeouts::default(),
            local_capacity_bytes: None,
            host_capacity_bytes: None,
            reader_attempts: 3,
            originals_scan_on_request: false,
            queue_poll_ms: 1000,
            error_backoff_ms: 250,
            block_codec: pg::blocks::BlockCodec::Zstd1,
            synthesis: SynthesisSettings::default(),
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
        config.synthesis.validate()?;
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

    pub fn ocr_policy(&self) -> unidock_cli::OcrBuildPolicy {
        unidock_cli::OcrBuildPolicy {
            enabled: Some(self.synthesis.pdf_ocr_enabled),
            max_pages: Some(usize::from(self.synthesis.ocr_max_pages)),
            max_input_bytes: Some(self.synthesis.max_input_bytes),
        }
    }

    pub fn pools(&self) -> Result<[pg::storage::Pool; 2]> {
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
        self.connection_at(&peer::ServicePaths::default().pg_socket_dir, user)
            .await
    }

    pub async fn connection_at(&self, pg_dir: &Path, user: &str) -> Result<PgConnection> {
        self.postgres
            .connect(pg_dir, "fs", user)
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
        assert_eq!(s.synthesis.cascade_scheme, CascadeSchemeSetting::CpuOnly);
        assert!(!s.synthesis.deepseek_ocr_enabled);
        assert_eq!(
            s.synthesis.disabled_engines,
            vec!["deepseek_ocr_2".to_owned()]
        );
        assert_eq!(
            json!(Settings::parse("{}").unwrap()),
            json!(Settings::default())
        );
    }

    #[test]
    fn accepts_valid_gpu_hybrid_synthesis_settings() {
        let raw = r#"{
            "synthesis": {
                "cascade_scheme": "gpu-hybrid",
                "pdf_ocr_enabled": true,
                "vlm_gpu_enabled": true,
                "paddleocr_vl_enabled": true,
                "agent_escalation_enabled": true,
                "ocr_dpi": 400,
                "ocr_max_pages": 500,
                "max_input_bytes": 1048576,
                "disabled_engines": ["deepseek_ocr_2"]
            }
        }"#;
        let s = Settings::parse(raw).unwrap();
        assert_eq!(s.synthesis.cascade_scheme, CascadeSchemeSetting::GpuHybrid);
        assert!(s.synthesis.vlm_gpu_enabled);
        assert!(!s.synthesis.deepseek_ocr_enabled);
        assert_eq!(s.synthesis.ocr_dpi, 400);
        assert_eq!(s.synthesis.max_input_bytes, 1_048_576);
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
            r#"{"synthesis":{"unknown":true}}"#,
            r#"{"synthesis":{"ocr_dpi":100}}"#,
            r#"{"synthesis":{"ocr_dpi":601}}"#,
            r#"{"synthesis":{"ocr_max_pages":2001}}"#,
            r#"{"synthesis":{"max_input_bytes":512}}"#,
            r#"{"synthesis":{"disabled_engines":["bad engine!"]}}"#,
            r#"{"synthesis":{"cascade_scheme":"cpu-only","vlm_gpu_enabled":true}}"#,
            r#"{"synthesis":{"cascade_scheme":"cpu-only","agent_escalation_enabled":true}}"#,
            r#"{"synthesis":{"cascade_scheme":"cpu-hybrid-agent","paddleocr_vl_enabled":true}}"#,
            r#"{"synthesis":{"cascade_scheme":"gpu-hybrid","deepseek_ocr_enabled":true}}"#,
        ] {
            assert!(Settings::parse(raw).is_err(), "{raw}");
        }
    }
}
