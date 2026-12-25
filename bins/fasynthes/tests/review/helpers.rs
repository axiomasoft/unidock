use crate::support::*;
use anyhow::Result;
use fasynthes_core::{PolicyGate, local::*};
use fasynthes_model::*;
use fasynthes_pg::{Cut, blocks, local::PixelGrant, pages, review::*};
use serde_json::{Value, json};
use sqlx::{Connection, query};

pub(crate) const DIGIT: &str = "89504e470d0a1a0a0000000d494844520000000c000000080802000000428689a60000002b49444154789c63608081ffa800591c41612a4226712a22dd246437213310266135005d90a00a2c26610500dde4cb35ccfd01e60000000049454e44ae426082";
pub(crate) const NOTE: &str = "89504e470d0a1a0a0000000d494844520000001400000008080200000076ff48ba0000003449444154789c63f88f0a181818e00c0820c086eb818b228be023916d43b399189201530f0936235b4b943fe1ecff148081d30c00a5ec4bc3746492810000000049454e44ae426082";
pub(crate) struct Reader(pub(crate) &'static str);
impl LocalHandler for Reader {
    fn manifest(&self) -> Value {
        json!({"family":"trial","version":self.0,"operation":"read","schema":"local-answer/1",
            "model":"synthetic","weights":null,"language":"ru","dpi":72,"preprocessing":"none","training":false})
    }
    fn execute(&self, packet: &Packet) -> Result<Vec<Answer>> {
        Ok(packet
            .targets
            .keys()
            .map(|k| Answer {
                item: k.clone(),
                proposal: Some(json!({"spelling":if self.0=="first" {"8"}else{"0,8"}})),
                gap: None,
            })
            .collect())
    }
}

#[macro_export]
macro_rules! library {
    ($l:ident) => {
        fasynthes_pg::search::Library {
            policy: &$l.gate,
            permit: &$l.gate.library()?,
        }
    };
}
#[macro_export]
macro_rules! actor {
    ($l:ident,$who:expr) => {
        fasynthes_pg::review::Review {
            library: $crate::helpers::library!($l),
            actor: $who,
        }
    };
}
pub(crate) use {actor, library};

pub(crate) async fn snapshot(
    l: &mut Lab,
    version: &str,
) -> Result<(String, Plan, Vec<PixelGrant>)> {
    let source = json!([DIGIT, NOTE]).to_string().into_bytes();
    let c = synthetic_command(&source);
    let r: Accepted = serde_json::from_value(
        l.exchange(packet(&c, false), Some(source), Cut::None, false)
            .await?["data"]
            .clone(),
    )?;
    let spec = json!({"reader":"synthetic","version":version});
    query("INSERT INTO lib_handler VALUES($1,'synthetic',$2,'reader',$3,'enabled')")
        .bind(digest(&spec))
        .bind(version)
        .bind(&spec)
        .execute(&mut l.db)
        .await?;
    let (snap, _) = blocks::start(&mut l.db, &c, &r, &l.gate.require(&c, "build")?, &spec).await?;
    let locs = [
        json!({"part":"p317","page":317}),
        json!({"part":"p492","page":492}),
    ];
    blocks::plan(&mut l.db, &snap, &locs, 1).await?;
    let mut grants = vec![];
    let mut inputs = vec![];
    for (page, raw, width) in [(317, DIGIT, 12), (492, NOTE, 20)] {
        let part = format!("p{page}");
        let mut tr = serde_json::from_str::<Value>(include_str!(
            "../../../../tests/fixtures/examples.json"
        ))?["transform"]["ok"]
            .clone();
        tr["page"] = json!(page);
        tr["ink_check"] = json!(hash(hex::decode(raw)?));
        let data = json!({"v":1,"kind":"trControl","records":[tr]});
        let addr = |layer: &str, w: i64, h: i64| Address {
            v: 1,
            space: l.space.clone(),
            rev: r.rev.clone(),
            snap: snap.clone(),
            part: part.clone(),
            anchor: format!("{part}-{layer}"),
            selector: json!({"page":page,"layer":layer,"transform":hash(tr.to_string()),
            "polygon":[{"x":0,"y":0},{"x":w*1000000,"y":0},{"x":w*1000000,"y":h*1000000},{"x":0,"y":h*1000000}]}),
        };
        let m = addr("transform", 100, 100);
        let img = addr("poppler", width, 8);
        let ticket = pages::take(&mut l.db, &snap, &part, "read", 1).await?;
        let mut tx = l.db.begin().await?;
        pages::store(&mut tx,&ticket,&[
            json!({"ref":m.anchor,"selector":m.selector,"codec":"json1","hex":hex::encode(data.to_string()),"sha":hash(data.to_string())}),
            json!({"ref":img.anchor,"selector":img.selector,"codec":"png1","hex":raw,"sha":hash(hex::decode(raw)?)})
        ],None).await?;
        tx.commit().await?;
        let crop = [0, 0, width, 8];
        inputs.push(Input {
            item: part.clone(),
            address: img.clone(),
            crop: Some(crop),
        });
        inputs.push(Input {
            item: format!("tr{page}"),
            address: m,
            crop: None,
        });
        grants.push(PixelGrant {
            address: img,
            allowed: crop,
        });
    }
    blocks::seal(
        &mut l.db,
        &snap,
        &r.rev,
        1,
        &json!({"count":2,"inventory":locs}),
        false,
    )
    .await?;
    let target = inputs.remove(0);
    Ok((
        snap,
        Plan {
            windows: vec![Window {
                targets: vec![target],
                context: inputs,
                prior: vec![],
            }],
            default: Profile::Transcription,
            rules: None,
            documents: Default::default(),
            regions: Default::default(),
        },
        grants,
    ))
}

pub(crate) fn feedback(run: &str, command: &str, category: &str, proposal: &str) -> Value {
    json!({"v":1,"run":run,"window":0,"item":"p317","command":command,"reason":"inspection","category":category,"proposal":proposal})
}

pub(crate) async fn decide(
    l: &mut Lab,
    ids: &[String],
    head: &str,
    next: Option<&str>,
    action: &str,
    grants: &[PixelGrant],
) -> Result<()> {
    let proofs: Value = ids
        .iter()
        .map(|k| (k.clone(), json!(hash(json!([k, action, next]).to_string()))))
        .collect();
    actor!(l, "human")
        .decide(
            &mut l.db,
            Decision {
                command: &hash(proofs.to_string()),
                issues: ids,
                expected_head: head,
                replacement: next,
                action,
                evidence: &proofs,
            },
            grants,
        )
        .await
}
