//! Synthetic single-row search records for measuring the database and
//! authorization path only. No original store or reader in this fixture.
use super::*;
use sqlx::{PgConnection, query, query_scalar};
use unidock_model::{hash, sha};
use unidock_pg::connect;

fn document(id: usize) -> Value {
    // All four classes contain the needle. Only one of each 100 is visible.
    let marker = if id % 100 < 4 { "needle" } else { "record" };
    let body = format!(
        "{marker} / Запись {id:06} / участок {} / обновление {} / объём {}.{} ед.",
        id % 59,
        id % 97,
        id % 251,
        id % 10
    );
    let source = if id % 10 == 0 { "foreign" } else { "lab" };
    let mut c = support::command(false);
    c.delivery_key = format!("archive-{id:06}");
    c.external.object_key = c.delivery_key.clone();
    c.bytes = body.len() as u64;
    c.sha = hash(&body);
    if id % 10 == 1 {
        c.acl = "restricted".into();
    }
    json!({"src":source,"k":c.delivery_key,"fp":hex::encode(c.fingerprint_for(source)),
           "body":body,"rule":c.acl,"revoked":id%10==2})
}

async fn receive(db: &mut PgConnection, batch: Vec<Value>) -> Result<Vec<(String, String, bool)>> {
    Ok(sqlx::query_as(
        "SELECT r.rev::text,x.body,x.revoked FROM jsonb_to_recordset($1)
           x(src text,k text,fp text,body text,rule text,revoked boolean)
         CROSS JOIN LATERAL receive_bound(1,x.src,x.k,decode(x.fp,'hex'),'document',x.k,
           'direct','99',1,'[]'::jsonb,x.rule,sha256(convert_to(x.body,'UTF8')),
           octet_length(x.body)::bigint,'disk',x.k,'1','infinity') r",
    )
    .bind(Value::Array(batch))
    .fetch_all(db)
    .await?)
}

