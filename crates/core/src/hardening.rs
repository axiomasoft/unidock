//! Pure operational hardening policies: combat D17 `PackageQuota` and P0-P3 `LoadShedder`.
use serde::{Deserialize, Serialize};
use std::sync::Mutex;
use unidock_model::{EXPANDED, Error, MAX, MAX_ORIGINAL, RSS};

/// Bounded resource profile governing intake, decompression, SST spilling, and PDF scans.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct PackageQuota {
    pub profile: &'static str,
    pub max_input_bytes: u64,
    pub max_original_bytes: u64,
    pub max_expanded_bytes: u64,
    pub max_entries: usize,
    pub max_rss_bytes: u64,
    pub max_wall_ms: u64,
    pub max_cpu_ms: u64,
    pub sst_spill_bytes: u64,
    pub max_pdf_pages: usize,
}

impl PackageQuota {
    /// Default D17 training profile (matches shipped `reader-worker` sandbox limits).
    pub const fn training() -> Self {
        Self {
            profile: "training",
            max_input_bytes: MAX,
            max_original_bytes: MAX_ORIGINAL,
            max_expanded_bytes: EXPANDED,
            max_entries: 256,
            max_rss_bytes: RSS,
            max_wall_ms: 30_000,
            max_cpu_ms: 30_000,
            sst_spill_bytes: 4 << 20,
            max_pdf_pages: 64,
        }
    }

    /// Production profile for large workbooks (>16 MiB via disk SST arena) and 500-page PDFs.
    pub const fn production() -> Self {
        Self {
            profile: "production",
            max_input_bytes: 64 << 20,
            max_original_bytes: 128 << 20,
            max_expanded_bytes: 256 << 20,
            max_entries: 4096,
            max_rss_bytes: 1024 << 20,
            max_wall_ms: 120_000,
            max_cpu_ms: 120_000,
            sst_spill_bytes: 4 << 20,
            max_pdf_pages: 1024,
        }
    }

    pub fn check_input(&self, bytes: u64) -> Result<(), Error> {
        if bytes <= self.max_input_bytes {
            Ok(())
        } else {
            Err(Error::Limit)
        }
    }

    pub fn check_original(&self, bytes: u64) -> Result<(), Error> {
        if bytes <= self.max_original_bytes {
            Ok(())
        } else {
            Err(Error::Limit)
        }
    }

    pub fn check_expanded(&self, bytes: u64, entries: usize) -> Result<(), Error> {
        if bytes <= self.max_expanded_bytes && entries <= self.max_entries {
            Ok(())
        } else {
            Err(Error::Limit)
        }
    }

    pub fn check_pdf_pages(&self, pages: usize) -> Result<(), Error> {
        if pages <= self.max_pdf_pages {
            Ok(())
        } else {
            Err(Error::Limit)
        }
    }
}

/// Request priority classes for backpressure and load shedding (10.md).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum Priority {
    /// Control plane: revocation, reconciliation, policy barrier, ACK. Never shed.
    P0 = 0,
    /// Active reads and recovery workflows.
    P1 = 1,
    /// Standard ingest and snapshot building.
    P2 = 2,
    /// Background work: reindexing, batch crawls, speculative scans.
    P3 = 3,
}

impl Priority {
    pub const fn threshold(self) -> Option<f64> {
        match self {
            Self::P0 => None,
            Self::P1 => Some(0.95),
            Self::P2 => Some(0.80),
            Self::P3 => Some(0.60),
        }
    }

    pub const fn as_index(self) -> usize {
        self as usize
    }
}

/// Normalized host/service pressure metrics in `[0.0, 1.0]`.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct Pressure {
    pub queue_ratio: f64,
    pub disk_ratio: f64,
    pub memory_ratio: f64,
}

impl Default for Pressure {
    fn default() -> Self {
        Self::zero()
    }
}

impl Pressure {
    pub fn zero() -> Self {
        Self {
            queue_ratio: 0.0,
            disk_ratio: 0.0,
            memory_ratio: 0.0,
        }
    }

