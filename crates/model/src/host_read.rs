use super::*;
use crate::Error;

// Only the immutable fields of an accepted receipt are lookup keys.
// replica_alive is a historical observation, never an authorization.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ReadReceipt {
    pub state: String,
    pub doc: String,
    pub rev: String,
    pub request_sha: String,
    pub replica_alive: bool,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Cursor {
    pub snap: String,
    pub ordinal: i64,
    pub block: i32,
    pub index: usize,
    pub checksum: String,
}

#[derive(Deserialize, Serialize)]
#[serde(untagged)]
pub enum ReadSelector {
    Cell(Selector),
    Record(RecordSelector),
    Segment(SegmentSelector),
}
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SegmentSelector {
    pub kind: String,
    pub path: [String; 2],
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "lowercase", deny_unknown_fields)]
pub enum ReadQuery {
    Page { limit: usize, after: Option<Cursor> },
    Address(Address<ReadSelector>),
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct HostRead {
    pub receipt: ReadReceipt,
    pub query: ReadQuery,
}
impl HostRead {
    pub fn validate(&self) -> Result<()> {
        let r = &self.receipt;
        let digest = |s: &str| {
            s.len() == 64
                && s.bytes()
                    .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
        };
        ensure!(
            r.state == "accepted" && id(&r.doc) && id(&r.rev) && digest(&r.request_sha),
            Error::BadSchema
        );
        match &self.query {
            ReadQuery::Page { limit, after } => {
                ensure!((1..=128).contains(limit), Error::BadSchema);
                if let Some(c) = after {
                    ensure!(
                        id(&c.snap)
                            && (0..=9007199254740991).contains(&c.ordinal)
                            && c.block >= 0
                            && c.index < 128
                            && digest(&c.checksum),
                        Error::BadSchema
                    );
                }
            }
            ReadQuery::Address(a) => {
                ensure!(
                    a.v == 1
                        && [&a.space, &a.rev, &a.snap, &a.part, &a.anchor]
                            .iter()
                            .all(|s| id(s)),
                    Error::BadSchema
                );
                ensure!(a.rev == r.rev, Error::Denied);
                match &a.selector {
                    ReadSelector::Cell(s) => {
                        coordinate(&s.cell).map_err(|_| anyhow::anyhow!(Error::BadSchema))?;
                    }
                    ReadSelector::Record(s) => {
                        ensure!(s.kind == "record" && id(&s.path[0]), Error::BadSchema)
                    }
                    ReadSelector::Segment(s) => ensure!(
                        s.kind == "segment" && s.path.iter().all(|v| id(v)),
                        Error::BadSchema
                    ),
                }
            }
        }
        Ok(())
    }
}
