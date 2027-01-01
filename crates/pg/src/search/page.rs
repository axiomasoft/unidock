//! Candidate-first pagination for complete, unranked publications. Scans
//! and incomplete inventories retain the full revision-by-revision path.
use super::*;
use std::collections::BTreeSet;

type Anchor = (String, String, i32);

#[derive(Debug, PartialEq, Eq, Serialize)]
struct Stamp {
    space: String,
    incarnation: String,
    acl: i64,
    catalog: i64,
    generation: i64,
}

impl Stamp {
    async fn read(db: &mut PgConnection, p: &Permit) -> Result<Option<Self>> {
        p.check()?;
        query("SELECT guard($1)")
            .bind(p.epoch)
            .execute(&mut *db)
            .await?;
        let row = query(
            "SELECT space::text,incarnation_id::text,acl_epoch,catalog_epoch,active_index
           FROM lib_gate WHERE ready AND epoch=$1 AND watermark=$2",
        )
        .bind(p.epoch)
        .bind(&p.watermark)
        .fetch_optional(db)
        .await?
        .context(Error::Stale)?;
        Ok(if let Some(generation) = row.try_get("active_index")? {
            Some(Self {
                space: row.try_get("space")?,
                incarnation: row.try_get("incarnation_id")?,
                acl: row.try_get("acl_epoch")?,
                catalog: row.try_get("catalog_epoch")?,
                generation,
            })
        } else {
            None
        })
    }

    fn fingerprint(&self, p: &Permit) -> Vec<u8> {
        digest(&json!([
            "lookup-page/1",
            self,
            p.source,
            p.epoch,
            p.watermark,
            p.denied_anchors
        ]))
    }

    async fn missing(&self, db: &mut PgConnection, limit: i32) -> Result<Option<Vec<String>>> {
        // EXCEPT visits each membership once even before ANALYZE. An empty
        // string marks a revision with no head. Its latest-version fallback
        // needs the full inventory path.
        let missing: Option<Vec<String>> = query_scalar(
            "SELECT ARRAY(
                SELECT coalesce(h.snap::text,'') FROM lib_revision r LEFT JOIN lib_head h USING(rev)
                WHERE NOT r.revoked AND r.acl='acl'
                EXCEPT SELECT m.snap::text FROM srch_index_member m WHERE m.gen=$1 AND NOT m.incomplete
                LIMIT $2)
             WHERE NOT EXISTS (SELECT FROM invalid_output)")
             .bind(self.generation).bind(i64::from(limit)+1).fetch_optional(&mut *db).await?;
        let Some(missing) = missing else {
            return Ok(None);
        };
        if missing.len() > limit as usize || missing.iter().any(String::is_empty) {
            return Ok(None);
        }
        if !missing.is_empty() {
            let simple:bool=query_scalar(
                "SELECT NOT EXISTS(SELECT FROM lib_snapshot s JOIN lib_revision r USING(rev)
                  WHERE s.snap=ANY($1::text[]) AND (
                    EXISTS(SELECT FROM lib_revision sibling WHERE sibling.doc=r.doc AND sibling.rev<>r.rev)
                    OR EXISTS(SELECT FROM srch_index_member m WHERE m.snap=s.snap AND m.gen=$2)))")
                .bind(&missing).bind(self.generation).fetch_one(db).await?;
            if !simple {
                return Ok(None);
            }
        }
        Ok(Some(missing))
    }
}

pub(super) async fn after(
    db: &mut PgConnection,
    token: Option<&str>,
    fingerprint: &[u8],
    fp: &[u8],
) -> Result<Anchor> {
    let Some(token) = token else {
        return Ok((String::new(), String::new(), -1));
    };
    sqlx::query_as("SELECT snap::text,ref::text,fragment FROM srch_cursor
                WHERE token=$1::text::uuid AND scope_sha=$2 AND query_sha=$3 AND expires>clock_timestamp()")
                .bind(token).bind(fingerprint).bind(fp).fetch_optional(db).await?.context(Error::Stale)
}

pub(super) fn predicate(mode: Mode) -> &'static str {
    match mode {
        Mode::Literal => {
            "position(convert_to($2,'UTF8') in substring(convert_to(body,'UTF8') FROM greatest(1,(mapping->>'prefix')::int-octet_length($2::text)+2)))>0"
        }
        Mode::FullText => {
            "to_tsvector('simple',mapping->>'normalized') @@ phraseto_tsquery('simple',$2) AND
                 (NOT (to_tsvector('simple',mapping->>'before') @@ phraseto_tsquery('simple',$2))
                 OR to_tsvector('simple',mapping->>'after') @@ phraseto_tsquery('simple',$2))"
        }
        _ => unreachable!(),
    }
}