async fn heads(db: &mut PgConnection, rows: &[(String, String, bool)]) -> Result<()> {
    let ids: Vec<_> = rows.iter().map(|(r, _, _)| r).collect();
    let bodies: Vec<_> = rows.iter().map(|(_, b, _)| b).collect();
    let restricted: Vec<_> = rows.iter().filter(|r| r.2).map(|r| &r.0).collect();
    for sql in [
        "INSERT INTO lib_snapshot(snap,rev,reader,build_key,state,inventory)
         SELECT 's-'||r,r,(SELECT spec FROM lib_handler WHERE kind='reader' LIMIT 1),
          sha256(convert_to(r,'UTF8')),'building','unknown' FROM unnest($1::text[]) u(r)",
        "INSERT INTO lib_part(snap,part,ordinal,locator,acl,state)
         SELECT 's-'||r,'p1',0,'{}','acl','pending' FROM unnest($1::text[]) u(r)",
    ] {
        query(sql).bind(&ids).execute(&mut *db).await?;
    }
    query("INSERT INTO lib_block(snap,part,n,codec,raw_size,raw_sha,packed_sha,body,bounds,input_sha)
        SELECT 's-'||r,'p1',0,'json1',octet_length(b),sha256(b),sha256(b),b,'{}',sha256(b)
        FROM (SELECT r,convert_to(jsonb_build_array(jsonb_build_object('text',body,'row',1))::text,'UTF8') b
          FROM unnest($1::text[],$2::text[]) u(r,body)) t")
        .bind(&ids).bind(bodies).execute(&mut *db).await?;
    for sql in [
        "INSERT INTO lib_anchor SELECT 's-'||r,'row1','p1',0,'{}' FROM unnest($1::text[]) u(r)",
        "UPDATE lib_part SET blocks=1,proof=sha256(convert_to(snap,'UTF8')),state='stored'
         WHERE snap=ANY(SELECT 's-'||r FROM unnest($1::text[]) u(r))",
        "UPDATE lib_snapshot SET state='sealed',inventory='complete',expected=1,manifest=build_key,
          inventory_proof=build_key WHERE rev=ANY($1::text[])",
        "SELECT promote(1,r,'s-'||r,NULL) FROM unnest($1::text[]) u(r)",
    ] {
        query(sql).bind(&ids).execute(&mut *db).await?;
    }
    query("UPDATE lib_revision SET revoked=true WHERE rev=ANY($1::text[])")
        .bind(restricted)
        .execute(db)
        .await?;
    Ok(())
}

pub(super) async fn populate(lab: &mut Lab, size: usize) -> Result<()> {
    let mut ingress = connect(&lab.socket, &lab.fs, "ingress").await?;
    let mut docs = Vec::new();
    for start in (0..size).step_by(500) {
        let batch = (start..(start + 500).min(size)).map(document).collect();
        let rows = receive(&mut ingress, batch).await?;
        heads(&mut lab.db, &rows).await?;
        docs.extend(rows);
        if docs.len().is_multiple_of(10_000) {
            println!("bound_heads={}", docs.len());
        }
    }
    let generation: i64 = query_scalar(
        "INSERT INTO srch_generation(recipe,cut,state)
         SELECT $1,catalog_epoch,'building' FROM lib_gate RETURNING gen",
    )
    .bind(sha("fixture/1"))
    .fetch_one(&mut lab.db)
    .await?;
    for chunk in docs.chunks(1000) {
        let ids: Vec<_> = chunk.iter().map(|r| &r.0).collect();
        let bodies: Vec<_> = chunk.iter().map(|r| &r.1).collect();
        query(
            "INSERT INTO srch_entry SELECT $1,'s-'||r,'row1',0,b,
           jsonb_build_object('prefix',0,'normalized',b,'ranges',jsonb_build_array(
             jsonb_build_object('address',jsonb_build_object('v',1,'rev',r,'snap','s-'||r,
             'space',$4::text,'part','p1','ref','row1'))))
           FROM unnest($2::text[],$3::text[]) u(r,b)",
        )
        .bind(generation)
        .bind(&ids)
        .bind(bodies)
        .bind(&lab.space)
        .execute(&mut lab.db)
        .await?;
        query("INSERT INTO srch_index_member SELECT $1,'s-'||r,1,false,sha256(convert_to(r,'UTF8')),$1
               FROM unnest($2::text[]) u(r)")
            .bind(generation).bind(ids).execute(&mut lab.db).await?;
    }
    query("SELECT switch_index(1,$1,$2)")
        .bind(generation)
        .bind(sha("fixture/1"))
        .execute(&mut lab.db)
        .await?;
    for sql in [
        "SELECT count(*) FROM host_refs",
        "SELECT count(*) FROM lib_head",
        "SELECT count(*) FROM srch_entry",
        "SELECT count(*) FROM srch_index_member",
    ] {
        ensure!(lab.count(sql).await? == i64::try_from(size)?);
    }
    Ok(())
}

pub(super) async fn measure(lab: &mut Lab, size: usize) -> Result<()> {
    let mut pg_times = Vec::new();
    let expected = (0..size)
        .filter(|id| id % 100 == 3)
        .map(|id| format!("archive-{id:06}"))
        .collect::<Vec<_>>();
    ensure!(
        lab.count("SELECT count(*) FROM srch_entry WHERE body LIKE 'needle %'")
            .await?
            == i64::try_from(expected.len() * 4)?
    );
    for _ in 0..20 {
        let start = Instant::now();
        // Candidate retrieval only. This is not a substitute for Library::lookup
        // or command-level authorization. Check every allowed object identity.
        let actual: Vec<String> = query_scalar(
            "WITH candidates AS MATERIALIZED (
                 SELECT x.object_key,x.rev,t.snap,t.ref FROM srch_entry t
                 JOIN srch_index_member m ON (t.gen,t.snap)=(m.entry_gen,m.snap)
                 JOIN lib_head h ON h.snap=m.snap
                 JOIN host_refs x ON x.rev=h.rev JOIN lib_revision r ON r.rev=x.rev
                 WHERE m.gen=(SELECT active_index FROM lib_gate) AND x.source='lab'
                   AND r.acl='acl' AND t.body LIKE 'needle %')
             SELECT object_key::text FROM candidates WHERE path_ok(rev) AND readable(snap,ref)
             ORDER BY object_key",
        )
        .fetch_all(&mut lab.db)
        .await?;
        pg_times.push(start.elapsed().as_micros());
        ensure!(actual == expected, "ACL-filtered candidates differ");
    }
    println!(
        "sql_candidates hits={} p95_us={} samples=20",
        expected.len(),
        p95(&mut pg_times)
    );
    Ok(())
}

pub(super) async fn library_cost(lab: &mut Lab, size: usize, lag: usize) -> Result<()> {
    let mut times = Vec::new();
    for _ in 0..20 {
        let now = Instant::now();
        let output = match lookup(lab, "needle").await {
            Ok(output) => output,
            Err(error) => {
                let cancelled = error
                    .downcast_ref::<sqlx::Error>()
                    .and_then(sqlx::Error::as_database_error)
                    .is_some_and(|db| {
                        db.code().as_deref() == Some("57014")
                            && db.message().contains("statement timeout")
                    });
                let expired = matches!(error.downcast_ref(), Some(unidock_model::Error::Denied))
                    && now.elapsed().as_secs() >= 4;
                if !cancelled && !expired {
                    return Err(error);
                }
                println!(
                    "library completed={} timeout_ms={} p95_us=unavailable target_met=false error={error}",
                    times.len(),
                    now.elapsed().as_millis()
                );
                return Err(error);
            }
        };
        times.push(now.elapsed().as_micros());
        ensure!(output["index_lag"]["heads"] == lag && output["unknown_remainder"] == (lag > 0));
        let mut seen = std::collections::BTreeSet::new();
        for hit in output["hits"].as_array().unwrap() {
            let id = hit["title"]
                .as_str()
                .unwrap()
                .strip_prefix("archive-")
                .unwrap()
                .parse::<usize>()?;
            ensure!(hit["source"] == "lab" && id < size && id % 100 == 3 && seen.insert(id));
        }
        ensure!(seen.len() == (size / 100).min(50) && output["found"] == seen.len());
    }
    let elapsed = p95(&mut times);
    println!(
        "library lag_heads={lag} samples=20 p95_us={elapsed} target_met={}",
        elapsed <= 200_000
    );
    ensure!(elapsed <= 200_000, "library p95 exceeded 200 ms");
    Ok(())
}

pub(super) async fn walk(lab: &mut Lab, size: usize) -> Result<()> {
    let q: Lookup = serde_json::from_value(json!({"mode":"literal","term":"needle","limit":50}))?;
    let mut keys = std::collections::BTreeSet::new();
    let mut token: Option<String> = None;
    loop {
        let page = Library {
            permit: &lab.gate.library()?,
            policy: &lab.gate,
        }
        .lookup(&mut lab.db, &q, token.as_deref())
        .await?;
        for hit in page["hits"].as_array().unwrap() {
            ensure!(
                hit["source"] == "lab" && keys.insert(hit["title"].as_str().unwrap().to_owned())
            );
        }
        token = page["cursor"].as_str().map(str::to_owned);
        ensure!(page["more"] == token.is_some());
        if token.is_none() {
            break;
        }
        ensure!(page["found"] == 50 && keys.len() < size / 100);
    }
    ensure!(
        keys.into_iter()
            .eq((3..size).step_by(100).map(|id| format!("archive-{id:06}")))
    );
    println!(
        "library_cursor visible={} missing=0 duplicates=0",
        size / 100
    );
    Ok(())
}

pub(super) async fn pressure(lab: &mut Lab, size: usize) -> Result<()> {
    for pending in [0, 1] {
        let added = if pending == 1 {
            let mut ingress = connect(&lab.socket, &lab.fs, "ingress").await?;
            receive(&mut ingress, vec![document(size + 3)]).await?
        } else {
            Vec::new()
        };
        let mut times = Vec::new();
        let acquisitions = lab.count("SELECT count(*) FROM lib_acquisition").await?;
        ensure!(acquisitions == i64::try_from(size)? + pending);
        for _ in 0..20 {
            let start = Instant::now();
            let count = lab
                .count("SELECT count(*)::bigint FROM pending_read")
                .await?;
            times.push(start.elapsed().as_micros());
            ensure!(count == pending);
        }
        println!(
            "pressure acquisitions={acquisitions} pending={pending} samples=20 p95_us={}",
            p95(&mut times)
        );
        if pending == 1 {
            heads(&mut lab.db, &added).await?;
        }
    }
    library_cost(lab, size, 1).await
}
