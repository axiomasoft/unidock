use super::*;
use fasynthes_io::nonce;
use std::io::{Read, Write};
use std::os::unix::fs::OpenOptionsExt;

pub fn files() -> Files {
    Files {
        root: "/originals".into(),
        counter: Some("/journal/opens".into()),
        reads: Default::default(),
    }
}
pub fn worker() -> Result<Worker> {
    Ok(Worker {
        path: "/reader-worker".into(),
        binary: fs::read_to_string("/reader.sha")?.trim().to_owned(),
        work: "/scratch".into(),
    })
}
fn config() -> Result<Value> {
    let bindings = peer::peers()?.map(|p| json!([p.uid, p.gid, p.source]));
    Ok(
        json!({"policy":"keep","minimum_recovery":"recheck_layer","bindings":bindings,
        "authority":fs::read_to_string("/authority/identity")?}),
    )
}
fn journal() -> Policy {
    Policy::local("/journal".into())
}
fn barrier() -> Result<(i64, String)> {
    let epoch = Policy::local("/authority".into()).barrier()?;
    for p in peer::peers()? {
        let gate = Policy::remote(&p.source);
        gate.probe("ready", None)?;
        ensure!(gate.barrier()? == epoch, Error::Denied);
    }
    Ok(epoch)
}
pub async fn init(settings: Settings, register: bool) -> Result<Value> {
    for (dir, mode) in [("/journal", 0o700), ("/originals", 0o700), ("/ipc", 0o750)] {
        fs::set_permissions(dir, fs::Permissions::from_mode(mode))?;
    }
    let lock = File::open("/journal")?;
    // Separate from the writer lock so a no-op init can run on a live installation.
    let setup = File::open("/originals")?;
    setup.try_lock()?;
    let mut db = settings.connection("coordinator").await?;
    install::migrations(&mut db).await?;
    let manifest = fasynthes_cli::reader_spec(&worker()?).context(Error::Worker)?;
    let current = barrier().context(Error::Policy)?;
    let fresh: bool = query_scalar("SELECT NOT EXISTS(SELECT FROM gate)")
        .fetch_one(&mut db)
        .await?;
    if fresh {
        ensure!(current.0 == 1, Error::Journal);
        for dir in ["/journal", "/originals"] {
            ensure!(fs::read_dir(dir)?.next().is_none(), Error::Journal);
        }
        let space = pg::initialize(&mut db, manifest, &config()?, &settings.pools()?).await?;
        for dir in ["/journal", "/originals"] {
            record(&Path::new(dir).join("space"), space.as_bytes())?;
        }
        record(Path::new("/journal/opens"), b"")?;
        record(Path::new("/journal/denials"), b"")?;
        lock.sync_all()?;
    } else if register {
        // Explicit offline activation. Do not waive a previous administrative ban
        // or silently attach unfinished work to a different binary.
        lock.try_lock().context(Error::Writer)?;
        ensure!(journal().barrier()? == current, Error::Journal);
        let mut tx = sqlx::Connection::begin(&mut db).await?;
        let space:String=query_scalar("SELECT space::text FROM gate WHERE policy_sha=$1 AND ready AND epoch=$2 AND watermark=$3 FOR UPDATE")
            .bind(digest(&config()?)).bind(current.0).bind(&current.1).fetch_one(&mut *tx).await?;
        ensure!(
            space == fs::read_to_string("/journal/space")?
                && space == fs::read_to_string("/originals/space")?,
            Error::Binding
        );
        verify_originals(&mut tx, true).await?;
        let spec = digest(&manifest);
        let free: bool = query_scalar(
            "SELECT NOT EXISTS(SELECT FROM snapshot WHERE state='building' AND reader<>$1)",
        )
        .bind(&spec)
        .fetch_one(&mut *tx)
        .await?;
        ensure!(free, Error::Incomplete);
        pg::storage::resize(&mut tx, &settings.pools()?).await?;
        sqlx::query("INSERT INTO handler VALUES($1,'office',$2,'reader',$3,'staged') ON CONFLICT(spec) DO NOTHING")
            .bind(&spec).bind(hex::encode(&spec)).bind(&manifest).execute(&mut *tx).await?;
        sqlx::query("UPDATE handler SET status='enabled' WHERE spec=$1 AND status='staged' AND manifest=$2 AND kind='reader'")
            .bind(&spec).bind(&manifest).execute(&mut *tx).await?;
        pg::ready(&mut tx, current, &manifest).await?;
        sqlx::query("UPDATE handler SET status='draining' WHERE kind='reader' AND spec<>$1 AND status='enabled'").bind(&spec).execute(&mut *tx).await?;
        tx.commit().await?;
    }
    pg::storage::verify(&mut db, &settings.pools()?).await?;
    let space = check(&mut db).await?;
    Ok(json!({"space":space,"fresh":fresh}))
}
pub async fn check(db: &mut PgConnection) -> Result<String> {
    install::migrations(db).await?;
    let remote = barrier().context(Error::Policy)?;
    ensure!(
        journal().barrier().context(Error::Journal)? == remote,
        Error::Journal
    );
    let space: String = query_scalar("SELECT space::text FROM gate WHERE policy_sha=$1")
        .bind(digest(&config()?))
        .fetch_optional(&mut *db)
        .await?
        .context(Error::Binding)?;
    for (dir, reason) in [
        ("/journal", Error::Journal),
        ("/originals", Error::Originals),
    ] {
        ensure!(
            fs::read_to_string(Path::new(dir).join("space")).context(reason)? == space,
            reason
        );
        let probe = Path::new(dir).join(nonce()?);
        record(&probe, b"").context(reason)?;
        fs::remove_file(probe).context(reason)?;
    }
    verify_originals(db, false).await?;
    File::options()
        .append(true)
        .open("/journal/opens")
        .context(Error::Journal)?;
    let manifest = fasynthes_cli::reader_spec(&worker()?).context(Error::Worker)?;
    pg::ready(db, remote, &manifest).await?;
    Ok(space)
}

