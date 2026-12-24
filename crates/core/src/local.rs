//! The handler sees a bounded packet, never a database connection, grant,
//! file path, original or mutable catalog. Application-specific meaning stays
//! outside this technical reading contract.
use super::*;
use anyhow::Context;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

#[derive(Serialize, Deserialize, Clone, Debug)]
#[serde(deny_unknown_fields)]
pub struct Input {
    pub item: String,
    pub address: Address<Value>,
    pub crop: Option<[i64; 4]>,
}

#[derive(Serialize, Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Window {
    pub targets: Vec<Input>,
    pub context: Vec<Input>,
    pub prior: Vec<usize>,
}
impl Window {
    pub fn inputs(&self) -> impl Iterator<Item = (&Input, &'static str)> {
        self.targets
            .iter()
            .map(|t| (t, "target"))
            .chain(self.context.iter().map(|t| (t, "context")))
    }
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Profile {
    Spelling,
    Decimal,
    Ink,
    Transcription,
    Review,
    Unavailable,
}

/// Rules operate on verified observations, never on a filename or a hint from a sender.
/// A missing cache or formula is distinct from an ordinary grid value.
#[derive(Default, Serialize, Deserialize, Clone)]
#[serde(default, deny_unknown_fields)]
pub struct ReadRules {
    pub missing: Option<Profile>,
    pub formula: Option<Profile>,
    pub grid: Option<Profile>,
    pub text: Option<Profile>,
    pub pixels: Option<Profile>,
}

impl ReadRules {
    fn select(&self, value: &Value) -> Option<(Profile, &'static str)> {
        if value["state"] == "pixels" {
            return self.pixels.map(|p| (p, "pixels"));
        }
        if value["state"] != "present" || !value["lexeme"].is_string() {
            return self.missing.map(|p| (p, "missing"));
        }
        match value["layer"].as_str() {
            Some("grid") if !value["cell"]["formula"].is_null() && self.formula.is_some() => {
                self.formula.map(|p| (p, "formula"))
            }
            Some("grid") => self.grid.map(|p| (p, "grid")),
            Some("text") => self.text.map(|p| (p, "text")),
            _ => None,
        }
    }
}

#[derive(Serialize, Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Plan {
    pub windows: Vec<Window>,
    pub default: Profile,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub rules: Option<ReadRules>,
    #[serde(default)]
    pub documents: BTreeMap<String, Profile>,
    #[serde(default)]
    pub regions: BTreeMap<String, Profile>,
}
impl Input {
    pub fn region(&self) -> String {
        hash(json!([self.address, self.crop]).to_string())
    }
}
impl Plan {
    pub fn route(&self, input: &Input, value: &Value) -> (Profile, &'static str) {
        if let Some(p) = self.regions.get(&input.region()) {
            (*p, "region")
        } else if let Some(p) = self.documents.get(&input.address.rev) {
            (*p, "revision")
        } else {
            self.rules
                .as_ref()
                .and_then(|r| r.select(value))
                .unwrap_or((self.default, "operation"))
        }
    }
    pub fn order(&self) -> Result<Vec<usize>> {
        ensure!((1..=32).contains(&self.windows.len()), "Limit");
        let mut order = Vec::new();
        let mut covered = BTreeSet::new();
        while order.len() < self.windows.len() {
            let (n, w) = self
                .windows
                .iter()
                .enumerate()
                .find(|(i, w)| !order.contains(i) && w.prior.iter().all(|p| order.contains(p)))
                .context("cycle")?;
            ensure!(
                !w.targets.is_empty() && w.targets.len() + w.context.len() <= 32,
                "Limit"
            );
            let mut keys = BTreeSet::new();
            let mut addresses = BTreeSet::new();
            for (input, role) in w.inputs() {
                ensure!(
                    id(&input.item) && keys.insert(&input.item) && addresses.insert(input.region()),
                    "duplicate input"
                );
                if role == "target" {
                    ensure!(covered.insert(input.region()), "duplicate target")
                }
            }
            order.push(n);
        }
        Ok(order)
    }
}

pub struct Packet {
    pub targets: BTreeMap<String, (Profile, Value)>,
    pub context: BTreeMap<String, Value>,
}
#[derive(Debug, Serialize, Deserialize, Clone, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Answer {
    pub item: String,
    pub proposal: Option<Value>,
    pub gap: Option<String>,
}
pub trait LocalHandler {
    fn manifest(&self) -> Value;
    fn execute(&self, packet: &Packet) -> Result<Vec<Answer>>;
}
pub struct Technical;
impl LocalHandler for Technical {
    fn manifest(&self) -> Value {
        json!({"family":"technical","version":"2","operation":"read","rules":"1",
            "schema":"local-answer/1","profiles":["spelling","decimal","ink","review","unavailable"],
            "implementation":hash(include_bytes!("local.rs")),"weights":null,"model":null,"training":false})
    }
    fn execute(&self, packet: &Packet) -> Result<Vec<Answer>> {
        Ok(packet
            .targets
            .iter()
            .map(|(key, (p, v))| technical(key, *p, v))
            .collect())
    }
}

