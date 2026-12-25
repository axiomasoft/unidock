//! Single-threaded deterministic simulation traits (`Clock`, `Transport`, `BlobFs`, `PgStore`)
//! using `BTreeMap` for reproducible seed execution (`turmoil`-style offline harness) plus an
//! Elle WR/WW/RW dependency-cycle checker.
use anyhow::{Result, bail};
use std::collections::{BTreeMap, BTreeSet};

pub trait Clock {
    fn now_ms(&self) -> u64;
    fn advance_ms(&mut self, delta: u64);
}

pub trait Transport {
    fn send(&mut self, from: &str, to: &str, payload: Vec<u8>) -> Result<()>;
    fn deliver_next(&mut self, to: &str) -> Option<(String, Vec<u8>)>;
    fn set_drop_after_commit(&mut self, drop: bool);
}

pub trait BlobFs {
    fn write_staged(&mut self, name: &str, bytes: Vec<u8>) -> Result<()>;
    fn fsync(&mut self, name: &str) -> Result<()>;
    fn clear_cache(&mut self);
    fn read(&self, name: &str) -> Option<&[u8]>;
    fn set_enospc(&mut self, enabled: bool);
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TxError {
    Serialization,
    ConnectionLostAfterCommit,
    Denied,
}

pub trait PgStore {
    fn read_key(&self, key: &str) -> Option<i64>;
    fn write_tx(
        &mut self,
        ops: &[(String, i64)],
        read_set: &[String],
    ) -> std::result::Result<(), TxError>;
}

/// Deterministic PRNG (SplitMix64) for reproducible simulation schedules.
#[derive(Debug, Clone)]
pub struct DetRng(u64);

impl DetRng {
    pub const fn new(seed: u64) -> Self {
        Self(seed)
    }
    pub fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e37_79b9_7f4a_7c15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
        z ^ (z >> 31)
    }
    pub fn range(&mut self, upper: usize) -> usize {
        if upper == 0 {
            0
        } else {
            (self.next_u64() as usize) % upper
        }
    }
}

/// Deterministic `BTreeMap`-backed cluster implementing all four simulation traits.
#[derive(Default)]
pub struct SimCluster {
    pub now_ms: u64,
    pub drop_after_commit: bool,
    pub enospc: bool,
    queues: BTreeMap<String, Vec<(String, Vec<u8>)>>,
    durable_files: BTreeMap<String, Vec<u8>>,
    cached_files: BTreeMap<String, Vec<u8>>,
    kv: BTreeMap<String, i64>,
}

impl SimCluster {
    pub fn new() -> Self {
        Self::default()
    }
    pub fn write_torn(&mut self, name: &str, partial: Vec<u8>) {
        // Unsynced torn write lives only in volatile cache until fsync.
        self.cached_files.insert(name.to_owned(), partial);
    }
}

impl Clock for SimCluster {
    fn now_ms(&self) -> u64 {
        self.now_ms
    }
    fn advance_ms(&mut self, delta: u64) {
        self.now_ms = self.now_ms.saturating_add(delta);
    }
}

impl Transport for SimCluster {
    fn send(&mut self, from: &str, to: &str, payload: Vec<u8>) -> Result<()> {
        self.queues
            .entry(to.to_owned())
            .or_default()
            .push((from.to_owned(), payload));
        Ok(())
    }
    fn deliver_next(&mut self, to: &str) -> Option<(String, Vec<u8>)> {
        let q = self.queues.get_mut(to)?;
        if q.is_empty() {
            None
        } else {
            Some(q.remove(0))
        }
    }
    fn set_drop_after_commit(&mut self, drop: bool) {
        self.drop_after_commit = drop;
    }
}

impl BlobFs for SimCluster {
    fn write_staged(&mut self, name: &str, bytes: Vec<u8>) -> Result<()> {
        if self.enospc {
            bail!("ENOSPC");
        }
        self.cached_files.insert(name.to_owned(), bytes);
        Ok(())
    }
    fn fsync(&mut self, name: &str) -> Result<()> {
        if self.enospc {
            bail!("ENOSPC");
        }
        if let Some(bytes) = self.cached_files.get(name).cloned() {
            self.durable_files.insert(name.to_owned(), bytes);
        }
        Ok(())
    }
    fn clear_cache(&mut self) {
        self.cached_files.clear();
    }
    fn read(&self, name: &str) -> Option<&[u8]> {
        self.cached_files
            .get(name)
            .or_else(|| self.durable_files.get(name))
            .map(Vec::as_slice)
    }
    fn set_enospc(&mut self, enabled: bool) {
        self.enospc = enabled;
    }
}

impl PgStore for SimCluster {
    fn read_key(&self, key: &str) -> Option<i64> {
        self.kv.get(key).copied()
    }
    fn write_tx(
        &mut self,
        ops: &[(String, i64)],
        _read_set: &[String],
    ) -> std::result::Result<(), TxError> {
        for (k, v) in ops {
            self.kv.insert(k.clone(), *v);
        }
        if self.drop_after_commit {
            // Commit already happened; simulate SQLSTATE 08006 post-commit disconnect.
            return Err(TxError::ConnectionLostAfterCommit);
        }
        Ok(())
    }
}

/// Operation record for Elle-style list-append / version-order cycle detection.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ElleOp {
    Read { key: String, observed: Vec<i64> },
    Append { key: String, value: i64 },
}

