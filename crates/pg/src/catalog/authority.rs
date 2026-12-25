//! Request policy decisions before acquiring database locks. Recheck the
//! binding, epoch, watermark and live permit inside the protected operation.
use crate::search::Library;
use crate::*;
use std::collections::BTreeMap;
use unidock_core::Permit;
use unidock_model::Error;

pub(crate) struct ReadSection(BTreeMap<Vec<u8>, Permit>);

impl Library<'_> {
    pub(crate) async fn authorize_reads(
        &self,
        db: &mut PgConnection,
        revisions: impl IntoIterator<Item = String>,
    ) -> Result<ReadSection> {
        let mut grants = BTreeMap::new();
        let p = self.permit;
        for rev in revisions {
            let (source, c, _) = binding(db, &rev).await?;
            ensure!(source == p.source, Error::Denied);
            let grant = self.policy.require(&c, "read")?;
            ensure!(
                grant.epoch == p.epoch
                    && grant.watermark == p.watermark
                    && grant.source == source
                    && grant.denied_anchors == p.denied_anchors,
                Error::Denied
            );
            grants.insert(c.fingerprint_for(&source), grant);
        }
        p.check()?;
        let section = ReadSection(grants);
        section.check()?;
        Ok(section)
    }
}
impl ReadSection {
    pub(crate) fn require(&self, source: &str, c: &HostCommand) -> Result<&Permit> {
        let p = self
            .0
            .get(&c.fingerprint_for(source))
            .ok_or_else(|| anyhow::anyhow!(Error::Denied))?;
        p.check()?;
        Ok(p)
    }
    pub(crate) fn check(&self) -> Result<()> {
        self.0.values().try_for_each(Permit::check)
    }
}
