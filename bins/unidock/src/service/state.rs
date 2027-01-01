use super::*;
use std::io::{Read, Write};
use std::os::unix::fs::OpenOptionsExt;
use unidock_io::nonce;

pub fn files() -> Files {
    files_at(&ServicePaths::default())
}

pub fn files_at(paths: &ServicePaths) -> Files {
    Files {
        root: paths.originals_dir.clone(),
        counter: Some(paths.journal_opens()),
        reads: Default::default(),
    }
}

pub fn worker() -> Result<Worker> {
    worker_at(&ServicePaths::default())
}

pub fn worker_at(paths: &ServicePaths) -> Result<Worker> {
    Ok(Worker {
        path: paths.reader_worker.clone(),
        binary: fs::read_to_string(&paths.reader_sha)?.trim().to_owned(),
        work: paths.scratch_dir.clone(),
    })
}

pub(super) fn config() -> Result<Value> {
    let paths = ServicePaths::default();
    let bindings = peer::peers()?.map(|p| json!([p.uid, p.gid, p.source]));
    Ok(
        json!({"policy":"keep","minimum_recovery":"recheck_layer","bindings":bindings,
        "authority":fs::read_to_string(paths.authority_identity())?}),
    )
}

fn journal() -> Policy {
    ServicePaths::default().journal_policy()
}

fn barrier() -> Result<(i64, String)> {
    let epoch = ServicePaths::default().authority_policy().barrier()?;
    for p in peer::peers()? {
        let gate = Policy::remote(&p.source);
        gate.probe("ready", None)?;
        ensure!(gate.barrier()? == epoch, Error::Denied);
    }
    Ok(epoch)
}

pub async fn init(settings: Settings, register: bool) -> Result<Value> {
    let paths = ServicePaths::default();
    for (dir, mode) in [
        (&paths.journal_dir, 0o700),
        (&paths.originals_dir, 0o700),
        (&paths.ipc_dir, 0o750),
    ] {
        fs::set_permissions(dir, fs::Permissions::from_mode(mode))?;
    }
    let lock = File::open(&paths.journal_dir)?;
    // Separate from the writer lock so a no-op init can run on a live installation.
    let setup = File::open(&paths.originals_dir)?;
    setup.try_lock()?;
    let mut db = settings.connection("coordinator").await?;
    install::migrations(&mut db).await?;
    let manifest = unidock_cli::reader_spec(&worker_at(&paths)?).context(Error::Worker)?;
    let current = barrier().context(Error::Policy)?;
    let fresh: bool = query_scalar("SELECT NOT EXISTS(SELECT FROM lib_gate)")
        .fetch_one(&mut db)
        .await?;
    if fresh {
        ensure!(current.0 == 1, Error::Journal);
        for dir in [&paths.journal_dir, &paths.originals_dir] {
            ensure!(fs::read_dir(dir)?.next().is_none(), Error::Journal);
        }
        let space = pg::initialize(&mut db, manifest, &config()?, &settings.pools()?).await?;
        for dir in [&paths.journal_dir, &paths.originals_dir] {
            record(&dir.join("space"), space.as_bytes())?;
        }
        record(&paths.journal_opens(), b"")?;
        record(&paths.journal_denials(), b"")?;
        let state = pg::gate::read_gate_pitr_state(&mut db).await?;
        let tl = pg::gate::query_timeline_id(&mut db).await?;
        pg::gate::record_timeline_id(&mut db, tl).await?;
        let anchor = unidock_io::anchor::PitrAnchor::new(
            state.space,
            state.incarnation_id,
            tl,
            state.acl_epoch,
        );
        unidock_io::anchor::write_anchor(&paths.journal_anchor(), &anchor)?;
        lock.sync_all()?;
    } else if register {
        // Explicit offline activation. Do not waive a previous administrative ban
        // or silently attach unfinished work to a different binary.
        lock.try_lock().context(Error::Writer)?;
        ensure!(journal().barrier()? == current, Error::Journal);
        let mut tx = sqlx::Connection::begin(&mut db).await?;
        pg::gate::lock_global_exclusive(&mut tx).await?;
        let space:String=query_scalar("SELECT space::text FROM lib_gate WHERE policy_sha=$1 AND ready AND epoch=$2 AND watermark=$3")
            .bind(digest(&config()?)).bind(current.0).bind(&current.1).fetch_one(&mut *tx).await?;
        ensure!(
            space == fs::read_to_string(paths.journal_space())?
                && space == fs::read_to_string(paths.originals_space())?,
            Error::Binding
        );
        verify_originals(&mut tx, true).await?;
        let spec = digest(&manifest);
        let free: bool = query_scalar(
            "SELECT NOT EXISTS(SELECT FROM lib_snapshot WHERE state='building' AND reader<>$1)",
        )
        .bind(&spec)
        .fetch_one(&mut *tx)
        .await?;
        ensure!(free, Error::Incomplete);
        pg::storage::resize(&mut tx, &settings.pools()?).await?;
        sqlx::query("INSERT INTO lib_handler VALUES($1,'office',$2,'reader',$3,'staged') ON CONFLICT(spec) DO NOTHING")
            .bind(&spec).bind(hex::encode(&spec)).bind(&manifest).execute(&mut *tx).await?;
        sqlx::query("UPDATE lib_handler SET status='enabled' WHERE spec=$1 AND status='staged' AND manifest=$2 AND kind='reader'")
            .bind(&spec).bind(&manifest).execute(&mut *tx).await?;
        pg::ready(&mut tx, current, &manifest).await?;
        sqlx::query("UPDATE lib_handler SET status='draining' WHERE kind='reader' AND spec<>$1 AND status='enabled'").bind(&spec).execute(&mut *tx).await?;
        tx.commit().await?;
    }
    pg::storage::verify(&mut db, &settings.pools()?).await?;
    let space = check(&mut db).await?;
    Ok(json!({"space":space,"fresh":fresh}))
}

