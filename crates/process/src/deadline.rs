//! The coordinator owns the clock. The sandbox cannot extend a deadline by
//! trickling partial frames. A separate child alarm survives coordinator loss.
use super::{CgroupGuard, CgroupMode};
use anyhow::{Context, Result, ensure};
use std::{
    process::Child,
    sync::mpsc::{SyncSender, sync_channel},
    thread::{Builder, JoinHandle},
    time::{Duration, Instant},
};
use unidock_model::Error;

pub(super) const ACTIVE_SECONDS: u32 = 30;
const WAIT_SECONDS: u64 = 45;
// Keep the safety alarm strictly inside a 60-second PG read lease.
pub(super) const HARD_SECONDS: u32 = 55;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Phase {
    Reader,
    Coordinator,
}

struct Budget {
    phase: Phase,
    since: Instant,
    active: Duration,
    waiting: Duration,
    hard: Instant,
}

impl Budget {
    fn new(now: Instant) -> Self {
        Self {
            phase: Phase::Reader,
            since: now,
            active: Duration::from_secs(ACTIVE_SECONDS.into()),
            waiting: Duration::from_secs(WAIT_SECONDS),
            hard: now + Duration::from_secs(HARD_SECONDS.into()),
        }
    }

    fn deadline(&self) -> Instant {
        let remaining = match self.phase {
            Phase::Reader => self.active,
            Phase::Coordinator => self.waiting,
        };
        (self.since + remaining).min(self.hard)
    }

    fn switch(&mut self, now: Instant, next: Phase) -> Result<()> {
        let elapsed = now.duration_since(self.since);
        match self.phase {
            Phase::Reader => self.active = self.active.saturating_sub(elapsed),
            Phase::Coordinator => self.waiting = self.waiting.saturating_sub(elapsed),
        }
        ensure!(!self.active.is_zero(), Error::ReaderFailed);
        ensure!(
            now < self.hard && !self.waiting.is_zero(),
            Error::Overloaded
        );
        self.since = now;
        self.phase = next;
        Ok(())
    }
}

// This owner always kills the tree before reaping the leader, including if
// spawning the monitor fails. A recycled PGID must never be signalled.
pub(super) struct Tree {
    pub(super) child: Child,
    pub(super) group: CgroupGuard,
}

impl Tree {
    fn stop(&mut self) -> std::io::Result<bool> {
        self.group.kill_tree();
        let _ = self.child.kill();
        let ok = self.child.wait()?.success();
        self.group.remove();
        Ok(ok)
    }
}

impl Drop for Tree {
    fn drop(&mut self) {
        let _ = self.stop();
    }
}

pub struct ReaderGuard {
    mode: CgroupMode,
    budget: Budget,
    tx: Option<SyncSender<Instant>>,
    handle: Option<JoinHandle<std::io::Result<bool>>>,
}

impl ReaderGuard {
    pub(super) fn start(mut tree: Tree, started: Instant) -> Result<Self> {
        let budget = Budget::new(started);
        let mode = tree.group.mode().clone();
        let mut deadline = budget.deadline();
        let (tx, rx) = sync_channel(1);
        let handle = Builder::new()
            .name("reader-deadline".into())
            .spawn(move || {
                while let Ok(next) =
                    rx.recv_timeout(deadline.saturating_duration_since(Instant::now()))
                {
                    deadline = next;
                }
                tree.stop()
            })?;
        Ok(Self {
            mode,
            budget,
            tx: Some(tx),
            handle: Some(handle),
        })
    }

    pub fn mode(&self) -> &CgroupMode {
        &self.mode
    }

    fn switch(&mut self, next: Phase) -> Result<()> {
        let changed = self.budget.phase != next;
        self.budget.switch(Instant::now(), next)?;
        if changed {
            self.tx
                .as_ref()
                .context(Error::Worker)?
                .send(self.budget.deadline())
                .map_err(|_| Error::Worker)?;
        }
        Ok(())
    }

    pub fn active(&mut self) -> Result<()> {
        self.switch(Phase::Reader)
    }

    pub fn waiting(&mut self) -> Result<()> {
        self.switch(Phase::Coordinator)
    }

    pub fn finish(&mut self) -> Result<bool> {
        self.tx.take();
        let handle = self.handle.take().context(Error::Worker)?;
        Ok(handle.join().map_err(|_| Error::Worker)??)
    }
}

impl Drop for ReaderGuard {
    fn drop(&mut self) {
        let _ = self.finish();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{os::unix::process::CommandExt, process::Command};

    #[test]
    fn idle_time_cannot_refresh_reader_budget() -> Result<()> {
        let start = Instant::now();
        let mut budget = Budget::new(start);
        budget.switch(start + Duration::from_secs(20), Phase::Coordinator)?;
        budget.switch(start + Duration::from_secs(40), Phase::Reader)?;
        assert_eq!(budget.deadline(), start + Duration::from_secs(50));
        let err = budget
            .switch(budget.deadline(), Phase::Coordinator)
            .unwrap_err();
        assert_eq!(Error::from_anyhow(&err), Some(Error::ReaderFailed));
        Ok(())
    }

    #[test]
    fn waiting_has_an_independent_limit_and_a_hard_cap() -> Result<()> {
        for active in [1, 25] {
            let start = Instant::now();
            let mut budget = Budget::new(start);
            budget.switch(start + Duration::from_secs(active), Phase::Coordinator)?;
            assert_eq!(
                budget.deadline(),
                start + Duration::from_secs((active + 45).min(55))
            );
            let err = budget.switch(budget.deadline(), Phase::Reader).unwrap_err();
            assert_eq!(Error::from_anyhow(&err), Some(Error::Overloaded));
        }
        Ok(())
    }

    #[test]
    fn monitor_kills_a_stalled_child_even_without_io() -> Result<()> {
        let child = Command::new("sleep").arg("60").process_group(0).spawn()?;
        let group = CgroupGuard::attach(child.id(), Default::default());
        let tree = Tree { child, group };
        // Consume almost all the reader budget without a long real-time wait.
        let mut guard = ReaderGuard::start(tree, Instant::now() - Duration::from_millis(29_900))?;
        let latest = Instant::now() + Duration::from_secs(3);
        while !guard.handle.as_ref().unwrap().is_finished() && Instant::now() < latest {
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(guard.handle.as_ref().unwrap().is_finished());
        assert!(!guard.finish()?);
        Ok(())
    }
}