    pub fn new(queue_ratio: f64, disk_ratio: f64, memory_ratio: f64) -> Self {
        Self {
            queue_ratio: clamp01(queue_ratio),
            disk_ratio: clamp01(disk_ratio),
            memory_ratio: clamp01(memory_ratio),
        }
    }

    pub fn from_counts(
        pending_jobs: u64,
        max_pending_jobs: u64,
        disk_used: u64,
        disk_total: u64,
        mem_used: u64,
        mem_limit: u64,
    ) -> Self {
        Self::new(
            ratio(pending_jobs, max_pending_jobs),
            ratio(disk_used, disk_total),
            ratio(mem_used, mem_limit),
        )
    }

    pub fn max_ratio(&self) -> f64 {
        self.queue_ratio.max(self.disk_ratio).max(self.memory_ratio)
    }

    pub fn resource_ratio(&self) -> f64 {
        self.disk_ratio.max(self.memory_ratio)
    }
}

fn ratio(used: u64, limit: u64) -> f64 {
    if limit == 0 {
        if used == 0 { 0.0 } else { 1.0 }
    } else {
        clamp01(used as f64 / limit as f64)
    }
}

fn clamp01(v: f64) -> f64 {
    if !v.is_finite() {
        1.0
    } else {
        v.clamp(0.0, 1.0)
    }
}

/// Serializable snapshot of `LoadShedder` counters and latest pressure sample.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ShedderSnapshot {
    pub admitted: [u64; 4],
    pub shed: [u64; 4],
    pub total_admitted: u64,
    pub total_shed: u64,
    pub pressure: Pressure,
    pub max_pressure: f64,
}

/// Deterministic priority-based load shedder tracking admitted and shed counters.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct LoadShedder {
    pub admitted: [u64; 4],
    pub shed: [u64; 4],
}

impl LoadShedder {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn admit(&mut self, priority: Priority, pressure: Pressure) -> Result<(), Error> {
        let idx = priority.as_index();
        if let Some(limit) = priority.threshold()
            && pressure.max_ratio() >= limit
        {
            self.shed[idx] += 1;
            return Err(Error::Limit);
        }
        self.admitted[idx] += 1;
        Ok(())
    }

    pub fn admit_drain(&mut self, priority: Priority, pressure: Pressure) -> Result<(), Error> {
        let idx = priority.as_index();
        if let Some(limit) = priority.threshold()
            && pressure.resource_ratio() >= limit
        {
            self.shed[idx] += 1;
            return Err(Error::Limit);
        }
        self.admitted[idx] += 1;
        Ok(())
    }

    pub fn total_admitted(&self) -> u64 {
        self.admitted.iter().sum()
    }

    pub fn total_shed(&self) -> u64 {
        self.shed.iter().sum()
    }

    pub fn snapshot(&self, pressure: Pressure) -> ShedderSnapshot {
        ShedderSnapshot {
            admitted: self.admitted,
            shed: self.shed,
            total_admitted: self.total_admitted(),
            total_shed: self.total_shed(),
            pressure,
            max_pressure: pressure.max_ratio(),
        }
    }
}

/// Thread-safe wrapper sharing a single `LoadShedder` across coordinator loops.
#[derive(Debug, Default)]
pub struct SharedShedder(Mutex<(LoadShedder, Pressure)>);

impl SharedShedder {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn admit(&self, priority: Priority, pressure: Pressure) -> Result<(), Error> {
        let mut guard = self.0.lock().unwrap_or_else(|e| e.into_inner());
        guard.1 = pressure;
        guard.0.admit(priority, pressure)
    }

    pub fn admit_drain(&self, priority: Priority, pressure: Pressure) -> Result<(), Error> {
        let mut guard = self.0.lock().unwrap_or_else(|e| e.into_inner());
        guard.1 = pressure;
        guard.0.admit_drain(priority, pressure)
    }