// Keep the journal barrier through the caller's check or terminal transition.
// An operator may have already installed the next reader, whose registration
// is blocked by the very snapshot being aborted.
pub(super) struct CheckedGate {
    space: String,
    pub barrier: (i64, String),
    _denials_lock: File,
}

pub(super) async fn check_gate(db: &mut PgConnection) -> Result<CheckedGate> {
    let paths = ServicePaths::default();
    install::migrations(db).await?;
    let denials_lock = File::open(paths.journal_denials()).context(Error::Journal)?;
    denials_lock.lock_shared().context(Error::Journal)?;
    let remote = barrier().context(Error::Policy)?;
    ensure!(
        journal().barrier().context(Error::Journal)? == remote,
        Error::Journal
    );
    let space: String = query_scalar("SELECT space::text FROM lib_gate WHERE policy_sha=$1")
        .bind(digest(&config()?))
        .fetch_optional(&mut *db)
        .await?
        .context(Error::Binding)?;
    for (dir, reason) in [
        (&paths.journal_dir, Error::Journal),
        (&paths.originals_dir, Error::Originals),
    ] {
        ensure!(
            fs::read_to_string(dir.join("space")).context(reason)? == space,
            reason
        );
        let probe = dir.join(nonce()?);
        record(&probe, b"").context(reason)?;
        fs::remove_file(probe).context(reason)?;
    }
    verify_originals(db, false).await?;
    File::options()
        .append(true)
        .open(paths.journal_opens())
        .context(Error::Journal)?;
    let anchor_path = paths.journal_anchor();
    if !anchor_path.exists() {
        let _ = pg::gate::halt_gate_on_pitr(db, "anchor_missing").await;
        anyhow::bail!(Error::Journal);
    }
    let anchor = unidock_io::anchor::read_anchor(&anchor_path)?;
    let pitr = pg::gate::read_gate_pitr_state(db).await?;
    let tl = pg::gate::query_timeline_id(db).await?;
    match unidock_io::anchor::verify_against_live(
        &anchor,
        &pitr.space,
        &pitr.incarnation_id,
        tl,
        pitr.acl_epoch,
    ) {
        unidock_io::anchor::AnchorCheck::Ok => {}
        unidock_io::anchor::AnchorCheck::AdvanceNeeded {
            timeline_id,
            acl_epoch,
        } => {
            let updated = unidock_io::anchor::PitrAnchor::new(
                pitr.space,
                pitr.incarnation_id,
                timeline_id,
                acl_epoch,
            );
            unidock_io::anchor::write_anchor(&anchor_path, &updated)?;
        }
        unidock_io::anchor::AnchorCheck::ForkDetected { reason } => {
            let _ = pg::gate::halt_gate_on_pitr(db, reason).await;
            anyhow::bail!(Error::Journal);
        }
    }
    ensure!(
        pitr.ready && (pitr.epoch, pitr.watermark) == remote,
        Error::Denied
    );
    Ok(CheckedGate {
        space,
        barrier: remote,
        _denials_lock: denials_lock,
    })
}

