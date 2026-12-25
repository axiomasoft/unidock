use crate::support::*;
use anyhow::{Result, ensure};
use fasynthes_core::{PolicyGate, local::*};
use fasynthes_model::*;
use fasynthes_pg::{Cut, blocks, search::*};
use serde_json::{Value, json};

#[macro_export]
macro_rules! library {
    ($l:ident) => {
        fasynthes_pg::search::Library {
            permit: &$l.gate.library()?,
            policy: &$l.gate,
        }
    };
}
pub(crate) use library;

pub(crate) fn lookup(s: &str) -> Lookup {
    Lookup {
        term: s.into(),
        mode: Mode::Literal,
        tag: None,
        limit: 8,
        min_value: None,
        max_value: None,
        trigram_threshold: None,
        ranked: false,
        include_chunks: false,
    }
}
pub(crate) fn question() -> Question {
    Question {
        term: "needle".into(),
        tag: None,
    }
}

pub(crate) async fn fixture(l: &mut Lab, slot: bool) -> Result<(String, String)> {
    // Independent source, before PG. Two files, 600 text parts each.
    let first = if slot { 601 } else { 1 };
    let label = if slot { "privateTitle" } else { "visible" };
    let source: Vec<_> = (first..first + 600)
        .map(|i| {
            (
                format!("p{i}"),
                format!("needle {label} {i} сталь 1.2"),
                if i == 1200 {
                    "50 конец детали FINAL"
                } else {
                    "50 конец детали"
                },
            )
        })
        .collect();
    let raw = serde_json::to_vec(&source)?;
    let mut c = command(slot);
    c.external.object_key = label.into();
    c.bytes = raw.len() as u64;
    c.sha = hash(&raw);
    let response = l
        .exchange(packet(&c, false), Some(raw), Cut::None, false)
        .await?;
    let r: Accepted = serde_json::from_value(response["data"].clone())?;
    let (snap, _) = blocks::start(
        &mut l.db,
        &c,
        &r,
        &l.gate.require(&c, "build")?,
        &l.worker.ready()?,
    )
    .await?;
    let mut loc: Vec<_> = source
        .iter()
        .map(|(part, _, _)| json!({"part":part}))
        .collect();
    if !slot {
        loc.extend([json!({"part":"blank"}), json!({"part":"visual"})])
    }
    blocks::plan(&mut l.db, &snap, &loc, 1).await?;
    for (i, item) in loc.iter().enumerate() {
        let key = item["part"].as_str().unwrap();
        let lease = blocks::claim(&mut l.db, 1, &format!("{snap}-{key}")).await?;
        let mut proofs = Vec::new();
        if let Some((_, a, b)) = source.get(i) {
            for (n, text) in [a.as_str(), b].iter().enumerate() {
                let row = json!({"row":n+1,"text":text,"cells":{},"strings":{}});
                blocks::put(
                    &mut l.db,
                    &lease,
                    n as i32,
                    &row,
                    &blocks::bounds(&row),
                    Cut::None,
                )
                .await?;
                proofs.push(hash(row.to_string()));
            }
        }
        blocks::finish(
            &mut l.db,
            &lease,
            &proofs,
            item,
            (key == "visual").then_some("not_reviewed"),
        )
        .await?;
    }
    blocks::seal(
        &mut l.db,
        &snap,
        &r.rev,
        1,
        &json!({"count":loc.len(),"inventory":loc}),
        false,
    )
    .await?;
    Ok((r.rev, snap))
}

pub(crate) fn input(a: &Address, cell: &str) -> Input {
    let mut addr = a.clone();
    addr.selector.cell = cell.into();
    addr.anchor = anchor(&addr.part, coordinate(cell).unwrap().1);
    Input {
        item: cell.into(),
        address: serde_json::from_value(json!(addr)).unwrap(),
        crop: None,
    }
}
pub(crate) fn plan(windows: Vec<Window>) -> Plan {
    Plan {
        windows,
        default: Profile::Spelling,
        rules: None,
        documents: Default::default(),
        regions: Default::default(),
    }
}
pub(crate) struct Client(pub(crate) &'static str);
impl LocalHandler for Client {
    fn manifest(&self) -> Value {
        json!({"family":self.0,"version":"1","schema":"local-answer/1","operation":"read","rules":"1","implementation":hash(include_bytes!("main.rs"))})
    }
    fn execute(&self, packet: &Packet) -> Result<Vec<Answer>> {
        let mut a = Technical.execute(packet)?;
        match self.0 {
            "missing" => a.clear(),
            "context" => a[0].item = "D3".into(),
            "duplicate" => a.push(a[0].clone()),
            "wrong" => a[0].proposal = Some(json!({"spelling":"0"})),
            "client" => {
                ensure!(packet.context.contains_key("D3"), "missing context")
            }
            _ => unreachable!(),
        }
        Ok(a)
    }
}