#[derive(Debug, Clone)]
pub struct ElleTx {
    pub tx_id: usize,
    pub ops: Vec<ElleOp>,
}

/// Checks a history of committed list-append transactions for WR, WW, and RW dependency cycles.
/// Returns `Ok(())` when acyclic (no G1c/G2-item cycles), or `Err(description)` on cycle.
pub fn check_elle_cycles(history: &[ElleTx]) -> std::result::Result<(), String> {
    let mut writer_of: BTreeMap<(String, i64), usize> = BTreeMap::new();
    let mut order_in_key: BTreeMap<String, Vec<usize>> = BTreeMap::new();
    let mut edges: BTreeMap<usize, BTreeSet<usize>> = BTreeMap::new();

    for tx in history {
        edges.entry(tx.tx_id).or_default();
        for op in &tx.ops {
            if let ElleOp::Append { key, value } = op {
                if let Some(prev) = writer_of.insert((key.clone(), *value), tx.tx_id)
                    && prev != tx.tx_id
                {
                    return Err(format!("duplicate append value {value} on key {key}"));
                }
                let seq = order_in_key.entry(key.clone()).or_default();
                if let Some(&prev_tx) = seq.last()
                    && prev_tx != tx.tx_id
                {
                    edges.entry(prev_tx).or_default().insert(tx.tx_id);
                }
                seq.push(tx.tx_id);
            }
        }
    }

    for tx in history {
        for op in &tx.ops {
            if let ElleOp::Read { key, observed } = op {
                // WR edges: reader depends on every writer whose value it observed.
                for &val in observed {
                    if let Some(&wtx) = writer_of.get(&(key.clone(), val))
                        && wtx != tx.tx_id
                    {
                        edges.entry(wtx).or_default().insert(tx.tx_id);
                    }
                }
                // Check prefix consistency & add RW anti-dependency to subsequent writers.
                if let Some(first_unseen) = order_in_key.get(key).and_then(|seq| {
                    seq.iter()
                        .copied()
                        .skip(observed.len())
                        .find(|&t| t != tx.tx_id)
                }) {
                    edges.entry(tx.tx_id).or_default().insert(first_unseen);
                }
            }
        }
    }

    // Standard 3-color DFS cycle detection (0=unvisited, 1=visiting, 2=done).
    let mut color: BTreeMap<usize, u8> = BTreeMap::new();
    let nodes: Vec<usize> = edges.keys().copied().collect();
    for node in nodes {
        if color.get(&node).copied().unwrap_or(0) == 0 && has_cycle(node, &edges, &mut color) {
            return Err(format!(
                "elle dependency cycle detected involving tx {node}"
            ));
        }
    }
    Ok(())
}

fn has_cycle(
    node: usize,
    edges: &BTreeMap<usize, BTreeSet<usize>>,
    color: &mut BTreeMap<usize, u8>,
) -> bool {
    color.insert(node, 1);
    if let Some(nexts) = edges.get(&node) {
        for &nxt in nexts {
            match color.get(&nxt).copied().unwrap_or(0) {
                1 => return true,
                0 if has_cycle(nxt, edges, color) => return true,
                _ => {}
            }
        }
    }
    color.insert(node, 2);
    false
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sim_cluster_models_lazyfs_enospc_and_post_commit_drop() {
        let mut sim = SimCluster::new();
        sim.advance_ms(25);
        assert_eq!(sim.now_ms(), 25);

        sim.write_staged("anchor.json", b"{\"v\":1}".to_vec())
            .unwrap();
        sim.fsync("anchor.json").unwrap();
        sim.write_torn("anchor.json", b"{\"v\":".to_vec());
        sim.clear_cache();
        assert_eq!(sim.read("anchor.json"), Some(b"{\"v\":1}".as_slice()));

        sim.set_enospc(true);
        assert!(sim.write_staged("big", vec![0; 16]).is_err());
        sim.set_enospc(false);

        sim.set_drop_after_commit(true);
        assert_eq!(
            sim.write_tx(&[("epoch".into(), 2)], &[]),
            Err(TxError::ConnectionLostAfterCommit)
        );
        assert_eq!(sim.read_key("epoch"), Some(2));
    }

    #[test]
    fn elle_checker_accepts_serial_and_rejects_cycle() {
        let good = vec![
            ElleTx {
                tx_id: 1,
                ops: vec![ElleOp::Append {
                    key: "k".into(),
                    value: 1,
                }],
            },
            ElleTx {
                tx_id: 2,
                ops: vec![
                    ElleOp::Read {
                        key: "k".into(),
                        observed: vec![1],
                    },
                    ElleOp::Append {
                        key: "k".into(),
                        value: 2,
                    },
                ],
            },
        ];
        assert!(check_elle_cycles(&good).is_ok());

        let cyclic = vec![
            ElleTx {
                tx_id: 1,
                ops: vec![
                    ElleOp::Append {
                        key: "x".into(),
                        value: 1,
                    },
                    ElleOp::Read {
                        key: "y".into(),
                        observed: vec![2],
                    },
                ],
            },
            ElleTx {
                tx_id: 2,
                ops: vec![
                    ElleOp::Append {
                        key: "y".into(),
                        value: 2,
                    },
                    ElleOp::Read {
                        key: "x".into(),
                        observed: vec![1],
                    },
                ],
            },
        ];
        assert!(check_elle_cycles(&cyclic).is_err());
    }
}