pub async fn check(db: &mut PgConnection) -> Result<String> {
    let gate = check_gate(db).await?;
    let manifest = unidock_cli::reader_spec(&worker()?).context(Error::Worker)?;
    pg::ready(db, gate.barrier, &manifest).await?;
    Ok(gate.space)
}

pub async fn verify_originals(db: &mut PgConnection, full: bool) -> Result<()> {
    // Replay checks run on explicit restore only; ordinary reads never reopen originals.
    let replicas:Vec<(String,i64,String)>=sqlx::query_as("SELECT object_id::text,bytes,encode(sha,'hex') FROM lib_replica JOIN lib_blob USING(sha) WHERE state='held'").fetch_all(&mut *db).await?;
    for (name, size, expected) in replicas {
        ensure!(id(&name), Error::Originals);
        let path = files().root.join(&name);
        let valid = match fs::symlink_metadata(&path) {
            Ok(m) if m.is_file() && m.len() == size as u64 => {
                if full {
                    let mut data = Vec::new();
                    File::options()
                        .read(true)
                        .custom_flags(libc::O_NOFOLLOW)
                        .open(path)?
                        .take(MAX + 1)
                        .read_to_end(&mut data)?;
                    hash(data) == expected
                } else {
                    true
                }
            }
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => return Err(e.into()),
            _ => false,
        };
        if !valid {
            sqlx::query("UPDATE lib_replica SET state='lost' WHERE state='held' AND object_id=$1")
                .bind(&name)
                .execute(&mut *db)
                .await?;
            anyhow::bail!(Error::Originals)
        }
    }
    if full {
        let intact: bool =
            query_scalar("SELECT NOT EXISTS(SELECT FROM lib_replica WHERE state='lost')")
                .fetch_one(db)
                .await?;
        ensure!(intact, Error::Originals);
    }
    Ok(())
}

pub async fn reconcile(settings: Settings) -> Result<Value> {
    let paths = ServicePaths::default();
    let mut db = settings.connection("coordinator").await?;
    install::migrations(&mut db).await?;
    let current = barrier()?;
    let entries = paths.authority_policy().entries()?;
    ensure!(checkpoint(&entries) == current, Error::Policy);
    let space: String = query_scalar("SELECT space::text FROM lib_gate WHERE policy_sha=$1")
        .bind(digest(&config()?))
        .fetch_one(&mut db)
        .await?;
    ensure!(
        space == fs::read_to_string(paths.journal_space())?,
        Error::Journal
    );
    let saved = journal().entries()?;
    ensure!(entries.starts_with(&saved), Error::Journal);
    for entry in &entries[saved.len()..] {
        journal().revoke(entry)?;
    }
    pg::revocation::reconcile(&mut db, &entries).await?;
    check(&mut db).await?;
    Ok(json!({"epoch":current.0}))
}