    pub fn snapshot(&self) -> ShedderSnapshot {
        let guard = self.0.lock().unwrap_or_else(|e| e.into_inner());
        guard.0.snapshot(guard.1)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn training_and_production_quotas_enforce_bounds() {
        let train = PackageQuota::training();
        let prod = PackageQuota::production();
        assert_eq!(train.max_input_bytes, 12 << 20);
        assert_eq!(train.max_expanded_bytes, 16 << 20);
        assert_eq!(train.max_entries, 256);
        assert!(train.check_input(12 << 20).is_ok());
        assert_eq!(train.check_input((12 << 20) + 1), Err(Error::Limit));
        assert_eq!(train.check_pdf_pages(500), Err(Error::Limit));
        assert!(prod.check_input(32 << 20).is_ok());
        assert!(prod.check_expanded(128 << 20, 2000).is_ok());
        assert!(prod.check_pdf_pages(500).is_ok());
        assert_eq!(prod.check_pdf_pages(1025), Err(Error::Limit));
    }

    #[test]
    fn load_shedder_preserves_p0_and_sheds_by_threshold() {
        let mut shedder = LoadShedder::new();
        let low = Pressure::new(0.2, 0.3, 0.1);
        for p in [Priority::P0, Priority::P1, Priority::P2, Priority::P3] {
            assert!(shedder.admit(p, low).is_ok());
        }
        let mid = Pressure::new(0.65, 0.1, 0.1);
        assert_eq!(shedder.admit(Priority::P3, mid), Err(Error::Limit));
        assert!(shedder.admit(Priority::P2, mid).is_ok());

        let high = Pressure::new(0.2, 0.85, 0.1);
        assert_eq!(shedder.admit(Priority::P2, high), Err(Error::Limit));
        assert!(shedder.admit(Priority::P1, high).is_ok());

        let crit = Pressure::new(0.99, 1.0, 0.99);
        assert_eq!(shedder.admit(Priority::P1, crit), Err(Error::Limit));
        // P0 control plane (revoke/reconcile/ACK) is never shed even under NaN/1.0 pressure.
        assert!(shedder.admit(Priority::P0, crit).is_ok());
        assert!(
            shedder
                .admit(Priority::P0, Pressure::new(f64::NAN, 0.0, 0.0))
                .is_ok()
        );

        assert_eq!(shedder.admitted, [3, 2, 2, 1]);
        assert_eq!(shedder.shed, [0, 1, 1, 1]);
    }

    #[test]
    fn pressure_from_counts_and_shared_shedder_snapshot() {
        let p = Pressure::from_counts(64, 128, 0, 0, 10, 0);
        assert_eq!(p.queue_ratio, 0.5);
        assert_eq!(p.disk_ratio, 0.0);
        assert_eq!(p.memory_ratio, 1.0);
        assert_eq!(p.max_ratio(), 1.0);

        let shared = SharedShedder::new();
        assert!(shared.admit(Priority::P0, p).is_ok());
        assert_eq!(shared.admit(Priority::P1, p), Err(Error::Limit));
        assert_eq!(shared.admit(Priority::P2, p), Err(Error::Limit));
        let snap = shared.snapshot();
        assert_eq!(snap.admitted, [1, 0, 0, 0]);
        assert_eq!(snap.shed, [0, 1, 1, 0]);
        assert_eq!(snap.total_admitted, 1);
        assert_eq!(snap.total_shed, 2);
        assert_eq!(snap.max_pressure, 1.0);
    }

    #[test]
    fn admit_drain_ignores_queue_pressure_but_enforces_disk_and_memory() {
        let shared = SharedShedder::new();
        let queue_full = Pressure::new(1.0, 0.1, 0.1);
        assert_eq!(shared.admit_drain(Priority::P2, queue_full), Ok(()));
        let snap = shared.snapshot();
        assert_eq!(snap.pressure.queue_ratio, 1.0);
        assert_eq!(snap.max_pressure, 1.0);

        let disk_high = Pressure::new(0.0, 0.85, 0.1);
        assert_eq!(
            shared.admit_drain(Priority::P2, disk_high),
            Err(Error::Limit)
        );

        let mem_high = Pressure::new(0.0, 0.1, 0.85);
        assert_eq!(
            shared.admit_drain(Priority::P2, mem_high),
            Err(Error::Limit)
        );

        // Intake admission remains unchanged and still sheds on queue pressure.
        let intake_queue_limit = Pressure::new(0.80, 0.1, 0.1);
        assert_eq!(
            shared.admit(Priority::P2, intake_queue_limit),
            Err(Error::Limit)
        );
    }
}
