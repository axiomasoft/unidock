//! Only a bound receipt can trigger a replica lookup. Reads of sealed blocks
//! remain independent of original availability.
use super::{mark_missing, valid, volume};
use anyhow::Result;
use serde_json::Value;
use std::path::Path;
use unidock_core::{Catalog, HostReader, Permit};
use unidock_model::{Accepted, HostCommand, HostRead, ReadReceipt};
use unidock_pg::Ingress;

pub struct CheckedIngress<'a> {
    pub inner: &'a mut Ingress,
    pub root: &'a Path,
}

impl CheckedIngress<'_> {
    async fn available(&mut self, command: &HostCommand) -> Result<bool> {
        let db = &mut self.inner.coordinator;
        volume(db, self.root).await?;
        let sha = hex::decode(&command.sha)?;
        // Use replica_source(sha,state). A missing or replaced file is checked
        // again under the row lock before recording the failure. A different
        // held copy of this same content may remain available.
        while let Some(name) = sqlx::query_scalar::<_, String>(
            "SELECT object_id::text FROM fs.lib_replica WHERE sha=$1 AND state='held' LIMIT 1",
        )
        .bind(&sha)
        .fetch_optional(&mut *db)
        .await?
        {
            if valid(self.root, &name, command.bytes as i64, &sha, false)? {
                return Ok(true);
            }
            if !mark_missing(db, self.root, &name, Some(&sha)).await? {
                return Ok(true);
            }
        }
        Ok(false)
    }
}

impl Catalog for CheckedIngress<'_> {
    async fn status(&mut self, p: Permit, c: &HostCommand) -> Result<Option<Accepted>> {
        let mut reply = self.inner.status(p, c).await?;
        if let Some(r) = &mut reply
            && r.replica_alive
        {
            r.replica_alive = self.available(c).await?;
        }
        Ok(reply)
    }

    async fn release_staged(&mut self, token: &str) -> Result<()> {
        self.inner.release_staged(token).await
    }

    async fn replay(&mut self, receipt: &Accepted) -> Result<()> {
        self.inner.replay(receipt).await
    }

    async fn allocate(&mut self, c: &HostCommand) -> Result<String> {
        self.inner.allocate(c).await
    }

    async fn receive_bound(&mut self, p: Permit, c: &HostCommand, token: &str) -> Result<Accepted> {
        self.inner.receive_bound(p, c, token).await
    }
}

impl HostReader for CheckedIngress<'_> {
    async fn read_binding(&mut self, r: &ReadReceipt) -> Result<HostCommand> {
        self.inner.read_binding(r).await
    }

    async fn host_read(
        &mut self,
        p: &Permit,
        c: &HostCommand,
        request: &HostRead,
    ) -> Result<Value> {
        self.inner.host_read(p, c, request).await
    }

    async fn host_read_with_summary(
        &mut self,
        p: &Permit,
        c: &HostCommand,
        request: &HostRead,
    ) -> Result<Value> {
        self.inner.host_read_with_summary(p, c, request).await
    }
}
