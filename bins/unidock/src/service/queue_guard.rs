//! Bounded exponential backoff for temporarily deferred queue revisions.
//! Prevents a single denied or pre-snapshot failing revision from causing head-of-line blocking.

use std::collections::HashMap;
use std::time::{Duration, Instant};

const DEFAULT_MAX_ENTRIES: usize = 1024;
const BACKOFF_SCHEDULE_S: [u64; 4] = [5, 15, 60, 300];

#[derive(Debug)]
pub(super) struct QueueBackoff {
    entries: HashMap<String, (u32, Instant)>,
    max_entries: usize,
}

impl Default for QueueBackoff {
    fn default() -> Self {
        Self::new(DEFAULT_MAX_ENTRIES)
    }
}

impl QueueBackoff {
    pub(super) fn new(max_entries: usize) -> Self {
        Self {
            entries: HashMap::new(),
            max_entries: max_entries.max(1),
        }
    }

    pub(super) fn active_skips(&mut self, now: Instant) -> Vec<String> {
        self.entries.retain(|_, (_, until)| *until > now);
        self.entries.keys().cloned().collect()
    }

    pub(super) fn record_deferred(&mut self, rev: String, now: Instant) {
        self.entries.retain(|_, (_, until)| *until > now);
        if !self.entries.contains_key(&rev)
            && self.entries.len() >= self.max_entries
            && let Some(oldest_key) = self
                .entries
                .iter()
                .min_by_key(|(_, (_, until))| *until)
                .map(|(k, _)| k.clone())
        {
            self.entries.remove(&oldest_key);
        }
        let prev = self.entries.get(&rev).map_or(0, |(count, _)| *count);
        let next = prev.saturating_add(1);
        let idx = (next.saturating_sub(1) as usize).min(BACKOFF_SCHEDULE_S.len() - 1);
        let delay = Duration::from_secs(BACKOFF_SCHEDULE_S[idx]);
        self.entries.insert(rev, (next, now + delay));
    }

    pub(super) fn clear(&mut self, rev: &str) {
        self.entries.remove(rev);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn backoff_escalates_expires_and_clears() {
        let mut backoff = QueueBackoff::new(4);
        let t0 = Instant::now();

        backoff.record_deferred("r1".into(), t0);
        assert_eq!(backoff.active_skips(t0), vec!["r1".to_owned()]);
        assert_eq!(
            backoff.active_skips(t0 + Duration::from_secs(4)),
            vec!["r1".to_owned()]
        );
        assert!(backoff.active_skips(t0 + Duration::from_secs(5)).is_empty());

        backoff.record_deferred("r2".into(), t0);
        backoff.record_deferred("r2".into(), t0);
        backoff.record_deferred("r2".into(), t0);
        backoff.record_deferred("r2".into(), t0);
        backoff.record_deferred("r2".into(), t0);
        // Capped at 300s.
        assert_eq!(
            backoff.active_skips(t0 + Duration::from_secs(299)),
            vec!["r2".to_owned()]
        );
        assert!(
            backoff
                .active_skips(t0 + Duration::from_secs(300))
                .is_empty()
        );

        backoff.record_deferred("r3".into(), t0);
        backoff.clear("r3");
        assert!(backoff.active_skips(t0).is_empty());
    }

    #[test]
    fn backoff_evicts_earliest_when_at_capacity() {
        let mut backoff = QueueBackoff::new(2);
        let t0 = Instant::now();

        backoff.record_deferred("r1".into(), t0);
        backoff.record_deferred("r2".into(), t0 + Duration::from_secs(2));
        backoff.record_deferred("r3".into(), t0 + Duration::from_secs(3));

        let mut active = backoff.active_skips(t0 + Duration::from_secs(3));
        active.sort();
        assert_eq!(active, vec!["r2".to_owned(), "r3".to_owned()]);
    }
}