pub async fn metrics(db: &mut PgConnection, space: &str) -> Result<Value> {
    let paths = ServicePaths::default();
    let mut out = pg::queue::metrics(db).await?;
    out["space"] = json!(space);
    out["opens"] = json!(fs::metadata(paths.journal_opens())?.len());
    Ok(out)
}

pub fn count_unlinked_open_fds() -> u64 {
    let Ok(entries) = fs::read_dir("/proc/self/fd") else {
        return 0;
    };
    let mut count = 0u64;
    for entry in entries.flatten() {
        if let Ok(target) = fs::read_link(entry.path())
            && target.to_string_lossy().ends_with(" (deleted)")
        {
            count += 1;
        }
    }
    count
}

fn dir_size_bytes(path: &Path) -> u64 {
    let Ok(entries) = fs::read_dir(path) else {
        return 0;
    };
    let mut total = 0u64;
    for entry in entries.flatten() {
        if let Ok(meta) = fs::symlink_metadata(entry.path()) {
            if meta.is_file() {
                total = total.saturating_add(meta.len());
            } else if meta.is_dir() {
                total = total.saturating_add(dir_size_bytes(&entry.path()));
            }
        }
    }
    total
}

fn fs_used_bytes(path: &Path) -> Option<u64> {
    pressure::fs_usage_pair(path).map(|(used, _)| used)
}

pub async fn observability_report(db: &mut PgConnection, space: &str) -> Result<Value> {
    let paths = ServicePaths::default();
    let mut out = pg::queue::observability(db).await?;
    out["space"] = json!(space);
    out["unlinked_open_fds"] = json!(count_unlinked_open_fds());
    let du = dir_size_bytes(&paths.originals_dir);
    out["originals_du_bytes"] = json!(du);
    if let Some(df_used) = fs_used_bytes(&paths.originals_dir) {
        out["originals_df_used_bytes"] = json!(df_used);
        out["df_minus_du_bytes"] = json!(df_used as i128 - du as i128);
    } else {
        out["originals_df_used_bytes"] = Value::Null;
        out["df_minus_du_bytes"] = Value::Null;
    }
    let live_pressure =
        pressure::pressure_for_pending(out["pending_count"].as_u64().unwrap_or_default());
    let mut snap = pressure::load_shedder(Path::new(pressure::SHEDDER_STATE_PATH))
        .unwrap_or_else(|| unidock_core::hardening::LoadShedder::new().snapshot(live_pressure));
    snap.pressure = live_pressure;
    snap.max_pressure = live_pressure.max_ratio();
    pressure::attach_shedder_metrics(&mut out, &snap);
    let state =
        progress::load_progress(Path::new(progress::PROGRESS_STATE_PATH)).unwrap_or_default();
    out["consecutive_queue_failures"] = json!(state.consecutive_queue_failures);
    out["deferred_revisions"] = json!(state.deferred_revisions);
    Ok(out)
}