async fn commands(
    db: &mut PgConnection,
    p: &Permit,
    snaps: &[&String],
) -> Result<BTreeMap<String, (String, HostCommand)>> {
    let mut commands = BTreeMap::new();
    if !snaps.is_empty() {
        for row in query(include_str!("../../sql/page_commands.sql"))
            .bind(&p.source)
            .bind(snaps)
            .fetch_all(db)
            .await?
        {
            let c: HostCommand = serde_json::from_value(row.try_get("command")?)?;
            c.validate_bounded(MAX_ORIGINAL)?;
            commands.insert(row.try_get("snap")?, (row.try_get("rev")?, c));
        }
    }
    Ok(commands)
}

pub(super) struct Page {
    stamp: Stamp,
    grants: BTreeMap<String, (String, Vec<u8>)>,
    missing: Vec<String>,
}

impl Page {
    pub(super) async fn recheck(self, db: &mut PgConnection, p: &Permit) -> Result<Scope> {
        ensure!(
            Stamp::read(db, p).await?.as_ref() == Some(&self.stamp),
            Error::Stale
        );
        let snaps: Vec<_> = self.grants.keys().collect();
        let checked = commands(db, p, &snaps).await?;
        ensure!(checked.len() == snaps.len(), Error::Stale);
        let mut current = BTreeMap::new();
        for (snap, (rev, c)) in checked {
            let (expected, fp) = self.grants.get(&snap).context(Error::Stale)?;
            ensure!(
                *expected == rev && *fp == c.fingerprint_for(&p.source),
                Error::Stale
            );
            if self.missing.contains(&snap) {
                continue;
            }
            current.insert(
                snap,
                json!({"rev":rev,"title":c.external.object_key,"unindexed_latest":false}),
            );
        }
        p.check()?;
        Ok(Scope {
            generation: Some(self.stamp.generation),
            fingerprint: self.stamp.fingerprint(p),
            space: self.stamp.space,
            current,
            unknown: false,
            unindexed: self.missing,
            revisions: Vec::new(),
        })
    }
}

impl Library<'_> {
    pub(super) async fn page(
        &self,
        db: &mut PgConnection,
        q: &Lookup,
        cursor: Option<&str>,
        fp: &[u8],
    ) -> Result<Option<Page>> {
        let p = self.permit;
        if !matches!(q.mode, Mode::Literal | Mode::FullText)
            || q.ranked
            || q.include_chunks
            || q.tag.is_some()
            || !p.denied_anchors.is_empty()
            || !self.policy.uniform_search(p)?
        {
            return Ok(None);
        }
        let mut tx = db.begin().await?;
        let Some(stamp) = Stamp::read(&mut tx, p).await? else {
            tx.commit().await?;
            return Ok(None);
        };
        let Some(lag) = stamp.missing(&mut tx, q.limit).await? else {
            tx.commit().await?;
            return Ok(None);
        };
        let mut last = after(&mut tx, cursor, &stamp.fingerprint(p), fp).await?;
        let statement = include_str!("../../sql/page_anchors.sql")
            .replace("/*match*/ FALSE", predicate(q.mode));
        let term = if q.mode == Mode::FullText {
            q.term.to_lowercase()
        } else {
            q.term.clone()
        };
        let mut selected = commands(&mut tx, p, &lag.iter().collect::<Vec<_>>()).await?;
        let missing = selected.keys().cloned().collect();
        let mut found = 0;
        // A cursor is issued only after authorizing a real lookahead hit.
        let batch = q.limit + 1;
        loop {
            p.check()?;
            let anchors: Vec<Anchor> = sqlx::query_as(&statement)
                .bind(stamp.generation)
                .bind(&term)
                .bind(&last.0)
                .bind(&last.1)
                .bind(last.2)
                .bind(i64::from(batch))
                .bind(&p.source)
                .fetch_all(&mut *tx)
                .await?;
            let snaps = anchors
                .iter()
                .map(|a| &a.0)
                .collect::<BTreeSet<_>>()
                .into_iter()
                .collect::<Vec<_>>();
            let permitted = commands(&mut tx, p, &snaps).await?;
            for (snap, _, _) in &anchors {
                if let Some(command) = permitted.get(snap) {
                    selected
                        .entry(snap.clone())
                        .or_insert_with(|| command.clone());
                    found += 1;
                    if found > q.limit {
                        break;
                    }
                }
            }
            if found > q.limit || anchors.len() < batch as usize {
                break;
            }
            last = anchors.last().context(Error::Stale)?.clone();
        }
        tx.commit().await?;
        // Never contact the authority with a database lock held.
        let mut grants = BTreeMap::new();
        for (snap, (rev, c)) in selected {
            grants.insert(snap, (rev, self.authorize_command(&c)?));
        }
        Ok(Some(Page {
            stamp,
            grants,
            missing,
        }))
    }
}