// Decimal strings stay exact. No floating conversion or thousands inference.
fn decimal(s: &str) -> Option<String> {
    let s = s.trim();
    let digits = s.strip_prefix('-').unwrap_or(s);
    let mut groups = digits.split([',', '.']);
    let whole = groups.next()?;
    let fraction = groups.next();
    if groups.next().is_some()
        || ![Some(whole), fraction]
            .into_iter()
            .flatten()
            .all(|v| !v.is_empty() && v.bytes().all(|b| b.is_ascii_digit()))
    {
        return None;
    }
    let mut out = whole.trim_start_matches('0').to_owned();
    if out.is_empty() {
        out.push('0')
    }
    if let Some(f) = fraction {
        let f = f.trim_end_matches('0');
        if !f.is_empty() {
            out.push('.');
            out.push_str(f)
        }
    }
    if s.starts_with('-') && out != "0" {
        out.insert(0, '-')
    }
    Some(out)
}
fn technical(item: &str, profile: Profile, v: &Value) -> Answer {
    let mut out = Answer {
        item: item.into(),
        proposal: None,
        gap: None,
    };
    if profile == Profile::Review {
        out.gap = Some("review_required".into())
    } else if matches!(profile, Profile::Unavailable | Profile::Transcription) {
        out.gap = Some("route_unavailable".into())
    } else if profile == Profile::Ink && v["rgb"].is_string() {
        let ink = v["rgb"]
            .as_str()
            .unwrap()
            .as_bytes()
            .as_chunks::<6>()
            .0
            .iter()
            .filter(|p| *p != b"ffffff")
            .count();
        out.proposal = Some(json!({"ink_pixels":ink}))
    } else if v["state"] == "present"
        && let Some(s) = v["lexeme"].as_str()
    {
        match profile {
            Profile::Spelling => out.proposal = Some(json!({"spelling":s})),
            Profile::Decimal => out.proposal = decimal(s).map(|d| json!({"decimal":d})),
            _ => (),
        }
        if out.proposal.is_none() {
            out.gap = Some("not_applicable".into())
        }
    } else {
        out.gap = Some(v["state"].as_str().unwrap_or("unknown").into());
    }
    out
}
pub fn validate(packet: &Packet, answers: &[Answer]) -> Result<()> {
    let mut seen = BTreeSet::new();
    for a in answers {
        let (p, v) = packet.targets.get(&a.item).context("foreign target")?;
        ensure!(
            seen.insert(&a.item)
                && if *p == Profile::Transcription {
                    // A hypothesis is never a verdict. Only accept the bounded, granted pixel input.
                    (a.gap.is_some() && a.proposal.is_none())
                        || (v["pixels_sha"].is_string()
                            && v["rgb"].is_string()
                            && a.gap.is_none()
                            && a.proposal
                                .as_ref()
                                .and_then(|x| x["spelling"].as_str())
                                .is_some_and(|s| !s.is_empty() && s.len() <= 1024))
                } else {
                    *a == technical(&a.item, *p, v)
                },
            "invalid answer"
        );
    }
    ensure!(seen.len() == packet.targets.len(), "missing target");
    Ok(())
}

/// Bounded local composition. A specialist receives only the explicitly
/// selected pixel targets and the context of their window.
pub struct Hybrid<'a> {
    pub specialist: &'a dyn LocalHandler,
}
impl LocalHandler for Hybrid<'_> {
    fn manifest(&self) -> Value {
        let members = json!([Technical.manifest(), self.specialist.manifest()]);
        json!({"family":"hybrid","version":hash(members.to_string()),"members":members,
            "operation":"read","schema":"local-answer/1","training":false})
    }
    fn execute(&self, packet: &Packet) -> Result<Vec<Answer>> {
        let mut result = Vec::new();
        for (specialist, handler) in [
            (false, &Technical as &dyn LocalHandler),
            (true, self.specialist),
        ] {
            let targets: BTreeMap<_, _> = packet
                .targets
                .iter()
                .filter(|(_, (profile, _))| (*profile == Profile::Transcription) == specialist)
                .map(|(item, value)| (item.clone(), value.clone()))
                .collect();
            if targets.is_empty() {
                continue;
            }
            let sub = Packet {
                targets,
                context: packet.context.clone(),
            };
            let answers = handler.execute(&sub)?;
            validate(&sub, &answers)?;
            result.extend(answers);
        }
        Ok(result)
    }
}