pub async fn inspect(
    db: &mut PgConnection,
    space: &str,
    op: &str,
    args: &[String],
) -> Result<Value> {
    ensure!(
        matches!(
            (op, args.len()),
            ("snapshot", 1 | 3) | ("read", 1) | ("record", 4) | ("search", 2)
        ),
        Error::BadSchema
    );
    let key = args.first().context(Error::BadSchema)?;
    let mut record_row = None;
    let address: Option<Address> = if matches!(op, "snapshot" | "record") {
        None
    } else {
        match serde_json::from_str(key) {
            Ok(cell) => Some(cell),
            Err(_) if op == "read" => {
                let a: Address<RecordSelector> = serde_json::from_str(key)?;
                let row = a.selector.path[0].parse::<u32>()?;
                ensure!(
                    a.selector.kind == "record"
                        && row > 0
                        && a.selector.path[0] == row.to_string()
                        && a.anchor == anchor(&a.part, row),
                    Error::BadSchema
                );
                record_row = Some(row);
                Some(Address {
                    v: a.v,
                    space: a.space,
                    rev: a.rev,
                    snap: a.snap,
                    part: a.part,
                    anchor: a.anchor,
                    selector: Selector {
                        cell: String::new(),
                    },
                })
            }
            Err(e) => return Err(e.into()),
        }
    };
    let rev = address.as_ref().map_or(key.as_str(), |a| &a.rev);
    let (source, c, r) = pg::binding(db, rev).await?;
    let policy = Policy::remote(&source);
    let permit = policy.require(&c, op)?;
    let result = if op == "record" {
        let snap = args.get(1).context("snap")?;
        let part = args.get(2).context("part")?;
        let row = args.get(3).context("row")?.parse::<u32>()?;
        ensure!(id(snap) && id(part) && row > 0, Error::BadSchema);
        let a = Address {
            v: 1,
            space: space.into(),
            rev: rev.into(),
            snap: snap.clone(),
            part: part.clone(),
            anchor: anchor(part, row),
            selector: Selector {
                cell: String::new(),
            },
        };
        let data = pg::blocks::row(db, &permit, &c, &a).await?;
        ensure!(data["row"] == row, Error::Corrupt);
        let mut address = json!(a);
        address["selector"] = json!({"kind":"record","path":[row.to_string()]});
        json!({"address":address,"record":data})
    } else if let Some(a) = &address {
        if let Some(row) = record_row {
            let data = pg::blocks::row(db, &permit, &c, a).await?;
            ensure!(data["row"] == row, Error::Corrupt);
            data
        } else if op == "read" {
            pg::blocks::read(db, &permit, &c, a).await?
        } else {
            pg::blocks::search(db, &permit, &c, a, args.get(1).context(Error::BadSchema)?).await?
        }
    } else {
        let mut state:Value=query_scalar("SELECT jsonb_build_object('state',state,'snap',snap,'reason',reason,
            'gaps',(SELECT coalesce(jsonb_agg(jsonb_build_object('part',part,'reason',reason) ORDER BY ordinal),'[]')
            FROM lib_part p WHERE p.snap=s.snap AND p.state='gap')) FROM lib_snapshot s WHERE rev=$1 ORDER BY EXISTS(SELECT FROM lib_head h WHERE h.snap=s.snap) DESC,snap DESC LIMIT 1")
            .bind(rev).fetch_optional(&mut *db).await?.unwrap_or_else(||json!({"state":"queued"}));
        state["rev"] = json!(rev);
        state["doc"] = json!(r.doc);
        if state["state"] == "sealed" {
            ensure!(permit.denied_anchors.is_empty(), Error::Denied);
            state["parts"]=query_scalar("SELECT jsonb_agg(jsonb_build_object('id',part,'state',state,'reason',reason,'blocks',blocks,'locator',locator-'package'-'style_xml') ORDER BY ordinal) FROM lib_part WHERE snap=$1 AND readable(snap)")
                .bind(state["snap"].as_str().context("snap")?).fetch_one(&mut *db).await?;
            if let [_, cell, part] = args {
                ensure!(id(part), Error::BadSchema);
                let (_, row) = coordinate(cell)?;
                let a = Address {
                    v: 1,
                    space: space.into(),
                    rev: rev.into(),
                    snap: state["snap"].as_str().context("snap")?.into(),
                    part: part.into(),
                    anchor: anchor(part, row),
                    selector: Selector { cell: cell.into() },
                };
                if pg::blocks::read(db, &permit, &c, &a).await.is_ok() {
                    state["address"] = json!(a)
                }
            }
        }
        state
    };
    pg::resolve(db, &c, rev, &permit).await?;
    ensure!(barrier()? == journal().barrier()?, Error::Journal);
    permit.check()?;
    serde_json::to_writer(std::io::stdout().lock(), &result)?;
    writeln!(std::io::stdout())?;
    Ok(Value::Null)
}