pub async fn verify_originals(db: &mut PgConnection, full: bool) -> Result<()> {
    // Replay checks run on explicit restore only; ordinary reads never reopen originals.
    let replicas:Vec<(String,i64,String)>=sqlx::query_as("SELECT object_id::text,bytes,encode(sha,'hex') FROM replica JOIN blob USING(sha) WHERE state='held'").fetch_all(&mut *db).await?;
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
            sqlx::query("UPDATE replica SET state='lost' WHERE state='held' AND object_id=$1")
                .bind(&name)
                .execute(&mut *db)
                .await?;
            anyhow::bail!(Error::Originals)
        }
    }
    if full {
        let intact: bool =
            query_scalar("SELECT NOT EXISTS(SELECT FROM replica WHERE state='lost')")
                .fetch_one(db)
                .await?;
        ensure!(intact, Error::Originals);
    }
    Ok(())
}

pub async fn reconcile(settings: Settings) -> Result<Value> {
    let mut db = settings.connection("coordinator").await?;
    install::migrations(&mut db).await?;
    let current = barrier()?;
    let entries = Policy::local("/authority".into()).entries()?;
    ensure!(checkpoint(&entries) == current, Error::Policy);
    let space: String = query_scalar("SELECT space::text FROM gate WHERE policy_sha=$1")
        .bind(digest(&config()?))
        .fetch_one(&mut db)
        .await?;
    ensure!(
        space == fs::read_to_string("/journal/space")?,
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
    let mut out = pg::queue::metrics(db).await?;
    out["space"] = json!(space);
    out["opens"] = json!(fs::metadata("/journal/opens")?.len());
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
            FROM part p WHERE p.snap=s.snap AND p.state='gap')) FROM snapshot s WHERE rev=$1 ORDER BY EXISTS(SELECT FROM head h WHERE h.snap=s.snap) DESC,snap DESC LIMIT 1")
            .bind(rev).fetch_optional(&mut *db).await?.unwrap_or_else(||json!({"state":"queued"}));
        state["rev"] = json!(rev);
        state["doc"] = json!(r.doc);
        if state["state"] == "sealed" {
            ensure!(permit.denied_anchors.is_empty(), Error::Denied);
            state["parts"]=query_scalar("SELECT jsonb_agg(jsonb_build_object('id',part,'state',state,'reason',reason,'blocks',blocks,'locator',locator-'package'-'style_xml') ORDER BY ordinal) FROM part WHERE snap=$1 AND readable(snap)")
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
