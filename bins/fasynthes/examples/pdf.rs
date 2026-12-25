//! E05 private coordinator. Invoke only from tests/cluster.sh, never on a service DB.
use anyhow::{Context, Result, ensure};
use fasynthes_core::{Catalog, PolicyGate};
use fasynthes_io::{Files, policy_client::Policy};
use fasynthes_model::*;
use fasynthes_pg::{self as pg, blocks, connect, pages};
use serde_json::{Value, json};
use sqlx::{Connection, PgConnection, query, query_scalar};
use std::{
    fs,
    io::{BufRead, Write},
    path::PathBuf,
};

struct Trial {
    db: PgConnection,
    policy: Policy,
    space: String,
    snap: String,
    rev: String,
    command: HostCommand,
    inventory: Value,
}
fn field<'a>(v: &'a Value, k: &str) -> Result<&'a str> {
    v[k].as_str().context("missing string")
}
impl Trial {
    async fn start(v: Value) -> Result<Self> {
        let socket = PathBuf::from(std::env::var("FS_SOCKET")?);
        ensure!(
            socket.starts_with(std::env::current_dir()?.join("tmp"))
                && socket.canonicalize()? == socket
                && socket.parent().and_then(std::path::Path::parent)
                    == Some(std::env::temp_dir().as_path())
                && std::env::var_os("FS_FULL").is_some(),
            "private cluster only"
        );
        let dir = PathBuf::from(std::env::var("PDF_TRIAL")?);
        let policy = Policy::local(dir.clone());
        let files = Files {
            root: dir.join("originals"),
            counter: None,
            reads: Default::default(),
        };
        let mut db = connect(&socket, "fs", "coordinator").await?;
        let spec = &v["spec"];
        let inventory = v["inventory"].clone();
        let locs = inventory.as_array().context("inventory")?;
        ensure!(
            !locs.is_empty() && spec["trial"] == true && spec["production"] == false,
            "trial profile"
        );
        let space = match query_scalar("SELECT space::text FROM lib_gate")
            .fetch_optional(&mut db)
            .await?
        {
            None => pg::setup(&mut db, spec.clone(), policy.barrier()?).await?,
            Some(x) => x,
        };
        let version = hash(spec.to_string());
        query("INSERT INTO lib_handler VALUES($1,'pdf',$2,'reader',$3,'staged') ON CONFLICT(spec) DO NOTHING")
            .bind(digest(spec)).bind(&version).bind(spec).execute(&mut db).await?;
        query(
            "UPDATE lib_handler SET status='enabled' WHERE spec=$1 AND status='staged' AND manifest=$2",
        )
        .bind(digest(spec))
        .bind(spec)
        .execute(&mut db)
        .await?;
        pg::ready(&mut db, policy.barrier()?, spec).await?;
        let path = PathBuf::from(field(&v, "path")?);
        ensure!(path.metadata()?.len() <= EXPANDED, "Limit");
        let raw = fs::read(path)?;
        let h = hash(&raw);
        ensure!(
            v["sha"] == h
                && (raw.starts_with(b"%PDF-")
                    || raw.starts_with(b"\xff\xd8")
                    || raw.starts_with(b"\x89PNG")),
            "probe"
        );
        let c: HostCommand = serde_json::from_value(
            json!({"v":1,"delivery_key":h,"external":{"kind":"document","object_key":h,"version_key":"1","occurrence":"direct"},"version_no":1,"origin":[],"acl":"acl","sha":h,"bytes":raw.len()}),
        )?;
        c.validate_bounded(EXPANDED)?;
        let mut ingress = pg::Ingress {
            coordinator: connect(&socket, "fs", "coordinator").await?,
            ingress: connect(&socket, "fs", "ingress").await?,
            cut: pg::Cut::None,
            source: "lab".into(),
        };
        let receipt = match ingress.status(policy.require(&c, "status")?, &c).await? {
            Some(r) => r,
            None => {
                let token = ingress.allocate(&c).await?;
                files.stage_bounded(&token, &mut &raw[..], &c, EXPANDED)?;
                ingress
                    .receive_bound(policy.require(&c, "receive")?, &c, &token)
                    .await?
            }
        };
        let (snap, token) =
            blocks::start(&mut db, &c, &receipt, &policy.require(&c, "read")?, spec).await?;
        ensure!(files.open_bounded(&token, &c, EXPANDED)? == raw, "replica");
        blocks::plan(&mut db, &snap, locs, 1).await?;
        pages::add_ocr(&mut db, &snap, 1).await?;
        Ok(Self {
            db,
            policy,
            space,
            snap,
            rev: receipt.rev,
            command: c,
            inventory,
        })
    }
    async fn handle(&mut self, v: Value) -> Result<Value> {
        let p = self.policy.require(&self.command, "read")?;
        let s = &self.snap;
        let db = &mut self.db;
        pg::resolve(db, &self.command, &self.rev, &p).await?;
        match field(&v, "op")? {
            "interrupt_ocr" => {
                let t = pages::take(db, s, field(&v, "part")?, "ocr", p.epoch).await?;
                Ok(json!(t.fence))
            }
            "anchors" => {
                let rows: Vec<(String,String,Value,String)>=sqlx::query_as("SELECT a.part::text,a.ref::text,a.locator,encode(b.raw_sha,'hex') FROM lib_anchor a JOIN lib_block b USING(snap,part,n) WHERE a.snap=$1 AND readable(a.snap,a.ref) ORDER BY a.ref")
                    .bind(s).fetch_all(db).await?;
                ensure!(p.denied_anchors.is_empty(), "Denied");
                p.check()?;
                Ok(json!(rows))
            }
            "input" => {
                // Internal G2 only. Never expose a building snapshot to the address reader.
                let key = field(&v, "key")?;
                ensure!(!p.denied_anchors.iter().any(|a| a == key), "Denied");
                let bytes: Vec<u8>=query_scalar("SELECT b.body FROM lib_anchor a JOIN lib_block b USING(snap,part,n)
                    JOIN wrk_job j USING(snap,part) JOIN lib_snapshot t USING(snap)
                    WHERE t.state='building' AND j.stage='read' AND j.state='done' AND a.snap=$1 AND a.ref=$2
                    AND b.input_sha=j.work_sha AND b.raw_sha=b.packed_sha AND b.raw_sha=sha256(b.body) AND readable(a.snap,a.ref)")
                    .bind(s).bind(key).fetch_one(db).await?;
                p.check()?;
                Ok(json!(hex::encode(bytes)))
            }
            "reviews" => {
                let rows:Vec<String>=query_scalar("SELECT part::text FROM lib_part p WHERE p.snap=$1 AND p.state<>'pending'
                  AND locator->>'review'='true' AND NOT EXISTS(SELECT FROM lib_audit a WHERE a.object_id=p.snap||'-'||p.part AND a.action='visual') ORDER BY ordinal")
                  .bind(s).fetch_all(db).await?;
                Ok(json!(rows))
            }
            "review" => {
                let part = field(&v, "part")?;
                let mut tx = db.begin().await?;
                query("SELECT guard($1)")
                    .bind(p.epoch)
                    .execute(&mut *tx)
                    .await?;
                query("SELECT snap FROM lib_snapshot WHERE snap=$1 AND state='sealed' FOR UPDATE")
                    .bind(s)
                    .fetch_one(&mut *tx)
                    .await?;
                let result=query("INSERT INTO lib_audit(actor,action,object_id,decision,epoch,proof)
                  SELECT 'simulator','visual',snap||'-'||part,'checked',$3,$4 FROM lib_part p WHERE p.snap=$1 AND p.part=$2
                  AND locator->>'review'='true' AND NOT EXISTS(SELECT FROM lib_audit a WHERE a.object_id=p.snap||'-'||p.part AND a.action='visual')")
                  .bind(s).bind(part).bind(p.epoch).bind(hex::decode(field(&v,"proof")?)?).execute(&mut *tx).await?;
                tx.commit().await?;
                Ok(json!(result.rows_affected()))
            }
            "link" => {
                let a = field(&v, "target")?;
                let b = field(&v, "context")?;
                query(
                    "INSERT INTO lib_link VALUES($1,$2,$1,$3,'context',$4,NULL) ON CONFLICT DO NOTHING",
                )
                .bind(s)
                .bind(a)
                .bind(b)
                .bind(digest(&json!(["context", a, b])))
                .execute(db)
                .await?;
                Ok(Value::Null)
            }
            "save" => {
                let part = field(&v, "part")?;
                let t = pages::take(db, s, part, field(&v, "stage")?, p.epoch).await?;
                let mut tx = db.begin().await?;
                pages::store(
                    &mut tx,
                    &t,
                    v["packets"].as_array().context("packets")?,
                    v["gap"].as_str(),
                )
                .await?;
                p.check()?;
                if v["cut"] == "before" {
                    std::process::exit(81)
                }
                tx.commit().await?;
                if v["cut"] == "after" {
                    std::process::exit(82)
                }
                Ok(json!(t.fence))
            }
            "expire" => {
                // Lab clock injection, then the ordinary primary reconciliation and reap.
                query("UPDATE wrk_job SET expires=clock_timestamp()-interval '1 second' WHERE snap=$1 AND state='leased'")
                    .bind(s).execute(db).await?;
                Ok(Value::Null)
            }
            "pending" => Ok(json!(pages::remaining(db, s, p.epoch).await?)),
            "seal" => {
                let end = json!({"count":self.inventory.as_array().unwrap().len(),"inventory":self.inventory});
                blocks::seal(db, s, &self.rev, p.epoch, &end, v["partial"] == true).await?;
                let stats:Value=query_scalar("SELECT jsonb_build_object('blocks',count(*),'bytes',sum(raw_size),'png',count(*) FILTER(WHERE codec='png1'),'max',max(raw_size)) FROM lib_block WHERE snap=$1").bind(s).fetch_one(db).await?;
                Ok(stats)
            }
            "read" => {
                let a: Address<Value> = serde_json::from_value(v["address"].clone())?;
                match pages::read(db, &p, &self.command, &a).await {
                    Ok(bytes) => Ok(json!(hex::encode(bytes))),
                    Err(_) => Ok(Value::Null),
                }
            }
            "promote" => {
                query("SELECT promote($1,$2,$3,$4)")
                    .bind(p.epoch)
                    .bind(&self.rev)
                    .bind(field(&v, "snap")?)
                    .bind(field(&v, "previous")?)
                    .execute(&mut *db)
                    .await?;
                let result:Value=query_scalar("SELECT jsonb_build_array(h.snap,encode(s.reader,'hex'),(SELECT max(head_generation) FROM wrk_event WHERE rev=h.rev)) FROM lib_head h JOIN lib_snapshot s USING(snap) WHERE h.rev=$1").bind(&self.rev).fetch_one(db).await?;
                Ok(result)
            }
            "proof" => {
                let rows:Vec<(String,String,String)>=sqlx::query_as("SELECT j.part::text,j.stage,encode(j.stage_proof,'hex') FROM wrk_job j WHERE j.snap=$1 AND state='done' ORDER BY part,stage").bind(s).fetch_all(db).await?;
                Ok(json!(rows))
            }
            _ => anyhow::bail!("operation"),
        }
    }
}
#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let mut lines = std::io::stdin().lock().lines();
    let mut trial = Trial::start(serde_json::from_str(&lines.next().context("start")??)?).await?;
    println!(
        "{}",
        json!({"v":1,"space":trial.space,"snap":trial.snap,"rev":trial.rev})
    );
    for line in lines {
        let reply = trial.handle(serde_json::from_str(&line?)?).await?;
        println!("{reply}");
        std::io::stdout().flush()?;
    }
    Ok(())
}
